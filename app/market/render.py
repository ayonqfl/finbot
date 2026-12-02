# finbot — Formatting helpers for deterministic, consistent number display

from datetime import datetime

CRORE = 10_000_000


def _num(v):
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def fnum(v, dp: int = 2) -> str:
    n = _num(v)
    return "-" if n is None else f"{n:,.{dp}f}"


def fint(v) -> str:
    n = _num(v)
    return "-" if n is None else f"{n:,.0f}"


def fpct(v, dp: int = 2) -> str:
    n = _num(v)
    return "-" if n is None else f"{n:+.{dp}f}%"


def fchg(v, dp: int = 2) -> str:
    n = _num(v)
    return "-" if n is None else f"{n:+,.{dp}f}"


def ftk(v) -> str:
    """Taka amount; crore for large values (1 crore = 10,000,000)."""
    n = _num(v)
    if n is None:
        return "-"
    if abs(n) >= CRORE:
        return f"Tk {n / CRORE:,.2f} cr"
    return f"Tk {n:,.0f}"


def fdate(d) -> str:
    """'20261201' -> '2026-12-01'; leaves other formats untouched."""
    if not d:
        return "-"
    s = str(d)
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:]}"
    return s


def fdate_long(d) -> str:
    s = fdate(d)
    try:
        return datetime.strptime(s, "%Y-%m-%d").strftime("%a %d %b %Y")
    except ValueError:
        return s


def _cell(v) -> str:
    s = "-" if v is None or v == "" else str(v)
    return (s.replace("|", "/").replace("<", "&lt;").replace(">", "&gt;")
             .replace("\r", " ").replace("\n", " "))


def md_table(headers: list[str], rows: list[list], html_cols: tuple[int, ...] = ()) -> str:
    """Markdown table. Columns listed in html_cols contain trusted server-built HTML (not escaped)."""
    if not rows:
        return "_No records._"
    out = ["| " + " | ".join(_cell(h) for h in headers) + " |",
           "|" + "|".join("---" for _ in headers) + "|"]
    for r in rows:
        out.append("| " + " | ".join(
            (str(c).replace("|", "/") if i in html_cols else _cell(c)) for i, c in enumerate(r)) + " |")
    return "\n".join(out)


def color(text: str, hex_color: str, bold: bool = True) -> str:
    """Server-side coloured span (rendered as-is by the chat frontend)."""
    return f'<span style="color:{hex_color}{";font-weight:600" if bold else ""}">{text}</span>'


def kv_table(pairs: list[tuple[str, str]]) -> str:
    pairs = [(k, v) for k, v in pairs if v not in (None, "", "-")]
    return md_table(["Metric", "Value"], [[k, v] for k, v in pairs])
