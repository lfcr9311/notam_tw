"""Condicoes por hora da previsao e juncao (em memoria) dos voos da malha com elas.

Voo impactado = Dep (partida) numa base com chuva (leve, moderada ou forte)/pista molhada na hora do STD, na hora anterior ou na
seguinte; ou Arv (chegada) numa base com condicao na hora do STA, na anterior ou na seguinte.
"""
from datetime import datetime

HOUR = 3600

# criterios em mm/h de intensidade de precipitacao
DRIZZLE, LIGHT_RAIN, RAIN, HEAVY_RAIN, WET_RUNWAY = 0.1, 0.5, 2.6, 10, 3


def conditions(hour: dict) -> list[list[str]]:
    """[[classe css, rotulo], ...] da hora; vazio = sem condicao."""
    i = hour.get("rain_intensity") or 0
    tags = []
    if i >= HEAVY_RAIN:
        tags.append(["heavy", "Chuva forte"])
    elif i >= RAIN:
        tags.append(["rain", "Chuva"])
    elif i >= LIGHT_RAIN:
        tags.append(["light", "Chuva leve"])
    elif i >= DRIZZLE:
        tags.append(["drizzle", "Chuvisco"])  # so informativo: nao impacta voo
    if i > WET_RUNWAY:
        tags.append(["wet", "Possibilidade de pista molhada"])
    return tags


def relevant(tags: list[list[str]]) -> list[list[str]]:
    """Condicoes que impactam voo (tudo menos chuvisco)."""
    return [t for t in tags if t[0] != "drizzle"]


def _epoch(iso: str) -> float:
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


MARGIN_H = 1  # horas antes e depois do horario do voo


def _merge(found: list[tuple[dict, list]]) -> list[list[str]]:
    """Junta as condicoes das horas da janela: chuva forte > chuva > chuva leve; pista molhada se houver em alguma."""
    labels = {t[1]: t for _, tags in found for t in tags}
    out = []
    if "Chuva forte" in labels:
        out.append(labels["Chuva forte"])
    elif "Chuva" in labels:
        out.append(labels["Chuva"])
    elif "Chuva leve" in labels:
        out.append(labels["Chuva leve"])
    if "Possibilidade de pista molhada" in labels:
        out.append(labels["Possibilidade de pista molhada"])
    return out


def impacted(flights: list[dict], forecasts: dict[str, list[dict]]) -> list[dict]:
    """flights: voos de flights.load_flights (std/sta datetime UTC, dep/arr ICAO).
    forecasts: ICAO da base -> horas da previsao (extract_forecast()["hourly"])."""
    slots = {
        icao: {int(_epoch(h["time"]) // HOUR): (h, tags) for h in hourly if (tags := relevant(conditions(h)))}
        for icao, hourly in forecasts.items()
    }
    out = []
    for f in flights:
        # Dep = partida da base (horario de partida); Arv = chegada na base (horario de chegada)
        for leg, here, other, when in (("Dep", f["dep"], f["arr"], f["std"]),
                                       ("Arv", f["arr"], f["dep"], f["sta"])):
            base = slots.get(here)
            if base is None:
                continue
            k = int(when.timestamp() // HOUR)
            found = [base[k + d] for d in range(-MARGIN_H, MARGIN_H + 1) if k + d in base]
            if not found:
                continue
            out.append({
                "flight": f["flight"], "airport": here, "leg": leg, "other": other,
                "time": when.strftime("%Y-%m-%dT%H:%M:%SZ"), "tags": _merge(found),
                "hours": [h["time"] for h, _ in found],  # horas com condicao dentro da janela
                "rain_intensity": max(h.get("rain_intensity") or 0 for h, _ in found),
                "precipitation_probability": max(h.get("precipitation_probability") or 0 for h, _ in found),
            })
    out.sort(key=lambda x: (x["time"], x["flight"]))
    return out


def rain_at(legs: list[dict], forecasts: dict[str, list[dict]]) -> list[dict]:
    """Previsão de chuva de cada perna na hora do voo (STD na partida, STA na chegada), sem margem.
    legs: notams.legs_at(); forecasts: ICAO -> horas da previsão. rain = None quando a hora está fora da previsão."""
    out = []
    for leg in legs:
        hour = hour_at(forecasts.get(leg["airport"], []), leg["time"])
        out.append({**{k: leg[k] for k in ("flight", "airport", "leg", "other", "time")},
                    "rain": {"intensity": hour.get("rain_intensity") or 0,
                             "probability": hour.get("precipitation_probability"),
                             "tags": conditions(hour)} if hour else None})
    out.sort(key=lambda x: (x["time"], x["flight"], x["leg"]))
    return out


# ---------- regra de operação: chuva x pistas abertas por NOTAM ----------
# Cada base tem pistas que operam com qualquer tempo e pistas que NÃO operam com chuva (dry_only, em LOCATIONS
# no app.py). O que conta é o HORÁRIO do voo (STD na partida, STA na chegada), sem margem:
#   - chuva = intensidade >= RAIN (2,6 mm/h) na hora da previsão que contém o horário do voo;
#   - pistas abertas = as que nenhum NOTAM fecha naquele instante (fechamento condicional/PPR conta como fechado).
# Resultado da perna:
#   SEM_PISTA  nenhuma pista utilizável (todas fechadas, ou só sobram pistas que não operam com chuva e chove)
#   ATENCAO    sem chuva, só sobram pistas que não operam com chuva (vira SEM_PISTA se chover)
#   VERIFICAR  chove no horário, mas não há dados de NOTAM para saber se a pista que opera com chuva está aberta
# Chuva com as pistas que operam com chuva abertas NÃO é impacto.
SEM_PISTA, ATENCAO, VERIFICAR = "sem_pista", "atencao", "verificar"


def _same_runway(a: str, b: str) -> bool:
    """'17/35', '17' e '35' são a mesma pista."""
    return bool({p.strip() for p in a.upper().split("/")} & {p.strip() for p in b.upper().split("/")})


def hour_at(hourly: list[dict], when: str) -> dict | None:
    """Hora da previsão que contém o instante (ISO UTC)."""
    k = int(_epoch(when) // HOUR)
    return next((h for h in hourly if int(_epoch(h["time"]) // HOUR) == k), None)


def closed_runways(runways: list[str], notam_leg: dict) -> list[str]:
    """Pistas da base fechadas por NOTAM no horário da perna (resultado do POST /api/runway-check)."""
    if not notam_leg.get("restricted"):
        return []
    out = set()
    for n in notam_leg.get("notams", []):
        if n.get("category") == "AERODROME_CLOSED":
            return list(runways)
        out |= {r for r in runways if any(_same_runway(r, x) for x in n.get("runways", []))}
    if notam_leg.get("no_runway"):
        return list(runways)
    return [r for r in runways if r in out]


def assess(legs: list[dict], forecasts: dict[str, list[dict]], notam_legs: dict[str, dict] | None,
           rules: dict[str, dict]) -> list[dict]:
    """legs: notams.legs_at(); forecasts: ICAO -> horas da previsão; notam_legs: id da perna -> resultado da API
    de NOTAMs (None = API indisponível); rules: ICAO -> {"runways": [...], "dry_only": [...], "name": ...}."""
    out = []
    for leg in legs:
        rule = rules[leg["airport"]]
        hour = hour_at(forecasts.get(leg["airport"], []), leg["time"])
        intensity = (hour or {}).get("rain_intensity") or 0
        rain = intensity >= RAIN
        notam = (notam_legs or {}).get(leg["id"])
        all_weather = [r for r in rule["runways"] if r not in rule["dry_only"]]
        base = {**{k: leg[k] for k in ("flight", "airport", "leg", "other", "time")},
                "rain": {"intensity": intensity, "probability": (hour or {}).get("precipitation_probability"),
                         "tags": relevant(conditions(hour))} if hour else None}
        if notam is None or notam.get("status") != "ok":
            if rain:
                out.append({**base, "status": VERIFICAR, "closed_runways": [], "open_runways": [], "notams": [],
                            "reason": f"Chuva no horário, sem dados de NOTAM: confirme se a {', '.join(all_weather)} "
                                      "está aberta."})
            continue
        closed = closed_runways(rule["runways"], notam)
        open_ = [r for r in rule["runways"] if r not in closed]
        usable = [r for r in open_ if not (rain and r in rule["dry_only"])]
        if not usable:
            status = SEM_PISTA
            reason = ("Todas as pistas fechadas por NOTAM." if not open_ else
                      f"{', '.join(closed)} fechada por NOTAM e chuva no horário: a {', '.join(open_)} não opera "
                      "com chuva.")
        elif not rain and closed and all(r in rule["dry_only"] for r in open_):
            status = ATENCAO
            reason = (f"{', '.join(closed)} fechada por NOTAM: opera só na {', '.join(open_)}, que não pode ser usada "
                      "se chover.")
        else:
            continue
        out.append({**base, "status": status, "reason": reason, "closed_runways": closed, "open_runways": open_,
                    "notams": [{"number": n["number"], "description": n["description"],
                                "conditional": bool(n.get("closure") and n["closure"]["type"] == "conditional")}
                               for n in notam.get("notams", [])]})
    out.sort(key=lambda x: (x["time"], x["flight"]))
    return out
