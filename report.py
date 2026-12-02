"""PDF das condicoes previstas nas bases e dos voos afetados (horarios em UTC)."""
from datetime import datetime, timezone

from fpdf import FPDF
from fpdf.fonts import FontFace

from impact import relevant

UTC = timezone.utc
ACCENT = (10, 78, 162)
HEAD_BG = (238, 241, 245)
RAIN_BG = (233, 241, 252)


def _dt(iso: str) -> datetime:
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(UTC)


def _day(iso: str) -> str:
    return _dt(iso).strftime("%d/%m/%Y")


def _hour(iso: str) -> str:
    return _dt(iso).strftime("%H:%M")


def _tags(tags: list[list[str]]) -> str:
    return " + ".join(t[1] for t in tags)


STATUS_PT = {"sem_pista": "SEM PISTA", "atencao": "ATENÇÃO", "verificar": "VERIFICAR"}


def _rain(r: dict | None) -> str:
    if not r:
        return "sem previsão"
    return f"{_tags(r['tags']) or 'sem chuva'} ({r['intensity']:.1f} mm/h)".replace(".", ",")


def _route(x: dict) -> str:
    """Sempre partida -> chegada: 'SBSV -> SBKP', 'SBCF -> SBSV'."""
    dep, arr = (x["airport"], x["other"]) if x["leg"] == "Dep" else (x["other"], x["airport"])
    return f"{dep} -> {arr}"


def _pct(v) -> str:
    return "-" if v is None else f"{round(v)} %"


class _Doc(FPDF):
    def footer(self):
        self.set_y(-12)
        self.set_font("helvetica", size=8)
        self.set_text_color(123, 133, 148)
        self.cell(0, 6, f"NOTAM TW · página {self.page_no()}/{{nb}}", align="R")


def build_pdf(*, impacted: list[dict], bases: list[dict], window: dict, filename: str,
              generated: datetime | None = None, runway: dict | None = None) -> bytes:
    """impacted: impact.impacted(); bases: [{name, icao, hourly}] (hourly com "tags");
    window: {"from", "to"} ISO UTC; runway: app._runway() (pistas fechadas por NOTAM), opcional."""
    generated = generated or datetime.now(UTC)
    start, end = _dt(window["from"]), _dt(window["to"])
    pdf = _Doc(orientation="L", format="A4")
    pdf.set_auto_page_break(True, margin=16)
    pdf.set_margins(14, 14, 14)
    pdf.add_page()

    pdf.set_font("helvetica", "B", 16)
    pdf.set_text_color(15, 23, 32)
    pdf.cell(0, 9, "Voos sem pista operável (chuva x NOTAM)", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("helvetica", size=9)
    pdf.set_text_color(74, 85, 99)
    for line in (
        f"Período: {start:%d/%m/%Y %H:%M} a {end:%d/%m/%Y %H:%M} UTC (D+7 a D+15) · "
        f"bases: {', '.join(f'{b['name']} ({b['icao']})' for b in bases)}",
        f"Malha: {filename} · gerado em {generated:%d/%m/%Y %H:%M} UTC · horários em UTC",
        "Regra: no horário do voo (Dep = partida, Arv = chegada na base), pista que não opera com chuva ("
        + "; ".join(f"{b['icao']} {', '.join(b.get('dry_only', [])) or '-'}" for b in bases)
        + ") só é utilizável sem chuva (< 2,6 mm/h). SEM PISTA = nenhuma pista utilizável (NOTAM + chuva); "
        "ATENÇÃO = sem chuva, só sobra a pista que não opera com chuva.",
    ):
        pdf.multi_cell(0, 5, line, new_x="LMARGIN", new_y="NEXT")

    def title(text: str):
        pdf.ln(4)
        pdf.set_font("helvetica", "B", 12)
        pdf.set_text_color(*ACCENT)
        pdf.cell(0, 8, text, new_x="LMARGIN", new_y="NEXT")
        pdf.set_text_color(15, 23, 32)

    def table(headers: list[str], rows: list[list[str]], widths: tuple, shade: list[bool] | None = None):
        pdf.set_font("helvetica", size=8.5)
        heading = FontFace(emphasis="BOLD", color=(74, 85, 99), fill_color=HEAD_BG)
        with pdf.table(col_widths=widths, headings_style=heading, line_height=5.5,
                       borders_layout="HORIZONTAL_LINES", text_align="LEFT") as t:
            t.row(headers)
            for i, r in enumerate(rows):
                style = FontFace(fill_color=RAIN_BG) if shade and shade[i] else None
                t.row(r, style=style)

    # 1. voos afetados pela regra de operação (chuva x pistas abertas por NOTAM, no horário do voo)
    title(f"Voos afetados ({len(impacted)})")
    pdf.set_font("helvetica", size=9)
    if runway and runway.get("status") != "ok":
        pdf.multi_cell(0, 5, f"Atenção: {runway.get('message') or 'NOTAMs indisponíveis'} Voos com chuva no horário "
                             "aparecem como VERIFICAR.", new_x="LMARGIN", new_y="NEXT")
    for icao, err in sorted((runway or {}).get("errors", {}).items()):
        pdf.multi_cell(0, 5, f"{icao}: sem dados de NOTAM ({err}).", new_x="LMARGIN", new_y="NEXT")
    if impacted:
        table(["Situação", "Data", "Horário", "Voo", "Base", "Rota", "Motivo", "Chuva no horário", "NOTAM"],
              [[STATUS_PT[x["status"]], _day(x["time"]), _hour(x["time"]), x["flight"], x["airport"],
                _route(x), x["reason"],
                _rain(x["rain"]), ", ".join(n["number"] for n in x["notams"]) or "-"]
               for x in impacted],
              (24, 20, 14, 18, 14, 26, 82, 30, 22),
              [x["status"] == "sem_pista" for x in impacted])
    else:
        pdf.cell(0, 6, "Nenhum voo sem pista operável no horário (chuva x pistas fechadas por NOTAM).",
                 new_x="LMARGIN", new_y="NEXT")

    # 2. condicoes previstas em cada base no periodo
    for b in bases:
        hours = [h for h in b["hourly"] if relevant(h["tags"]) and start <= _dt(h["time"]) < end]
        title(f"Condições previstas · {b['name']} ({b['icao']})")
        if not hours:
            pdf.set_font("helvetica", size=9)
            pdf.cell(0, 6, "Nenhum horário com chuva ou pista molhada no período.", new_x="LMARGIN", new_y="NEXT")
            continue
        table(["Data", "Horário", "Condições", "Chance de chuva"],
              [[_day(h["time"]), _hour(h["time"]), _tags(h["tags"]), _pct(h["precipitation_probability"])]
               for h in hours],
              (30, 22, 120, 40),
              [(h.get("rain_intensity") or 0) >= 2.6 for h in hours])

    return bytes(pdf.output())
