"""Chamada à API de NOTAMs de pista (projeto notam_schedule, POST /api/runway-check).

Configuração (.env):
    NOTAM_API_URL   ex.: http://notam-schedule:8000 (mesma rede docker) ou http://localhost:8001
    NOTAM_API_KEY   chave enviada no cabeçalho X-API-Key

Sem NOTAM_API_URL a integração fica desligada. Se a API falhar, a previsão do tempo continua funcionando:
quem chama recebe NotamUnavailable e mostra o aviso, sem derrubar a análise de chuva.
"""
import logging
import os

import httpx

log = logging.getLogger("notam_tw.notams")

TIMEOUT = 30
BATCH = 2000          # a API aceita até 5000 pernas por chamada
MARGIN_MIN = 0        # regra de operação: só o horário do voo (STD/STA), sem margem


class NotamUnavailable(Exception):
    """Mensagem já pronta para o usuário."""


def enabled() -> bool:
    return bool(os.getenv("NOTAM_API_URL", "").strip())


API_FIELDS = ("id", "airport", "operation", "time")


def leg_id(flight: str, leg: str, time_iso: str) -> str:
    """Mesma chave para a perna na chuva (impact.impacted) e nos NOTAMs: voo|Dep/Arv|horário UTC."""
    return f"{flight}|{leg}|{time_iso}"


def legs_at(flights: list[dict], icaos: set[str]) -> list[dict]:
    """Pernas dos voos nas bases: Dep = partida da base (STD), Arv = chegada na base (STA)."""
    out = []
    for f in flights:
        for leg, here, other, when, op in (("Dep", f["dep"], f["arr"], f["std"], "departure"),
                                           ("Arv", f["arr"], f["dep"], f["sta"], "arrival")):
            if here in icaos:
                t = when.strftime("%Y-%m-%dT%H:%M:%SZ")
                out.append({"id": leg_id(f["flight"], leg, t), "airport": here, "operation": op, "time": t,
                            "flight": f["flight"], "leg": leg, "other": other})
    return out


async def runway_check(legs: list[dict], margin_minutes: int = MARGIN_MIN) -> list[dict]:
    """Resultado da API para cada perna (mesma ordem). Erros viram NotamUnavailable."""
    if not enabled():
        raise NotamUnavailable("Consulta de NOTAMs de pista não configurada.")
    url = os.getenv("NOTAM_API_URL").strip().rstrip("/") + "/api/runway-check"
    headers = {"X-API-Key": os.getenv("NOTAM_API_KEY", "").strip()}
    results: list[dict] = []
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            for i in range(0, len(legs), BATCH):
                batch = [{k: leg[k] for k in API_FIELDS} for leg in legs[i:i + BATCH]]
                resp = await client.post(url, json={"legs": batch, "margin_minutes": margin_minutes}, headers=headers)
                resp.raise_for_status()
                results += resp.json()["legs"]
    except httpx.HTTPStatusError as e:
        log.error("API de NOTAMs %s: %s", e.response.status_code, e.response.text[:500])
        if e.response.status_code == 401:
            raise NotamUnavailable("Consulta de NOTAMs de pista recusada (chave de acesso inválida).")
        raise NotamUnavailable("Não foi possível consultar os NOTAMs de pista agora.")
    except (httpx.HTTPError, KeyError, ValueError) as e:
        log.error("API de NOTAMs inacessível: %s", e)
        raise NotamUnavailable("Não foi possível consultar os NOTAMs de pista agora.")
    return results


def index(legs: list[dict], results: list[dict]) -> tuple[dict[str, dict], dict[str, str]]:
    """(id da perna -> resultado da API, aeroporto -> erro) a partir da resposta do runway-check."""
    by_id, errors = {}, {}
    for leg, r in zip(legs, results):
        by_id[leg["id"]] = r
        if r.get("status") != "ok":
            errors[leg["airport"]] = r.get("error") or "sem dados de NOTAM"
    return by_id, errors
