"""Integração com a API de NOTAMs de pista (notam_schedule). Sem rede: API e Tomorrow.io mockadas."""
from datetime import datetime, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

import app as app_module
import flights
import notams

UTC = timezone.utc
NOW = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
HEADER = "Flt Desg;Eff Date;Dis Date;Freq;Dept Arp;Dept Time;Arvl Arp;Arrv Time;Subfleet;Block Time"
CSV = "\n".join([HEADER,
                 "AD  2600;01/12/2026;31/12/2026;1234567;SSA;12:00;VCP;14:00;AD  32N;02:00",
                 "AD  2601;01/12/2026;31/12/2026;1234567;VCP;15:00;SSA;17:00;AD  32N;02:00"])
client = TestClient(app_module.app)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    app_module._cache.clear()
    real_build = flights.build_payload
    monkeypatch.setattr(app_module, "build_payload", lambda d, n: real_build(d, n, 0, 0, NOW))  # só 01/12

    async def dry_forecast(location, fields):  # sem chuva nenhuma
        return {"data": {"timelines": [{"timestep": "1h", "intervals": [
            {"startTime": "2026-12-01T12:00:00Z", "values": {"rainIntensity": 0}}]}]}}
    monkeypatch.setattr(app_module, "fetch_tomorrow_timelines", dry_forecast)
    monkeypatch.setenv("NOTAM_API_URL", "http://notam-schedule:8000")
    monkeypatch.setenv("NOTAM_API_KEY", "k")


def notam_leg(leg, closed=(), no_runway=False):
    """Resposta da API de NOTAMs para uma perna, com as pistas `closed` fechadas no horário."""
    return {"id": leg["id"], "status": "ok", "restricted": bool(closed), "severity": "HIGH" if closed else None,
            "no_runway": no_runway, "open_runways": None,
            "notams": [{"number": f"X{k}/26", "category": "RUNWAY_CLOSED", "runways": [rw],
                        "description": f"Pista {rw} fechada", "closure": {"type": "total", "operations": "both",
                                                                         "exception": None},
                        "confidence": {"level": "ALTA", "score": 100, "reasons": []}}
                       for k, rw in enumerate(closed)]}


def closed_leg(leg, no_runway=False):
    return notam_leg(leg, ("17/35", "10/28") if no_runway else ("10/28",), no_runway)


def post_impact():
    return client.post("/api/flights/impact", content=CSV.encode(), headers={"x-filename": "malha.csv"})


def test_legs_only_at_the_bases():
    fl = flights.build_payload(CSV.encode(), "m.csv", 0, 0, NOW)["flights"]
    legs = notams.legs_at(fl, {"SBSV", "SBBE"})
    assert [(x["flight"], x["leg"], x["airport"], x["operation"], x["time"]) for x in legs] == [
        ("AZU2600", "Dep", "SBSV", "departure", "2026-12-01T12:00:00Z"),
        ("AZU2601", "Arv", "SBSV", "arrival", "2026-12-01T17:00:00Z")]


def test_impact_applies_the_operating_rule(monkeypatch):
    """SBSV às 12h com chuva forte: 10/28 fechada -> sem pista (17/35 não opera com chuva)."""
    async def rainy(location, fields):
        return {"data": {"timelines": [{"timestep": "1h", "intervals": [
            {"startTime": "2026-12-01T12:00:00Z", "values": {"rainIntensity": 11}}]}]}}
    sent = []

    async def fake_check(legs, margin_minutes=60):
        sent.append(margin_minutes)
        return [closed_leg(legs[0]), notam_leg(legs[1])]
    monkeypatch.setattr(app_module, "fetch_tomorrow_timelines", rainy)
    monkeypatch.setattr(notams, "runway_check", fake_check)
    r = post_impact()
    assert r.status_code == 200 and r.json()["runway"]["status"] == "ok"
    assert sent == [0]                                                     # só o horário do voo
    [x] = r.json()["impacted"]
    assert (x["status"], x["flight"], x["leg"], x["closed_runways"], x["open_runways"]) == (
        "sem_pista", "AZU2600", "Dep", ["10/28"], ["17/35"])
    assert "não opera com chuva" in x["reason"]


def test_notam_api_down_does_not_break_weather(monkeypatch):
    async def down(legs, margin_minutes=60):
        raise notams.NotamUnavailable("Não foi possível consultar os NOTAMs de pista agora.")
    monkeypatch.setattr(notams, "runway_check", down)
    r = post_impact()                                    # sem chuva: nada a verificar
    assert r.status_code == 200 and r.json()["impacted"] == []
    assert r.json()["runway"]["status"] == "unavailable"


def test_disabled_without_url(monkeypatch):
    monkeypatch.delenv("NOTAM_API_URL")
    assert post_impact().json()["runway"]["status"] == "disabled"


RULES = {"SBSV": {"runways": ["10/28", "17/35"], "dry_only": ["17/35"]},
         "SBBE": {"runways": ["07/25", "03/21"], "dry_only": ["03/21"]}}
LEG = {"id": "L1", "flight": "AZU2600", "airport": "SBSV", "leg": "Dep", "other": "SBKP",
       "time": "2026-12-01T12:20:00Z"}


def forecast(mm):
    return {"SBSV": [{"time": "2026-12-01T12:00:00Z", "rain_intensity": mm, "precipitation_probability": 80}]}


@pytest.mark.parametrize("closed,mm,expected", [
    ((), 11, None),                       # chuva, todas abertas: usa a 10/28 -> não é impacto
    (("17/35",), 11, None),               # fecha a que não opera com chuva: segue na 10/28
    (("10/28",), 11, "sem_pista"),        # fecha a 10/28 e chove: 17/35 não opera
    (("10/28",), 2.5, "atencao"),         # sem chuva (abaixo de 2,6): opera só na 17/35
    (("10/28",), 0, "atencao"),
    (("10/28", "17/35"), 0, "sem_pista"), # todas fechadas
    ((), 0, None),
])
def test_operating_rule(closed, mm, expected):
    from impact import assess
    out = assess([LEG], forecast(mm), {"L1": notam_leg(LEG, closed)}, RULES)
    assert [x["status"] for x in out] == ([expected] if expected else [])


def test_rain_only_at_the_flight_hour():
    from impact import assess
    fc = {"SBSV": [{"time": "2026-12-01T13:00:00Z", "rain_intensity": 20}]}  # chove só na hora seguinte
    assert assess([LEG], fc, {"L1": notam_leg(LEG, ("10/28",))}, RULES)[0]["status"] == "atencao"


def test_without_notam_data_rain_means_verify():
    from impact import assess
    assert [x["status"] for x in assess([LEG], forecast(11), None, RULES)] == ["verificar"]
    assert assess([LEG], forecast(0), None, RULES) == []
    error = {"L1": {"id": "L1", "status": "error", "error": "AISWEB fora"}}
    assert [x["status"] for x in assess([LEG], forecast(11), error, RULES)] == ["verificar"]


def test_aerodrome_closed_closes_every_runway():
    from impact import assess
    leg = notam_leg(LEG, ("10/28",))
    leg["notams"][0]["category"] = "AERODROME_CLOSED"
    assert assess([LEG], forecast(0), {"L1": leg}, RULES)[0]["status"] == "sem_pista"


def test_pdf_with_runway_section(monkeypatch):
    async def fake_check(legs, margin_minutes=60):
        return [closed_leg(legs[0], no_runway=True)] + [
            {"id": x["id"], "status": "ok", "restricted": False, "no_runway": False, "notams": []} for x in legs[1:]]
    monkeypatch.setattr(notams, "runway_check", fake_check)
    r = client.post("/api/flights/report.pdf", content=CSV.encode(), headers={"x-filename": "malha.csv"})
    assert r.status_code == 200 and r.content[:4] == b"%PDF"


def _mock_http(monkeypatch, handler):
    real = httpx.AsyncClient
    monkeypatch.setattr(notams.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))


@pytest.mark.anyio
async def test_client_sends_key_and_only_api_fields(monkeypatch):
    seen = {}

    def handler(request):
        import json
        seen["key"] = request.headers["x-api-key"]
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"legs": [{"id": "a", "status": "ok"}]})
    _mock_http(monkeypatch, handler)
    out = await notams.runway_check([{"id": "a", "airport": "SBSV", "operation": "departure",
                                      "time": "2026-12-01T12:00:00Z", "flight": "AZU2600", "leg": "Dep", "other": "SBKP"}])
    assert out == [{"id": "a", "status": "ok"}] and seen["key"] == "k"
    assert set(seen["body"]["legs"][0]) == {"id", "airport", "operation", "time"}


@pytest.mark.anyio
async def test_client_errors_become_friendly_messages(monkeypatch):
    _mock_http(monkeypatch, lambda request: httpx.Response(401, json={"detail": "x"}))
    with pytest.raises(notams.NotamUnavailable, match="chave"):
        await notams.runway_check([{"id": "a", "airport": "SBSV", "operation": "departure", "time": "2026-12-01T12:00:00Z"}])


BOTH = "\n".join([HEADER,
                  "AD  2600;01/12/2026;31/12/2026;1234567;SSA;12:00;VCP;14:00;AD  32N;02:00",
                  "AD  2800;01/12/2026;31/12/2026;1234567;BEL;12:00;VCP;15:00;AD  32N;03:00"])


def test_only_the_chosen_base(monkeypatch):
    forecasts, checked = [], []

    async def fake_fetch(location, fields):
        forecasts.append(location)
        return {"data": {"timelines": [{"timestep": "1h", "intervals": [
            {"startTime": "2026-12-01T12:00:00Z", "values": {"rainIntensity": 5}}]}]}}  # chuva nas duas bases

    async def fake_check(legs, margin_minutes=60):
        checked.extend(leg["airport"] for leg in legs)
        return [notam_leg(leg, ("07/25",)) for leg in legs]     # fecha a pista que opera com chuva de Belém
    monkeypatch.setattr(app_module, "fetch_tomorrow_timelines", fake_fetch)
    monkeypatch.setattr(notams, "runway_check", fake_check)
    headers = {"x-filename": "malha.csv"}

    pre = client.post("/api/flights/preview", params={"location": app_module.BELEM}, content=BOTH.encode(),
                      headers=headers).json()
    assert [b["icao"] for b in pre["bases"]] == ["SBBE"] and pre["impact_requests"] == 1

    r = client.post("/api/flights/impact", params={"location": app_module.BELEM}, content=BOTH.encode(),
                    headers=headers).json()
    assert forecasts == [app_module.BELEM] and set(checked) == {"SBBE"}          # nada de Salvador
    assert [(x["airport"], x["status"]) for x in r["impacted"]] == [("SBBE", "sem_pista")]
    assert [b["icao"] for b in r["bases"]] == ["SBBE"]

    pdf = client.post("/api/flights/report.pdf", params={"location": app_module.SALVADOR}, content=BOTH.encode(),
                      headers=headers)
    assert pdf.status_code == 200 and "voos-impactados-SBSV-" in pdf.headers["content-disposition"]


def test_unknown_base_is_rejected():
    r = client.post("/api/flights/impact", params={"location": "xyz"}, content=BOTH.encode(),
                    headers={"x-filename": "malha.csv"})
    assert r.status_code == 400


def test_flights_elsewhere_are_ignored():
    other = BOTH + "\nAD  4001;01/12/2026;31/12/2026;1234567;VCP;08:00;SDU;09:00;AD  E95;01:00"
    pre = client.post("/api/flights/preview", params={"location": app_module.SALVADOR}, content=other.encode(),
                      headers={"x-filename": "malha.csv"}).json()
    assert [f["flight"] for f in pre["flights"]] == ["AZU2600"]       # Belém e VCP-SDU ficam de fora
    assert pre["count"] == 1 and pre["ignored"] == 2
