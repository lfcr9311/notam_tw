import asyncio
import json
import logging
import os
import time
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import unquote

import httpx
from dotenv import load_dotenv
from fastapi import Body, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response

from extract import FIELDS, extract_forecast, parse_json
import notams
from flights import ScheduleError, build_payload
from impact import assess, conditions, rain_at
from report import build_pdf
from sources import fetch_tomorrow_timelines

load_dotenv()
log = logging.getLogger("notam_tw")

BASE = Path(__file__).parent
app = FastAPI(title="NOTAM TW PoC")

SALVADOR = '5fcbbe65608b03000882f151'
BELEM = '5fcbbe65608b03000882f14c'

# bases cadastradas: ID da location na Tomorrow.io -> nome no select + ICAO (cruza com os voos da malha)
# runways: pistas da base; dry_only: as que NÃO operam com chuva (regra de operação em impact.assess)
LOCATIONS = {
    SALVADOR: {"name": "Salvador", "icao": "SBSV", "runways": ["10/28", "17/35"], "dry_only": ["17/35"]},
    BELEM: {"name": "Belém", "icao": "SBBE", "runways": ["07/25", "03/21"], "dry_only": ["03/21"]},
}

# previsão de 360h de cada base fica em memória por FORECAST_CACHE_MIN minutos (padrão 60):
# consultar a base de novo ou cruzar com a malha nesse intervalo não gasta request
# aba de previsão mostra só de agora + FORECAST_FROM_DAY dias até o fim das 360h (dias 8 a 14)
FORECAST_FROM_DAY = 8
CACHE_SECONDS = 60 * int(os.getenv("FORECAST_CACHE_MIN", "60"))
_cache: dict[str, tuple[float, dict]] = {}  # location id -> (instante da consulta, extract_forecast)


def cached(location: str) -> bool:
    hit = _cache.get(location)
    return bool(hit) and time.time() - hit[0] < CACHE_SECONDS


async def get_forecast(location: str) -> tuple[dict, bool]:
    """(previsão extraída, veio do cache). Erros da Tomorrow.io viram HTTPException."""
    if cached(location):
        return _cache[location][1], True
    data = extract_forecast(await _fetch(location))
    for h in data["hourly"]:
        h["tags"] = conditions(h)
    data["location"].update(name=data["location"]["name"] or LOCATIONS[location]["name"],
                            id=location, icao=LOCATIONS[location]["icao"])
    _cache[location] = (time.time(), data)
    return data, False


async def _fetch(location: str) -> dict:
    """Previsão real da Tomorrow.io (1 request do limite)."""
    try:
        return await fetch_tomorrow_timelines(location, list(FIELDS.values()))
    except RuntimeError as e:  # chave da Tomorrow.io ausente
        log.error("Previsão: %s", e)
        raise HTTPException(500, "Serviço de previsão indisponível no momento.")
    except httpx.HTTPStatusError as e:
        log.error("Tomorrow.io %s: %s", e.response.status_code, e.response.text[:500])
        if e.response.status_code == 429:
            raise HTTPException(429, "Limite de consultas à previsão atingido. Tente novamente mais tarde.")
        raise HTTPException(502, "Não foi possível obter a previsão. Tente novamente em alguns minutos.")
    except httpx.HTTPError as e:
        log.error("Tomorrow.io inacessível: %s", e)
        raise HTTPException(502, "Não foi possível obter a previsão. Tente novamente em alguns minutos.")


@app.get("/")
def index():
    return FileResponse(BASE / "static" / "index.html")


@app.get("/api/health")
def health():
    """Usado pelo deploy para conferir se subiu (não chama a Tomorrow.io)."""
    return {"status": "ok"}


@app.get("/api/locations")
def locations():
    return [{"id": loc_id, **loc} for loc_id, loc in LOCATIONS.items()]


@app.get("/api/forecast")
async def forecast(location: str = Query(..., description="ID da location (uma das chaves de LOCATIONS)")):
    """Previsão da base de agora + 8 dias até 360h (1 request do limite, ou nenhum se estiver no cache)."""
    if location not in LOCATIONS:
        raise HTTPException(400, "Base não cadastrada.")
    data, hit = await get_forecast(location)
    hourly = data["hourly"]
    if hourly:  # a previsão começa na hora atual
        start = _dt(hourly[0]["time"]) + timedelta(days=FORECAST_FROM_DAY)
        hourly = [h for h in hourly if _dt(h["time"]) >= start]
    return {**data, "hourly": hourly, "cached": hit}


def _dt(iso: str) -> datetime:
    return datetime.fromisoformat(iso.replace("Z", "+00:00"))


@app.post("/api/extract")
def extract(text: str = Body(..., media_type="text/plain")):
    """Extrai os campos de um JSON colado (não gasta request)."""
    try:
        raw = parse_json(text)
    except json.JSONDecodeError as e:
        raise HTTPException(400, f"JSON inválido: {e}")
    return extract_forecast(raw)


MAX_UPLOAD = 20 * 1024 * 1024  # malha .xlsx tem ~0,5 MB


async def _schedule(request: Request, filename: str) -> dict:
    """Le a malha enviada como corpo cru (fetch(url, {body: file})) e monta os registros."""
    data = await request.body()
    if not data:
        raise HTTPException(400, "O arquivo está vazio.")
    if len(data) > MAX_UPLOAD:
        raise HTTPException(413, "O arquivo é maior que 20 MB.")
    try:
        return build_payload(data, filename or "malha.xlsx")  # janela D7-D15
    except ScheduleError as e:
        raise HTTPException(400, str(e))


def _only_bases(out: dict, selected: list[str]) -> dict:
    """Mantém só os voos que partem ou chegam nas bases escolhidas; os demais voos da malha são ignorados."""
    icaos = {LOCATIONS[b]["icao"] for b in selected}
    keep = [i for i, f in enumerate(out["flights"]) if f["dep"] in icaos or f["arr"] in icaos]
    return {**out, "flights": [out["flights"][i] for i in keep], "records": [out["records"][i] for i in keep],
            "ignored": len(out["flights"]) - len(keep)}


def _selected(location: str | None) -> list[str]:
    """Bases escolhidas: a informada, ou todas quando não vier nenhuma."""
    if location is None:
        return list(LOCATIONS)
    if location not in LOCATIONS:
        raise HTTPException(400, "Base não cadastrada.")
    return [location]


@app.post("/api/flights/preview")
async def flights_preview(request: Request, x_filename: str = Header("malha.xlsx"),
                          location: str | None = Query(None, description="ID da base (chave de LOCATIONS); sem ela, todas as bases")):
    """Prévia da malha: voos da janela e bases escolhidas presentes nela (não chama a Tomorrow.io)."""
    selected = _selected(location)
    out = _only_bases(await _schedule(request, x_filename), selected)
    n = len(out["flights"])
    bases = [b for b in _bases_in(out["flights"]) if b in selected]
    return {
        "bases": [_base_summary(loc, out) for loc in selected],
        "impact_requests": sum(not cached(b) for b in bases),
        "count": n,
        "ignored": out["ignored"],               # voos da malha que não passam pelas bases escolhidas
        "window": out["window"],
        "basis": out["basis"],
        "warnings": out["warnings"],
        "flights": [
            {"flight": f["flight"], "dep": f["dep"], "arr": f["arr"], "std": r["fields"]["originalEstimatedDepartureTime"],
             "sta": r["fields"]["originalEstimatedArrivalTime"], "aircraft": f["aircraft"]}
            for f, r in zip(out["flights"], out["records"])  # só os voos das bases escolhidas
        ],
    }


def _base_summary(loc: str, out: dict) -> dict:
    """Voos distintos da malha com Dep (partindo da base) e Arv (chegando nela)."""
    icao = LOCATIONS[loc]["icao"]
    dep = sorted({f["flight"] for f in out["flights"] if f["dep"] == icao})
    arv = sorted({f["flight"] for f in out["flights"] if f["arr"] == icao})
    return {"name": LOCATIONS[loc]["name"], "icao": icao, "cached": cached(loc), "dep": dep, "arv": arv}


def _bases_in(flights: list[dict]) -> list[str]:
    """IDs das bases cadastradas que aparecem como origem ou destino na malha."""
    icaos = {f["dep"] for f in flights} | {f["arr"] for f in flights}
    return [loc for loc, b in LOCATIONS.items() if b["icao"] in icaos]


async def _runway(legs: list[dict]) -> tuple[dict, dict[str, dict] | None]:
    """(situação da consulta de NOTAMs, id da perna -> resultado). Falha da API não derruba a análise."""
    if not notams.enabled():
        return {"status": "disabled", "message": "Consulta de NOTAMs de pista não configurada.", "errors": {}}, None
    if not legs:
        return {"status": "ok", "errors": {}}, {}
    try:
        results = await notams.runway_check(legs, notams.MARGIN_MIN)
    except notams.NotamUnavailable as e:
        return {"status": "unavailable", "message": str(e), "errors": {}}, None
    by_id, errors = notams.index(legs, results)
    return {"status": "ok", "errors": errors}, by_id


async def _impact(request: Request, filename: str, location: str | None = None) -> dict:
    """Malha x previsão das bases escolhidas presentes nela (1 request por base fora do cache) e pistas fechadas."""
    selected = _selected(location)
    out = _only_bases(await _schedule(request, filename), selected)
    bases = [b for b in _bases_in(out["flights"]) if b in selected]
    legs = notams.legs_at(out["flights"], {LOCATIONS[b]["icao"] for b in selected})
    results, (runway, notam_legs) = await asyncio.gather(asyncio.gather(*(get_forecast(b) for b in bases)),
                                                         _runway(legs))
    forecasts = {data["location"]["icao"]: data["hourly"] for data, _ in results}
    rules = {b["icao"]: b for b in LOCATIONS.values()}
    return {
        "window": out["window"],
        "bases": [{"name": LOCATIONS[b]["name"], "icao": LOCATIONS[b]["icao"], "runways": LOCATIONS[b]["runways"],
                   "dry_only": LOCATIONS[b]["dry_only"], "cached": hit, "hourly": data["hourly"]}
                  for b, (data, hit) in zip(bases, results)],
        "requests": sum(not hit for _, hit in results),
        "flights": len(out["flights"]),
        "impacted": assess(legs, forecasts, notam_legs, rules),
        "legs": rain_at(legs, forecasts),        # previsão de chuva de todos os voos da base, no horário do voo
        "runway": runway,
    }


@app.post("/api/flights/impact")
async def flights_impact(request: Request, x_filename: str = Header("malha.xlsx"),
                         location: str | None = Query(None, description="ID da base (chave de LOCATIONS); sem ela, todas as bases")):
    """Voos com chuva/pista molhada ou pista fechada na partida ou chegada na base escolhida (janela D7-D15)."""
    res = await _impact(request, x_filename, location)
    res["bases"] = [{k: v for k, v in b.items() if k != "hourly"} for b in res["bases"]]
    return res


@app.post("/api/flights/report.pdf")
async def flights_report(request: Request, x_filename: str = Header("malha.xlsx"),
                         location: str | None = Query(None, description="ID da base (chave de LOCATIONS); sem ela, todas as bases")):
    """PDF com os voos afetados e as condições previstas na base escolhida (usa o cache da previsão)."""
    res = await _impact(request, x_filename, location)
    name = unquote(x_filename)
    pdf = build_pdf(impacted=res["impacted"], bases=res["bases"], window=res["window"], filename=name,
                    runway=res["runway"])
    stamp = res["window"]["from"][:10].replace("-", "")
    base = f"-{LOCATIONS[location]['icao']}" if location else ""
    return Response(pdf, media_type="application/pdf",
                    headers={"content-disposition": f'attachment; filename="voos-impactados{base}-{stamp}.pdf"'})
