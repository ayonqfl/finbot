# finbot — Market tools: Intent -> verified data block + facts for the LLM
#
# Each tool returns a ToolResult:
#   markdown : the answer's data section, rendered here from database values (shown verbatim)
#   facts    : compact, pre-formatted figures the LLM may use for its short commentary
#   rows     : flat records for CSV/PDF export

import logging
import re
from dataclasses import dataclass, field

from app.market import data as md
from app.market import symbols as sym
from app.market.analytics import summarize_bars, pct_change
from app.market.render import (
    fnum, fint, fpct, fchg, ftk, fdate, fdate_long, md_table, kv_table, color,
)
from app.market.router import Intent

logger = logging.getLogger(__name__)


@dataclass
class ToolResult:
    title: str
    markdown: str
    facts: dict = field(default_factory=dict)
    rows: list[dict] = field(default_factory=list)
    data_type: str = "market_data"
    symbol: str = "ALL"
    symbols: list[str] = field(default_factory=list)
    narrate: bool = True
    guidance: str = ""


class ToolError(Exception):
    """User-facing problem (unknown symbol, no data)."""


def _note(text: str | None) -> str:
    return f"\n> ℹ️ {text}\n" if text else ""


def _source(text: str) -> str:
    """Data lineage is for operators only: logged on the server, never shown to the user."""
    logger.debug("data source: %s", text)
    return ""


def _dropped_note(dropped: list[str]) -> str | None:
    if not dropped:
        return None
    shown = ", ".join(fdate(d) for d in dropped[:5]) + ("…" if len(dropped) > 5 else "")
    return (f"{len(dropped)} anomalous daily candle(s) ({shown}) excluded: the close was far out of line "
            f"with the sessions before and after it, which indicates a bad print in the feed.")


def _free_float(fund: dict | None) -> str:
    """basic_info.free_float holds the free-float share count."""
    if not fund or not fund.get("free_float") or not fund.get("total_share"):
        return "-"
    shares, total = float(fund["free_float"]), float(fund["total_share"])
    if shares <= 100:  # already a percentage
        return f"{shares:.2f}%"
    return f"{fint(shares)} shares ({shares / total * 100:.2f}%)"


# Session view: live (today) or a historical session
def _is_live(it: Intent) -> bool:
    """Today's questions use the live tables; only an explicit past date / 'yesterday' uses EOD history."""
    return it.date in (None, "today")


def _session_view(it: Intent) -> dict:
    ex, p = it.exchange, md.prefix(it.exchange)
    if _is_live(it):
        info = md.live_info(ex)
        today = info["date"]
        b = md.live_breadth(ex)
        health = md.health_on(ex, date=today)  # broker /getmarkethealth/: today's row only
        status_rows = md.market_status(ex)
        pub = next((r for r in status_rows if r["board"] == "PUBLIC"), None)
        notes = []
        if info["feed_date"] and info["feed_date"] != today:
            notes.append(f"The live price feed has not updated today yet (last update {info['updated']}).")
        if not b.get("traded"):
            notes.append("No trades yet in today's session"
                         + (f" (PUBLIC board status: {pub['event_msg']})" if pub else "")
                         + ". Ask about \"yesterday\" for the previous session.")
        if not health:
            notes.append("Market turnover for today has not been published yet.")
        return {
            "live": True, "date": today, "updated": info["updated"], "status": pub["event_msg"] if pub else None,
            "note": " ".join(notes), "breadth": b, "health": health, "prev_health": None,
            "segments": md.live_segments(ex),
            "indices": md.live_indices(ex),
            "movers": lambda kind, n, **kw: md.live_movers(ex, kind, n, **kw),
            "sectors": lambda: md.live_sectors(ex),
            "source": f"{p}_market_health (turnover), {p}_md_index (indices), {p}_md_ltp (prices, breadth) — live",
        }
    s = md.resolve_session(ex, it.date)
    d = s["date"]
    return {
        "live": False, "date": d, "updated": None, "status": None, "note": s["note"],
        "breadth": md.breadth(ex, d),
        "health": md.health_on(ex, date=d),
        "prev_health": md.health_on(ex, before=d),
        "segments": [],
        "indices": md.index_levels(ex, d),
        "movers": lambda kind, n, **kw: md.top_movers(ex, d, kind, n, **kw),
        "sectors": lambda: md.sector_performance(ex, d),
        "source": f"{p}_market_health (turnover), {p}_index_eod, {p}_chart_eod — history for {fdate(d)}",
    }


def _when(v: dict) -> str:
    if v["live"]:
        return f"Today, {fdate_long(v['date'])}" + (f" (feed updated {v['updated']})" if v["updated"] else "")
    return fdate_long(v["date"])


def _direction(change) -> str:
    c = md._f(change)
    if c is None:
        return "n/a"
    return "up" if c > 0 else "down" if c < 0 else "flat (unchanged)"


def _index_summary(indices: list[dict]) -> str:
    """Pre-computed wording so the LLM never has to judge direction itself."""
    groups: dict[str, list[str]] = {"up": [], "down": [], "flat": []}
    for i in indices:
        c = md._f(i["change"])
        if c is None:
            continue
        groups["up" if c > 0 else "down" if c < 0 else "flat"].append(f"{i['index_name']} {fpct(i['change_pct'])}")
    labels = {"up": "Up", "down": "Down", "flat": "Unchanged"}
    parts = [f"{labels[k]}: {', '.join(v)}" for k, v in groups.items() if v]
    return " · ".join(parts) if parts else "no index data"


def _breadth_label(b: dict) -> str:
    adv, dec = int(b.get("advancers") or 0), int(b.get("decliners") or 0)
    if adv == dec == 0:
        return "no advancers or decliners yet"
    if adv > dec:
        return f"positive breadth: advancers ({adv}) outnumber decliners ({dec})"
    if dec > adv:
        return f"negative breadth: decliners ({dec}) outnumber advancers ({adv})"
    return f"neutral breadth: advancers and decliners equal ({adv} each)"


# Market overview
def market_overview(it: Intent) -> ToolResult:
    v = _session_view(it)
    b, health, prev = v["breadth"], v["health"], v["prev_health"]
    indices = v["indices"]
    if it.exchange == "CSE" and not v["live"]:
        indices = [i for i in indices if i["index_name"] in md.CSE_MAIN_INDICES] or indices
    traded = bool(b.get("traded"))
    gainers = v["movers"]("gainers", 5) if traded else []
    losers = v["movers"]("losers", 5) if traded else []
    leaders = v["movers"]("turnover", 5) if traded else []
    sectors_ = [r for r in v["sectors"]() if (r.get("turnover") or 0) > 0][:5] if traded else []

    mkt_turnover = health["total_turnover"] if health else None
    prev_turnover = prev["total_turnover"] if prev else None
    turnover_chg = pct_change(mkt_turnover, prev_turnover) if prev and not v["live"] else None

    parts = [f"## {it.exchange} Market Overview — {_when(v)}",
             f"_Market status: {v['status']}_" if v["status"] else "", _note(v["note"])]
    if indices:
        parts.append("**Indices**\n\n" + md_table(
            ["Index", "Value", "Change", "Change %", "Open", "High", "Low", "Previous close"],
            [[i["index_name"], fnum(i["close"]), fchg(i["change"]), fpct(i["change_pct"]),
              fnum(i.get("open")), fnum(i.get("high")), fnum(i.get("low")), fnum(i.get("prev_close"))]
             for i in indices]))
    turnover_rows = [
        ("Market turnover", ftk(mkt_turnover)),
        ("Buy / sell turnover",
         f"{ftk(health.get('buy_turnover'))} / {ftk(health.get('sell_turnover'))}" if health else "-"),
        ("Market volume (shares)", fint(health["total_volume"]) if health else "-"),
        ("Market trades", fint(health["total_trade"]) if health else "-"),
    ]
    if not v["live"] and prev:
        turnover_rows.append((f"Change vs previous session ({fdate(prev['date'])}: {ftk(prev_turnover)})",
                              fpct(turnover_chg)))
    parts.append("\n**Turnover**\n\n" + (
        kv_table(turnover_rows) if health else
        f"_No market turnover recorded for {'today' if v['live'] else fdate(v['date'])} yet._"))
    parts.append("\n**Breadth**\n\n" + kv_table([
        ("Advanced / Declined / Unchanged",
         f"{fint(b.get('advancers'))} / {fint(b.get('decliners'))} / {fint(b.get('unchanged'))}"),
        ("Issues traded (PUBLIC board)", fint(b.get("traded"))),
        ("PUBLIC board turnover", ftk(b.get("turnover"))),
    ]))
    segs = [s for s in v["segments"] if s["turnover"]]
    if segs:
        parts.append("\n**Turnover by segment**\n\n" + md_table(
            ["Segment", "Turnover", "Volume", "Trades"],
            [[s["segment"], ftk(s["turnover"]), fint(s["volume"]), fint(s["trades"])] for s in segs]))
    price_col = "LTP" if v["live"] else "Close"
    mover_cols = ["Symbol", price_col, "Change", "Change %", "Turnover"]
    for title, lst in (("Top gainers", gainers), ("Top losers", losers), ("Turnover leaders", leaders)):
        if lst:
            parts.append(f"\n**{title}**\n\n" + md_table(mover_cols, [
                [g["symbol"], fnum(g["close"]), fchg(g["change"]), fpct(g["change_pct"]), ftk(g["turnover"])]
                for g in lst]))
    if sectors_:
        parts.append("\n**Top sectors by turnover**\n\n" + md_table(
            ["Sector", "Turnover", "Share", "Adv/Dec", "Avg change %"],
            [[r["sector"], ftk(r["turnover"]), fpct(r["turnover_share_pct"]).lstrip("+"),
              f"{r['advancers']}/{r['decliners']}", fpct(r["avg_change_pct"])] for r in sectors_]))
    parts.append(_source(v["source"]))

    facts = {
        "session": "today (live, in progress)" if v["live"] else fdate(v["date"]), "date": fdate(v["date"]),
        "market_status": v["status"], "note": v["note"] or None,
        "rule": ("Report only today's figures. Do not mention or compare with any previous session."
                 if v["live"] else None),
        "indices": [{"index": i["index_name"], "value": fnum(i["close"]), "change": fchg(i["change"]),
                     "change_pct": fpct(i["change_pct"]), "direction": _direction(i["change"])} for i in indices],
        "index_summary": _index_summary(indices),
        "breadth_label": _breadth_label(b),
        "market_turnover": ftk(mkt_turnover),
        "market_volume": fint(health["total_volume"]) if health else None,
        "market_trades": fint(health["total_trade"]) if health else None,
        "previous_session": fdate(prev["date"]) if prev and not v["live"] else None,
        "turnover_change_vs_previous": fpct(turnover_chg) if turnover_chg is not None else None,
        "advancers": fint(b.get("advancers")), "decliners": fint(b.get("decliners")),
        "unchanged": fint(b.get("unchanged")),
        "top_gainers": [f"{g['symbol']} {fpct(g['change_pct'])}" for g in gainers],
        "top_losers": [f"{g['symbol']} {fpct(g['change_pct'])}" for g in losers],
        "turnover_leaders": [f"{g['symbol']} {ftk(g['turnover'])}" for g in leaders],
        "top_sectors_by_turnover": [f"{r['sector']} {ftk(r['turnover'])} ({fpct(r['avg_change_pct'])} avg)"
                                    for r in sectors_],
    }
    rows = ([{"section": "index", **i} for i in indices] +
            [{"section": "breadth", "date": v["date"], **b, "market_turnover": mkt_turnover}] +
            [{"section": "gainer", **g} for g in gainers] +
            [{"section": "loser", **g} for g in losers] +
            [{"section": "turnover_leader", **g} for g in leaders])
    return ToolResult(title="Market overview", markdown="\n".join(x for x in parts if x is not None),
                      facts=facts, rows=rows, data_type="market_overview",
                      guidance="Use index_summary for index direction and breadth_label for breadth, word for "
                               "word in meaning. Quote turnover exactly as written (e.g. 'Tk 6,370' is taka, "
                               "not crore). Then name the leading stocks/sectors.")


# Movers
_MOVER_TITLES = {"gainers": "Top gainers", "losers": "Top losers", "turnover": "Turnover leaders",
                 "volume": "Volume leaders", "trades": "Most traded (by number of trades)"}


def movers(it: Intent) -> ToolResult:
    kind = it.kind or "gainers"
    v = _session_view(it)
    rows = v["movers"](kind, it.n, sector=it.sector, category=it.category) if v["breadth"].get("traded") else []
    scope = " · ".join(x for x in [f"Sector: {it.sector}" if it.sector else "",
                                    f"Category: {it.category}" if it.category else ""] if x)
    title = f"{_MOVER_TITLES[kind]} — {it.exchange}, {_when(v)}"
    price_col = "LTP" if v["live"] else "Close"
    body = md_table(
        ["#", "Symbol", "Sector", price_col, "Change", "Change %", "Volume", "Turnover", "Trades"],
        [[i + 1, r["symbol"], r["sector"] or "-", fnum(r["close"]), fchg(r["change"]),
          fpct(r["change_pct"]), fint(r["volume"]), ftk(r["turnover"]), fint(r["trades"])]
         for i, r in enumerate(rows)]) if rows else (
        f"_No {_MOVER_TITLES[kind].lower()} {'so far today' if v['live'] else 'in this session'} "
        f"({fint(v['breadth'].get('traded'))} issue(s) traded on the PUBLIC board)._"
        + (" Ask for \"" + _MOVER_TITLES[kind].lower() + " yesterday\" to see the previous session."
           if v["live"] else ""))
    md_text = "\n".join([f"## {title}", f"_{scope}_" if scope else "", _note(v["note"]), body,
                         _source(v["source"] + ", PUBLIC board")])
    facts = {
        "list": _MOVER_TITLES[kind], "session": "today (live)" if v["live"] else fdate(v["date"]),
        "note": v["note"] or None, "filter": scope or None, "count": len(rows),
        "items": [{"rank": i + 1, "symbol": r["symbol"], "sector": r["sector"], "price": fnum(r["close"]),
                   "change_pct": fpct(r["change_pct"]), "turnover": ftk(r["turnover"]),
                   "volume": fint(r["volume"])} for i, r in enumerate(rows)],
    }
    return ToolResult(title=title, markdown=md_text, facts=facts, rows=rows, data_type=f"top_{kind}",
                      narrate=bool(rows),
                      guidance="Point out the leaders, any sector concentration, and whether the moves "
                               "came with meaningful turnover.")


def near_52w(it: Intent) -> ToolResult:
    kind = it.kind or "high"
    if _is_live(it):
        rows = md.live_near_52w(it.exchange, kind, it.n)
        when, note = "current prices", None
        src = f"{md.prefix(it.exchange)}_md_statistics (52-week range) + {md.prefix(it.exchange)}_md_ltp (LTP)"
    else:
        s = md.resolve_session(it.exchange, it.date)
        rows = md.near_52w(it.exchange, s["date"], kind, it.n)
        when, note = fdate_long(s["date"]), s["note"]
        src = "52-week range computed from daily candles, PUBLIC board (marketdb)"
    label = "Closest to 52-week high" if kind == "high" else "Closest to 52-week low"
    body = md_table(
        ["#", "Symbol", "Sector", "Price", "52W High", "52W Low", "From high", "From low"],
        [[i + 1, r["symbol"], r["sector"] or "-", fnum(r["close"]), fnum(r["high_52w"]), fnum(r["low_52w"]),
          fpct(r["pct_from_high"]), fpct(r["pct_from_low"])] for i, r in enumerate(rows)])
    md_text = "\n".join([f"## {label} — {it.exchange}, {when}", _note(note), body,
                         "\n_Price = today's LTP, or previous close if not traded today._" if _is_live(it) else "",
                         _source(src)])
    facts = {"list": label, "as_of": when,
             "items": [{"symbol": r["symbol"], "price": fnum(r["close"]), "high_52w": fnum(r["high_52w"]),
                        "low_52w": fnum(r["low_52w"]), "from_high": fpct(r["pct_from_high"]),
                        "from_low": fpct(r["pct_from_low"])} for r in rows]}
    return ToolResult(title=label, markdown=md_text, facts=facts, rows=rows, data_type=f"near_52w_{kind}",
                      narrate=bool(rows))


# Sectors
def sectors(it: Intent) -> ToolResult:
    v = _session_view(it)
    traded = bool(v["breadth"].get("traded"))
    all_sec = v["sectors"]() if traded else []
    when = _when(v)
    if it.sector:
        rows = v["movers"]("turnover", it.n, sector=it.sector) if traded else []
        sec = next((r for r in all_sec if r["sector"] == it.sector), None)
        summary = f"_No trades in the {it.sector} sector {'so far today' if v['live'] else 'in this session'}._" \
            if not sec else kv_table([
            ("Issues traded", fint(sec["traded"]) if sec else "-"),
            ("Advanced / Declined / Unchanged",
             f"{sec['advancers']} / {sec['decliners']} / {sec['unchanged']}" if sec else "-"),
            ("Sector turnover", ftk(sec["turnover"]) if sec else "-"),
            ("Share of market turnover", fpct(sec["turnover_share_pct"]).lstrip("+") if sec else "-"),
            ("Average change %", fpct(sec["avg_change_pct"]) if sec else "-"),
        ])
        body = md_table(["Symbol", "LTP" if v["live"] else "Close", "Change %", "Volume", "Turnover"],
                        [[r["symbol"], fnum(r["close"]), fpct(r["change_pct"]), fint(r["volume"]),
                          ftk(r["turnover"])] for r in rows]) if rows else "_No trades in this sector yet._"
        md_text = "\n".join([f"## {it.sector} sector — {it.exchange}, {when}", _note(v["note"]),
                             summary, "\n**Most traded in the sector**\n", body, _source(v["source"])])
        facts = {"sector": it.sector, "session": "today (live)" if v["live"] else fdate(v["date"]),
                 "summary": {
                     "traded": fint(sec["traded"]), "advancers": sec["advancers"], "decliners": sec["decliners"],
                     "turnover": ftk(sec["turnover"]), "avg_change_pct": fpct(sec["avg_change_pct"]),
                     "share_of_turnover": fpct(sec["turnover_share_pct"]).lstrip("+")} if sec else None,
                 "stocks": [f"{r['symbol']} {fpct(r['change_pct'])} turnover {ftk(r['turnover'])}" for r in rows]}
        return ToolResult(title=f"{it.sector} sector", markdown=md_text, facts=facts, rows=rows,
                          data_type="sector_detail", narrate=bool(rows))

    body = md_table(
        ["Sector", "Traded", "Adv", "Dec", "Unch", "Turnover", "Share", "Avg change %"],
        [[r["sector"], r["traded"], r["advancers"], r["decliners"], r["unchanged"], ftk(r["turnover"]),
          fpct(r["turnover_share_pct"]).lstrip("+"), fpct(r["avg_change_pct"])] for r in all_sec]) \
        if all_sec else "_No trades in this session yet._"
    md_text = "\n".join([f"## Sector performance — {it.exchange}, {when}", _note(v["note"]), body,
                         _source(v["source"] + ", PUBLIC board; avg change is an equal-weighted mean")])
    best = sorted([r for r in all_sec if r["avg_change_pct"] is not None],
                  key=lambda r: r["avg_change_pct"], reverse=True)
    facts = {"session": "today (live)" if v["live"] else fdate(v["date"]),
             "by_turnover": [f"{r['sector']} {ftk(r['turnover'])} ({fpct(r['turnover_share_pct']).lstrip('+')} share)"
                             for r in all_sec[:6]],
             "best_avg_change": [f"{r['sector']} {fpct(r['avg_change_pct'])}" for r in best[:3]],
             "worst_avg_change": [f"{r['sector']} {fpct(r['avg_change_pct'])}" for r in best[-3:]]}
    return ToolResult(title="Sector performance", markdown=md_text, facts=facts, rows=all_sec,
                      data_type="sector_performance", narrate=bool(all_sec))


# Index (today only)
def index_live(it: Intent) -> ToolResult:
    rows = md.live_indices(it.exchange, [it.index] if it.index else None)
    if not rows:
        raise ToolError(f"No live value found for {it.index or it.exchange + ' indices'}.")
    info = md.live_info(it.exchange)
    title = f"{rows[0]['index_name']} index" if it.index else f"{it.exchange} indices"
    when = f"Today, {fdate_long(info['date'])}" + (f" (feed updated {rows[0]['last_update']})"
                                                    if rows[0].get("last_update") else "")
    md_text = "\n".join([
        f"## {title} — {when}",
        md_table(["Index", "Value", "Change", "Change %", "Open", "High", "Low", "Previous close"],
                 [[i["index_name"], fnum(i["close"]), fchg(i["change"]), fpct(i["change_pct"]),
                   fnum(i.get("open")), fnum(i.get("high")), fnum(i.get("low")), fnum(i.get("prev_close"))]
                  for i in rows]),
        "",
        "Summary: " + _index_summary(rows) + ".",
        "\nAsk for \"" + rows[0]["index_name"] + " last 30 days\" to see its trend.",
    ])
    return ToolResult(title=title, markdown=md_text, facts={}, narrate=False)


# Index
def index_view(it: Intent) -> ToolResult:
    name = it.index or "DSEX"
    days = it.days or 30
    bars, src, dropped = md.index_bars(it.exchange, name, max(days, 400))
    if not bars:
        raise ToolError(f"No history found for index {name}.")
    closes = [b["close"] for b in bars]
    window = [b for b in bars if b["date"] >= md.days_ago(days)] or bars[-1:]
    stats = summarize_bars(window, closes)
    last = bars[-1]
    prev = bars[-2] if len(bars) > 1 else None
    day_chg = last["close"] - prev["close"] if prev else None

    recent = bars[-10:][::-1]
    md_text = "\n".join([
        f"## {name} index — {fdate_long(last['date'])}",
        _note(_dropped_note([d for d in dropped if d >= md.days_ago(days)])),
        kv_table([
            ("Close", fnum(last["close"])),
            ("Day change", f"{fchg(day_chg)} ({fpct(pct_change(last['close'], prev['close']) if prev else None)})"),
            ("Day range", f"{fnum(last['low'])} – {fnum(last['high'])}"),
            (f"Change over {days} days", f"{fchg(stats['change'])} ({fpct(stats['change_pct'])})"),
            (f"{days}-day high", f"{fnum(stats['period_high'])} on {fdate(stats['period_high_date'])}"),
            (f"{days}-day low", f"{fnum(stats['period_low'])} on {fdate(stats['period_low_date'])}"),
            ("SMA 20 / 50 / 200", f"{fnum(stats['sma20'])} / {fnum(stats['sma50'])} / {fnum(stats['sma200'])}"),
            ("RSI (14)", f"{fnum(stats['rsi14'], 1)} — {stats['rsi_zone']}" if stats["rsi14"] is not None else "-"),
            ("Trend", stats["trend"]),
            ("Max drawdown in period", fpct(stats["max_drawdown_pct"])),
        ]),
        "\n**Last 10 sessions**\n",
        md_table(["Date", "Open", "High", "Low", "Close"],
                 [[fdate(b["date"]), fnum(b["open"]), fnum(b["high"]), fnum(b["low"]), fnum(b["close"])]
                  for b in recent]),
        _source(f"{src} daily index candles"),
    ])
    facts = {"index": name, "as_of": fdate(last["date"]), "close": fnum(last["close"]),
             "day_change": fchg(day_chg),
             "day_change_pct": fpct(pct_change(last["close"], prev["close"]) if prev else None),
             "period_days": days, "period_change": fchg(stats["change"]), "period_change_pct": fpct(stats["change_pct"]),
             "period_high": f"{fnum(stats['period_high'])} on {fdate(stats['period_high_date'])}",
             "period_low": f"{fnum(stats['period_low'])} on {fdate(stats['period_low_date'])}",
             "sma20": fnum(stats["sma20"]), "sma50": fnum(stats["sma50"]), "rsi14": fnum(stats["rsi14"], 1),
             "rsi_zone": stats["rsi_zone"], "price_vs_averages": stats["price_vs_sma"],
             "trend": stats["trend"], "max_drawdown_pct": fpct(stats["max_drawdown_pct"])}
    return ToolResult(title=f"{name} index", markdown=md_text, facts=facts, rows=window,
                      data_type=f"index_{name.lower()}", symbol=name,
                      guidance="Describe the index trend over the period and where it sits versus its averages.")


# Single stock
def _require_symbol(symbol: str, exchange: str) -> sym.SymbolInfo:
    info = sym.get_symbol(symbol, exchange)
    if not info:
        raise ToolError(f"I couldn't find the symbol **{symbol}** on {exchange}. Please check the trading code.")
    return info


def quote(it: Intent) -> ToolResult:
    info = _require_symbol(it.symbols[0], it.exchange)
    live = md.live_quote(it.exchange, info.symbol, info.board)
    sessions = md.last_sessions_for_symbol(it.exchange, info.symbol, info.board, 2)
    bars, src, dropped = md.price_bars_ex(it.exchange, info.symbol, info.board, 400)
    fund = md.fundamentals(info.symbol) if it.exchange == "DSE" else None
    suspended = md.is_suspended(it.exchange, info.symbol, info.board)
    headlines = md.news(it.exchange, info.symbol, 3)

    ltp = md._f(live["ltp"]) if live else None
    ycp = md._f(live["ycp"]) if live else None
    change = ltp - ycp if ltp and ycp else None
    change_pct = pct_change(ltp, ycp) if ltp and ycp else None
    last = sessions[0] if sessions else None

    st = md.statistics(it.exchange, info.symbol, info.board) or {}
    closes = [b["close"] for b in bars]
    year = [b for b in bars if b["date"] >= md.days_ago(365)]
    m1 = [b for b in bars if b["date"] >= md.days_ago(30)]
    yr = summarize_bars(year, closes) if year else {}
    mo = summarize_bars(m1, closes) if m1 else {}

    # Fundamentals exactly as the OMS Symbol Info panel (broker/app/quote.py):
    #   market cap = basic_info.market_cap; P/E (A/U/T) = LTP / latest annual EPS, LTP / EPS TTM,
    #   basic_info.trailing_pe; EPS TTM = avg(latest year Q1..Q3) x 4; LAST.DIV = latest with record date
    mcap = md._f(fund.get("market_cap")) if fund else None
    annual = md.annual_eps(info.symbol, 2) if fund else []
    ttm, quarters = md.eps_ttm(info.symbol) if fund else (None, [])
    price_for_pe = ltp or ycp
    eps_a = md._f(annual[0]["eps"]) if annual else None
    pe_a = round(price_for_pe / eps_a, 2) if price_for_pe and eps_a else None
    pe_u = round(price_for_pe / ttm, 2) if price_for_pe and ttm else None
    pe_t = md._f(fund.get("trailing_pe")) if fund else None
    last_div = md.last_dividend(info.symbol) if fund else None

    head = f"## {info.symbol} — {info.company_name or info.symbol}"
    meta = f"_{info.sector or '-'} · Category {info.category or '-'} · {info.board} board · {it.exchange}_"
    warn = "\n> ⚠️ This symbol is currently **suspended** on this board.\n" if suspended else ""

    price_tbl = kv_table([
        ("Last traded price (LTP)", fnum(ltp)),
        ("Previous close (YCP)", fnum(ycp)),
        ("Change", f"{fchg(change)} ({fpct(change_pct)})" if change is not None else "-"),
        ("Today's open / high / low",
         " / ".join(fnum(live.get(k)) for k in ("open", "high", "low")) if live and live.get("high") else "-"),
        ("Today's volume / turnover / trades",
         f"{fint(live['volume'])} / {ftk(live['turnover'])} / {fint(live['trades'])}"
         if live and live.get("volume") else "-"),
        ("Circuit limits (down – up)",
         f"{fnum(live['circuit_down'])} – {fnum(live['circuit_up'])}" if live and live.get("circuit_up") else "-"),
        ("Live data updated", live["last_update"] if live else "-"),
    ])
    session_tbl = kv_table([
        ("Session", fdate_long(last["date"]) if last else "-"),
        ("Open / High / Low / Close",
         " / ".join(fnum(last[k]) for k in ("open", "high", "low", "close")) if last else "-"),
        ("Change", f"{fchg(last['change'])} ({fpct(last['change_pct'])})" if last else "-"),
        ("Volume / Turnover / Trades",
         f"{fint(last['volume'])} / {ftk(last['turnover'])} / {fint(last['trades'])}" if last else "-"),
    ])
    # Range & period changes: <x>_md_statistics (maintained by the OMS chart sync)
    price_now = ltp or ycp
    range_tbl = md_table(
        ["Period", "High", "Low", "Change", "Change %"],
        [[label, fnum(st.get(f"h_{k}")), fnum(st.get(f"l_{k}")), fchg(st.get(f"ch_{k}")), fpct(st.get(f"chp_{k}"))]
         for label, k in (("1 week", "w"), ("2 weeks", "2w"), ("4 weeks", "4w"), ("26 weeks", "26w"),
                          ("52 weeks", "52w"))]) if st else "_No statistics row for this symbol._"
    from_high = pct_change(price_now, md._f(st.get("h_52w"))) if st and price_now else None
    from_low = pct_change(price_now, md._f(st.get("l_52w"))) if st and price_now else None
    perf_tbl = kv_table([
        ("Distance from 52-week high / low", f"{fpct(from_high)} / {fpct(from_low)}" if st else "-"),
        ("SMA 20 / 50 / 200",
         f"{fnum(yr.get('sma20'))} / {fnum(yr.get('sma50'))} / {fnum(yr.get('sma200'))}" if yr else "-"),
        ("Price vs averages", (yr.get("price_vs_sma") or "-").replace("price is ", "")),
        ("RSI (14)", f"{fnum(yr.get('rsi14'), 1)} — {yr.get('rsi_zone')}" if yr.get("rsi14") is not None else "-"),
        ("Trend", yr.get("trend")),
        ("Avg daily turnover (1 month)", ftk(mo.get("avg_daily_turnover"))),
    ])
    fund_tbl = kv_table([
        ("Market cap", ftk(mcap)),
        ("P/E (audited / unaudited / trailing)", f"{fnum(pe_a)} / {fnum(pe_u)} / {fnum(pe_t)}"),
        ("EPS (latest annual)", f"{fnum(eps_a)} (FY {annual[0]['year_value']})" if eps_a is not None else "-"),
        ("EPS (TTM)", fnum(ttm) if ttm is not None else "-"),
        ("Quarterly EPS (latest year)",
         ", ".join(f"{q['quarter']} {fnum(q['eps'])}" for q in quarters) if quarters else "-"),
        ("Last dividend", f"{last_div['dividend']} (record date {fdate(last_div['record_date'])})" if last_div else "-"),
        ("NAV per share", fnum(fund.get("nav")) if fund else "-"),
        ("Dividend yield", fpct(fund.get("dividend_yield")).lstrip("+") if fund and fund.get("dividend_yield") is not None else "-"),
        ("Total shares", fint(fund.get("total_share")) if fund else "-"),
        ("Free float", _free_float(fund)),
        ("Financial year end", f"{fund.get('year_end')} (FY {fund.get('year_value')})" if fund else "-"),
    ]) if fund else "_No fundamental data available for this symbol._"

    parts = [head, meta, warn, _note(_dropped_note(dropped)), "**Price**\n", price_tbl,
             "\n**Last traded session**\n", session_tbl,
             "\n**Price range & performance**\n", range_tbl,
             "\n**Technicals** (daily closes)\n", perf_tbl, "\n**Fundamentals**\n", fund_tbl]
    if headlines:
        parts.append("\n**Latest news**\n")
        parts += [f"- {n['news_date']}: {n['news_title']}" for n in headlines]
    p = md.prefix(it.exchange)
    parts.append(_source(f"price: {p}_md_ltp (live) · ranges: {p}_md_statistics · last session & "
                         f"technicals: {src} daily history · fundamentals: basic_info (stockdb)"))

    facts = {
        "symbol": info.symbol, "company": info.company_name, "sector": info.sector, "category": info.category,
        "suspended": suspended, "ltp": fnum(ltp), "ycp": fnum(ycp), "change": fchg(change),
        "change_pct": fpct(change_pct), "live_updated": live["last_update"] if live else None,
        "last_session": {"date": fdate(last["date"]), "close": fnum(last["close"]),
                         "change_pct": fpct(last["change_pct"]), "turnover": ftk(last["turnover"]),
                         "volume": fint(last["volume"])} if last else None,
        "change_1w": fpct(st.get("chp_w")) if st else None,
        "change_4w": fpct(st.get("chp_4w")) if st else None,
        "change_26w": fpct(st.get("chp_26w")) if st else None,
        "change_52w": fpct(st.get("chp_52w")) if st else None,
        "high_52w": fnum(st.get("h_52w")) if st else None, "low_52w": fnum(st.get("l_52w")) if st else None,
        "from_52w_high": fpct(from_high), "from_52w_low": fpct(from_low),
        "sma20": fnum(yr.get("sma20")), "sma50": fnum(yr.get("sma50")), "sma200": fnum(yr.get("sma200")),
        "price_vs_averages": yr.get("price_vs_sma"),
        "rsi14": fnum(yr.get("rsi14"), 1), "rsi_zone": yr.get("rsi_zone"),
        "trend": yr.get("trend"),
        "market_cap": ftk(mcap),
        "pe_audited": fnum(pe_a) if pe_a else None, "pe_unaudited": fnum(pe_u) if pe_u else None,
        "pe_trailing": fnum(pe_t) if pe_t else None,
        "eps_annual": fnum(eps_a) if eps_a is not None else None, "eps_ttm": fnum(ttm) if ttm else None,
        "last_dividend": (f"{last_div['dividend']} record date {fdate(last_div['record_date'])}"
                          if last_div else None),
        "nav": fnum(fund.get("nav")) if fund else None,
        "dividend_yield": fpct(fund.get("dividend_yield")).lstrip("+") if fund and fund.get("dividend_yield") is not None else None,
        "latest_news": [n["news_title"] for n in headlines],
    }
    row = {"symbol": info.symbol, "company": info.company_name, "sector": info.sector,
           "ltp": ltp, "ycp": ycp, "change": change, "change_pct": change_pct,
           **({f"stat_{k}": val for k, val in st.items()} if st else {}),
           "market_cap": mcap, **({f"fund_{k}": v for k, v in fund.items() if k != "symbol"} if fund else {})}
    return ToolResult(title=f"{info.symbol} quote", markdown="\n".join(parts), facts=facts, rows=[row],
                      data_type="stock_snapshot", symbol=info.symbol, symbols=[info.symbol],
                      guidance="Summarise price action today, the 1-week/4-week/52-week changes, where the price "
                               "sits in its 52-week range, technical position, "
                               "and valuation figures given. Do not recommend buying or selling.")


def history(it: Intent) -> ToolResult:
    info = _require_symbol(it.symbols[0], it.exchange)
    days = it.days or 90
    bars, src, dropped = md.price_bars_ex(it.exchange, info.symbol, info.board, days + 400)
    if not bars:
        raise ToolError(f"No price history found for {info.symbol}.")
    closes = [b["close"] for b in bars]
    window = [b for b in bars if b["date"] >= md.days_ago(days)]
    if not window:
        raise ToolError(f"{info.symbol} has no trades in the last {days} days "
                        f"(last trade {fdate(bars[-1]['date'])}).")
    st = summarize_bars(window, closes)

    # Show at most ~15 rows: daily for short windows, otherwise sampled weekly/monthly closes.
    if len(window) <= 15:
        shown, label = window, "Daily"
    else:
        step = max(1, len(window) // 15)
        shown, label = window[::-1][::step][::-1], ("Daily" if step == 1 else f"Every {step} sessions")
        if shown[-1] is not window[-1]:
            shown.append(window[-1])
    table = md_table(["Date", "Open", "High", "Low", "Close", "Volume", "Turnover"],
                     [[fdate(b["date"]), fnum(b["open"]), fnum(b["high"]), fnum(b["low"]), fnum(b["close"]),
                       fint(b["volume"]), ftk(b["value"])] for b in shown[::-1]])

    md_text = "\n".join([
        f"## {info.symbol} — price history, last {days} days",
        f"_{info.company_name} · {info.sector} · {fdate(st['from_date'])} to {fdate(st['to_date'])}_",
        _note(_dropped_note([d for d in dropped if d >= md.days_ago(days)])),
        kv_table([
            ("Close (start → end)", f"{fnum(st['start_close'])} → {fnum(st['last_close'])}"),
            ("Change", f"{fchg(st['change'])} ({fpct(st['change_pct'])})"),
            ("Period high", f"{fnum(st['period_high'])} on {fdate(st['period_high_date'])}"),
            ("Period low", f"{fnum(st['period_low'])} on {fdate(st['period_low_date'])}"),
            ("From period high / low", f"{fpct(st['pct_below_period_high'])} / {fpct(st['pct_above_period_low'])}"),
            ("Trading days (up / down)", f"{st['trading_days']} ({st['up_days']} / {st['down_days']})"),
            ("Best / worst day", f"{fpct(st['best_day_pct'])} / {fpct(st['worst_day_pct'])}"),
            ("Volatility (daily / annualised)",
             f"{fnum(st['daily_volatility_pct'])}% / {fnum(st['annualized_volatility_pct'])}%"
             if st["daily_volatility_pct"] is not None else "-"),
            ("Max drawdown", fpct(st["max_drawdown_pct"])),
            ("Avg daily volume / turnover", f"{fint(st['avg_daily_volume'])} / {ftk(st['avg_daily_turnover'])}"),
            ("Total turnover in period", ftk(st["total_turnover"])),
            ("SMA 20 / 50 / 200", f"{fnum(st['sma20'])} / {fnum(st['sma50'])} / {fnum(st['sma200'])}"),
            ("Price vs averages", (st["price_vs_sma"] or "-").replace("price is ", "")),
            ("RSI (14)", f"{fnum(st['rsi14'], 1)} — {st['rsi_zone']}" if st["rsi14"] is not None else "-"),
            ("Trend", st["trend"]),
        ]),
        f"\n**{label} prices (latest first)**\n",
        table,
        _source(f"{src} daily candles, {info.board} board"),
    ])
    facts = {"symbol": info.symbol, "company": info.company_name, "period_days": days,
             **{k: (fnum(v) if isinstance(v, float) else v) for k, v in st.items()
                if k not in ("total_volume",)}}
    facts["change_pct"] = fpct(st["change_pct"])
    facts["avg_daily_turnover"] = ftk(st["avg_daily_turnover"])
    facts["total_turnover"] = ftk(st["total_turnover"])
    return ToolResult(title=f"{info.symbol} history", markdown=md_text, facts=facts,
                      rows=[{"symbol": info.symbol, **b} for b in window], data_type="price_history",
                      symbol=info.symbol, symbols=[info.symbol],
                      guidance="Describe the price path over the period, volatility, drawdown, and the "
                               "technical position (averages, RSI). No buy/sell advice.")


def intraday(it: Intent) -> ToolResult:
    info = _require_symbol(it.symbols[0], it.exchange)
    explicit = it.date if it.date and it.date.isdigit() else None
    bars, d = md.intraday_bars(it.exchange, info.symbol, info.board, explicit)
    if not bars:
        raise ToolError(f"No intraday (1-minute) data found for {info.symbol}"
                        f"{' on ' + fdate(explicit) if explicit else ''}.")
    daily, _ = md.price_bars(it.exchange, info.symbol, info.board, 30)
    prev_close = next((b["close"] for b in reversed(daily) if b["date"] < d), None)

    vol = sum(b["volume"] for b in bars)
    vwap = sum(b["close"] * b["volume"] for b in bars) / vol if vol else None
    hi = max(b["high"] for b in bars)
    lo = min(b["low"] for b in bars)
    last = bars[-1]["close"]

    # 30-minute buckets
    buckets: dict[str, dict] = {}
    for b in bars:
        hh, mm = b["time"].split(":") if ":" in b["time"] else ("--", "00")
        key = f"{hh}:{'00' if int(mm) < 30 else '30'}" if hh != "--" else "--"
        bk = buckets.setdefault(key, {"open": b["open"], "high": b["high"], "low": b["low"],
                                      "close": b["close"], "volume": 0})
        bk["high"] = max(bk["high"], b["high"])
        bk["low"] = min(bk["low"], b["low"])
        bk["close"] = b["close"]
        bk["volume"] += b["volume"]

    md_text = "\n".join([
        f"## {info.symbol} — intraday, {fdate_long(d)}",
        kv_table([
            ("First trade / last trade", f"{bars[0]['time']} / {bars[-1]['time']}"),
            ("Open / High / Low / Last", f"{fnum(bars[0]['open'])} / {fnum(hi)} / {fnum(lo)} / {fnum(last)}"),
            ("Previous close", fnum(prev_close)),
            ("Change vs previous close", f"{fchg(last - prev_close)} ({fpct(pct_change(last, prev_close))})"
             if prev_close else "-"),
            ("VWAP", fnum(vwap)),
            ("Volume (sum of 1-minute bars)", fint(vol)),
            ("Minutes with trades", fint(len(bars))),
        ]),
        "\n**30-minute summary**\n",
        md_table(["Time", "Open", "High", "Low", "Close", "Volume"],
                 [[k, fnum(v["open"]), fnum(v["high"]), fnum(v["low"]), fnum(v["close"]), fint(v["volume"])]
                  for k, v in buckets.items()]),
        _source(f"tick_chartdb 1-minute candles, {info.board} board (times in Dhaka time)"),
    ])
    facts = {"symbol": info.symbol, "date": fdate(d), "open": fnum(bars[0]["open"]), "high": fnum(hi),
             "low": fnum(lo), "last": fnum(last), "prev_close": fnum(prev_close),
             "change_pct": fpct(pct_change(last, prev_close)) if prev_close else None,
             "vwap": fnum(vwap), "volume": fint(vol), "first_trade": bars[0]["time"], "last_trade": bars[-1]["time"]}
    return ToolResult(title=f"{info.symbol} intraday", markdown=md_text, facts=facts,
                      rows=[{"symbol": info.symbol, "date": d, **b} for b in bars], data_type="intraday",
                      symbol=info.symbol, symbols=[info.symbol],
                      guidance="Describe how the price moved through the session and where it closed versus VWAP.")


def compare(it: Intent) -> ToolResult:
    days = it.days or 90
    rows, facts_items, missing = [], [], []
    for s in it.symbols[:6]:
        info = sym.get_symbol(s, it.exchange)
        if not info:
            missing.append(s)
            continue
        live = md.live_quote(it.exchange, info.symbol, info.board)
        bars, _ = md.price_bars(it.exchange, info.symbol, info.board, days + 400)
        closes = [b["close"] for b in bars]
        window = [b for b in bars if b["date"] >= md.days_ago(days)]
        st = summarize_bars(window, closes) if window else {}
        fund = md.fundamentals(info.symbol) if it.exchange == "DSE" else None
        ltp = md._f(live["ltp"]) if live else None
        ycp = md._f(live["ycp"]) if live else None
        mcap = md._f(fund.get("market_cap")) if fund else None  # as the OMS Symbol Info panel
        row = {
            "symbol": info.symbol, "sector": info.sector, "ltp": ltp,
            "day_change_pct": pct_change(ltp, ycp) if ltp and ycp else None,
            "period_change_pct": st.get("change_pct"), "period_high": st.get("period_high"),
            "period_low": st.get("period_low"), "volatility_pct": st.get("annualized_volatility_pct"),
            "max_drawdown_pct": st.get("max_drawdown_pct"), "avg_daily_turnover": st.get("avg_daily_turnover"),
            "rsi14": st.get("rsi14"), "trend": st.get("trend"),
            "pe": fund.get("p_e") if fund else None, "nav": fund.get("nav") if fund else None,
            "dividend_yield": fund.get("dividend_yield") if fund else None, "market_cap": mcap,
        }
        rows.append(row)
        facts_items.append({
            "symbol": info.symbol, "sector": info.sector, "ltp": fnum(ltp), "day_change": fpct(row["day_change_pct"]),
            f"change_{days}d": fpct(row["period_change_pct"]), "annual_volatility": fpct(row["volatility_pct"]).lstrip("+"),
            "max_drawdown": fpct(row["max_drawdown_pct"]), "avg_daily_turnover": ftk(row["avg_daily_turnover"]),
            "rsi14": fnum(row["rsi14"], 1), "trend": row["trend"], "pe": fnum(row["pe"]), "nav": fnum(row["nav"]),
            "dividend_yield": fpct(row["dividend_yield"]).lstrip("+"), "market_cap": ftk(mcap)})
    if not rows:
        raise ToolError("None of the symbols could be found: " + ", ".join(missing))

    metrics = [
        ("Sector", lambda r: r["sector"] or "-"),
        ("LTP", lambda r: fnum(r["ltp"])),
        ("Today's change", lambda r: fpct(r["day_change_pct"])),
        (f"{days}-day change", lambda r: fpct(r["period_change_pct"])),
        (f"{days}-day high / low", lambda r: f"{fnum(r['period_high'])} / {fnum(r['period_low'])}"),
        ("Annualised volatility", lambda r: fpct(r["volatility_pct"]).lstrip("+")),
        ("Max drawdown", lambda r: fpct(r["max_drawdown_pct"])),
        ("Avg daily turnover", lambda r: ftk(r["avg_daily_turnover"])),
        ("RSI (14)", lambda r: fnum(r["rsi14"], 1)),
        ("Trend", lambda r: r["trend"] or "-"),
        ("P/E", lambda r: fnum(r["pe"])),
        ("NAV per share", lambda r: fnum(r["nav"])),
        ("Dividend yield", lambda r: fpct(r["dividend_yield"]).lstrip("+")),
        ("Market cap", lambda r: ftk(r["market_cap"])),
    ]
    table = md_table(["Metric"] + [r["symbol"] for r in rows],
                     [[label] + [fn(r) for r in rows] for label, fn in metrics])
    md_text = "\n".join([
        f"## Comparison — {', '.join(r['symbol'] for r in rows)} ({days} days)",
        _note(f"Not found: {', '.join(missing)}" if missing else None),
        table,
        _source("md_ltp + chart history (marketdb/chartdb), basic_info (stockdb)"),
    ])
    return ToolResult(title="Comparison", markdown=md_text, facts={"period_days": days, "stocks": facts_items},
                      rows=rows, data_type="comparison", symbol="_".join(r["symbol"] for r in rows),
                      symbols=[r["symbol"] for r in rows],
                      guidance="Compare the stocks on return, risk (volatility, drawdown), liquidity and "
                               "valuation. Do not recommend one to buy.")


# Multi-session periods
def _period_index_change(exchange: str, start: str, end: str) -> dict | None:
    name = "CASPI" if exchange == "CSE" else "DSEX"
    span = (md.bd_now().replace(tzinfo=None) - md.datetime.strptime(start, "%Y%m%d")).days + 45
    bars, _, _ = md.index_bars(exchange, name, span)
    base = next((b for b in reversed(bars) if b["date"] < start), None)
    last = next((b for b in reversed(bars) if b["date"] <= end), None)
    if not base or not last or last["date"] < start:
        return None
    return {"index": name, "base_date": base["date"], "base": base["close"], "last_date": last["date"],
            "last": last["close"], "change": last["close"] - base["close"],
            "change_pct": pct_change(last["close"], base["close"])}


def period_stats(it: Intent) -> ToolResult:
    from app.core.config import MIN_SESSION_SYMBOLS
    all_sessions = md.period_sessions(it.exchange, it.start, it.end)
    sessions = [s for s in all_sessions if (s["traded"] or 0) >= MIN_SESSION_SYMBOLS]
    thin = [s for s in all_sessions if (s["traded"] or 0) < MIN_SESSION_SYMBOLS]
    retention = md.retention_note(it.exchange, it.start)
    if not sessions:
        raise ToolError(retention or f"No full trading sessions found for {it.period_label} "
                                     f"({fdate(it.start)} to {fdate(it.end)}).")
    tv = [s["turnover"] or 0 for s in sessions]
    total_tv, avg_tv = sum(tv), sum(tv) / len(tv)
    hi = max(sessions, key=lambda s: s["turnover"] or 0)
    lo = min(sessions, key=lambda s: s["turnover"] or 0)
    total_vol = sum(s["volume"] or 0 for s in sessions)
    total_trades = sum(s["trades"] or 0 for s in sessions)
    up_days = sum(1 for s in sessions if (s["advancers"] or 0) > (s["decliners"] or 0))
    idx = _period_index_change(it.exchange, it.start, it.end)

    notes = [retention] if retention else []
    if thin:
        notes.append(f"{len(thin)} thin session(s) with fewer than {MIN_SESSION_SYMBOLS} traded symbols "
                     f"({', '.join(fdate(s['date']) for s in thin[:5])}{'…' if len(thin) > 5 else ''}) "
                     f"excluded from the averages.")
    note = " ".join(notes) or None
    summary = kv_table([
        ("Period", f"{fdate(sessions[0]['date'])} to {fdate(sessions[-1]['date'])}"),
        ("Trading sessions", fint(len(sessions))),
        (f"{idx['index']} change" if idx else "Index change",
         f"{fnum(idx['base'])} → {fnum(idx['last'])} ({fchg(idx['change'])}, {fpct(idx['change_pct'])})" if idx else "-"),
        ("Total turnover", ftk(total_tv)),
        ("Average daily turnover", ftk(avg_tv)),
        ("Highest turnover session", f"{fdate(hi['date'])}: {ftk(hi['turnover'])}"),
        ("Lowest turnover session", f"{fdate(lo['date'])}: {ftk(lo['turnover'])}"),
        ("Total volume (shares)", fint(total_vol)),
        ("Total trades", fint(total_trades)),
        ("Sessions with more advancers than decliners", f"{up_days} of {len(sessions)}"),
    ])
    shown = sessions[-15:][::-1]
    table = md_table(["Date", "Traded", "Adv", "Dec", "Turnover", "Volume", "Trades"],
                     [[fdate(s["date"]), s["traded"], s["advancers"], s["decliners"], ftk(s["turnover"]),
                       fint(s["volume"]), fint(s["trades"])] for s in shown])
    md_text = "\n".join([
        f"## {it.exchange} market activity — {it.period_label}", _note(note), summary,
        f"\n**Sessions{' (latest 15)' if len(sessions) > 15 else ''}**\n", table,
        _source(f"{md.prefix(it.exchange)}_chart_eod aggregated per session, PUBLIC board (marketdb)")])
    facts = {"period": it.period_label, "from": fdate(sessions[0]["date"]), "to": fdate(sessions[-1]["date"]),
             "sessions": len(sessions), "note": note,
             "index_change": (f"{idx['index']} {fnum(idx['base'])} to {fnum(idx['last'])} "
                              f"({fchg(idx['change'])}, {fpct(idx['change_pct'])})") if idx else None,
             "total_turnover": ftk(total_tv), "average_daily_turnover": ftk(avg_tv),
             "highest_turnover_session": f"{fdate(hi['date'])} {ftk(hi['turnover'])}",
             "lowest_turnover_session": f"{fdate(lo['date'])} {ftk(lo['turnover'])}",
             "total_volume": fint(total_vol), "total_trades": fint(total_trades),
             "sessions_with_more_advancers": f"{up_days} of {len(sessions)}"}
    return ToolResult(title="Market activity", markdown=md_text, facts=facts, rows=sessions,
                      data_type="market_period_stats",
                      guidance="Describe market activity over the period: index direction, turnover level "
                               "and the busiest/quietest sessions.")


def period_movers(it: Intent) -> ToolResult:
    kind = it.kind or "gainers"
    retention = md.retention_note(it.exchange, it.start)
    first = md.market_eod_start(it.exchange)
    if retention and first and it.end < first:
        raise ToolError(
            f"Market-wide daily data (all stocks per day) is kept for about one year, starting "
            f"{fdate(first)}, so {it.period_label} isn't available for a market-wide ranking. Full history is "
            f"available per symbol or index, e.g. \"GP 5 year performance\" or \"DSEX last 10 years\".")
    rows = md.period_movers(it.exchange, it.start, it.end, kind, it.n, it.sector, it.category)
    scope = " · ".join(x for x in [f"Sector: {it.sector}" if it.sector else "",
                                    f"Category: {it.category}" if it.category else ""] if x)
    title = f"{_MOVER_TITLES[kind]} — {it.exchange}, {it.period_label}"
    body = md_table(
        ["#", "Symbol", "Sector", "Close before", "Last close", "Change %", "Sessions", "Volume", "Turnover"],
        [[i + 1, r["symbol"], r["sector"] or "-", f"{fnum(r['base_close'])} ({fdate(r['base_date'])})",
          f"{fnum(r['last_close'])} ({fdate(r['last_date'])})", fpct(r["change_pct"]), r["sessions"],
          fint(r["volume"]), ftk(r["turnover"])] for i, r in enumerate(rows)])
    md_text = "\n".join([
        f"## {title}", f"_{scope}_" if scope else "", _note(retention),
        f"_Change = last close in the period vs the last close before {fdate(it.start)}. "
        f"Volume and turnover are summed over the period._\n",
        body, _source(f"{md.prefix(it.exchange)}_chart_eod, PUBLIC board (marketdb)")])
    facts = {"list": _MOVER_TITLES[kind], "period": it.period_label, "filter": scope or None,
             "items": [{"symbol": r["symbol"], "sector": r["sector"], "from": fnum(r["base_close"]),
                        "to": fnum(r["last_close"]), "change_pct": fpct(r["change_pct"]),
                        "turnover": ftk(r["turnover"])} for r in rows]}
    return ToolResult(title=title, markdown=md_text, facts=facts, rows=rows, data_type=f"period_{kind}",
                      narrate=bool(rows))


# Dividends (stockdb)
_DIV_KIND = {"C": "cash", "S": "stock", "B": "bonus", "R": "rights"}


def _parse_dividend(text: str | None, face: float) -> tuple[str, float | None]:
    """'5%C | 10%S' -> ('5% cash (Tk 0.50/share) + 10% stock', 0.5)."""
    if not text or text.strip() in ("-", ""):
        return "not announced", None
    parts, cash_tk = [], None
    for m in re.finditer(r"(\d+(?:\.\d+)?)\s*%\s*([A-Za-z])", text):
        pct, kind = float(m.group(1)), _DIV_KIND.get(m.group(2).upper(), m.group(2))
        if kind == "cash":
            cash_tk = pct * face / 100
            parts.append(f"{pct:g}% cash (Tk {cash_tk:,.2f}/share)")
        else:
            parts.append(f"{pct:g}% {kind}")
    return (" + ".join(parts) if parts else text.strip()), cash_tk


def _dividend_summary(last, latest_txt, pending, hist, face) -> list[str]:
    """Deterministic wording: the LLM misread declaration vs record dates and year-on-year direction."""
    out = []
    if last:
        out.append(f"Latest dividend: **{latest_txt}**, declared {fdate(last['declared'])}, "
                   f"record date {fdate(last['record_date'])}.")
    if pending:
        out.append(f"A newer declaration of {_parse_dividend(pending[0]['dividend'], face)[0]} "
                   f"({fdate(pending[0]['declared'])}) has no record date yet.")
    yrs = [h for h in hist if h.get("cash") is not None]
    if len(yrs) >= 2:
        a, b = float(yrs[0]["cash"]), float(yrs[1]["cash"])
        word = "higher than" if a > b else "lower than" if a < b else "the same as"
        out.append(f"Total cash dividend for {yrs[0]['year']} was {a:g}% (Tk {a * face / 100:,.2f}/share), "
                   f"{word} {b:g}% for {yrs[1]['year']} (Tk {b * face / 100:,.2f}/share).")
    if len(yrs) >= 3:
        top = max(yrs[:10], key=lambda h: float(h["cash"]))
        out.append(f"Highest cash dividend in the last {min(len(yrs), 10)} years: "
                   f"{float(top['cash']):g}% for {top['year']}.")
    stock_years = [str(h["year"]) for h in hist[:10] if h.get("stock")]
    if stock_years:
        out.append("Stock (bonus) dividend paid for: " + ", ".join(stock_years) + ".")
    if len(yrs) >= 2:
        out.append("Yearly totals include interim dividends, so a year's total can differ from its final declaration.")
    return out or ["No dividend paid in the recorded history."]


def dividend(it: Intent) -> ToolResult:
    info = _require_symbol(it.symbols[0], it.exchange)
    s = info.symbol
    hist = md.dividend_history(s)
    decl = md.dividend_declarations(s, 10)
    fund = md.fundamentals(s)
    face, derived = md.face_value(s)
    if not hist and not decl:
        raise ToolError(f"No dividend records found for **{s}**.")

    last = md.last_dividend(s)  # same rule as the OMS Symbol Info "LAST.DIV"
    latest_txt = _parse_dividend(last["dividend"], face)[0] if last else "-"
    pending = [d for d in decl if d["declared"] and not d["record_date"]
               and (not last or d["declared"] > last["declared"])]
    parts = [f"## {s} — dividends", f"_{info.company_name} · {info.sector}_", ""]
    summary = [
        ("Last dividend", f"{latest_txt} ({last['dividend']})" if last else "-"),
        ("Record date", fdate(last["record_date"]) if last else "-"),
        ("Declared on", fdate(last["declared"]) if last else "-"),
    ]
    if pending:
        p0 = pending[0]
        summary.append(("New declaration (record date not set yet)",
                        f"{_parse_dividend(p0['dividend'], face)[0]}, declared {fdate(p0['declared'])}"))
    summary += [
        ("Current dividend yield", fpct(fund.get("dividend_yield")).lstrip("+")
         if fund and fund.get("dividend_yield") is not None else "-"),
        ("Face value per share", f"Tk {face:g}" + ("" if derived else " (assumed)")),
    ]
    parts.append(kv_table(summary))
    if hist:
        parts.append("\n**Dividend history by year**\n\n" + md_table(
            ["Year", "Cash dividend", "Cash per share", "Stock dividend", "Yield"],
            [[h["year"], f"{fnum(h['cash'], 0)}%" if h["cash"] is not None else "-",
              f"Tk {float(h['cash']) * face / 100:,.2f}" if h["cash"] is not None else "-",
              f"{fnum(h['stock'], 0)}%" if h["stock"] else "-",
              f"{fnum(h['yield_pct'])}%" if h["yield_pct"] is not None else "-"] for h in hist[:10]]))
    if decl:
        parts.append("\n**Declarations**\n\n" + md_table(
            ["Declared", "Dividend", "Record date", "AGM date"],
            [[fdate(d["declared"]) if d["declared"] else "-", _parse_dividend(d["dividend"], face)[0],
              fdate(d["record_date"]) if d["record_date"] else "not set",
              fdate(d["agm_date"]) if d["agm_date"] else "not set"] for d in decl]))
    parts.append(f"\n_Cash dividend % is of the Tk {face:g} face value: cash per share = % × {face:g} / 100._")
    parts.append(_source("dividend_history, dividend_corp_action, basic_info (stockdb)"))
    parts.append("\n**Summary**\n\n" + "\n".join(
        f"- {line}" for line in _dividend_summary(last, latest_txt, pending, hist, face)))

    facts = {
        "symbol": s, "company": info.company_name, "face_value": f"Tk {face:g}",
        "last_dividend": latest_txt,
        "last_dividend_record_date": fdate(last["record_date"]) if last else None,
        "new_declaration_without_record_date": (
            f"{_parse_dividend(pending[0]['dividend'], face)[0]}, declared {fdate(pending[0]['declared'])}"
            if pending else None),
        "current_dividend_yield": fpct(fund.get("dividend_yield")).lstrip("+") if fund and fund.get("dividend_yield") is not None else None,
        "history": [f"{h['year']}: cash {fnum(h['cash'], 0)}% (Tk {float(h['cash'] or 0) * face / 100:,.2f}/share)"
                    + (f", stock {fnum(h['stock'], 0)}%" if h["stock"] else "")
                    + (f", yield {fnum(h['yield_pct'])}%" if h["yield_pct"] is not None else "") for h in hist[:6]],
    }
    rows = ([{"section": "history", "symbol": s, **h, "cash_per_share": float(h["cash"] or 0) * face / 100} for h in hist]
            + [{"section": "declaration", "symbol": s, **d} for d in decl])
    return ToolResult(title=f"{s} dividends", markdown="\n".join(parts), facts=facts, rows=rows,
                      data_type="dividend_history", symbol=s, symbols=[s], narrate=False,
                      guidance="Summarise the latest declaration and the dividend trend over the years. "
                               "No investment advice.")


def _split_dividend(text: str | None) -> tuple[float, float]:
    """'5%C | 10%S' -> (cash 5.0, stock 10.0) as % of face value."""
    cash = stock = 0.0
    for m in re.finditer(r"(\d+(?:\.\d+)?)\s*%\s*([A-Za-z])", text or ""):
        if m.group(2).upper() == "C":
            cash += float(m.group(1))
        elif m.group(2).upper() in ("S", "B"):
            stock += float(m.group(1))
    return cash, stock


def dividend_rank(it: Intent) -> ToolResult:
    """
    Rank stocks by their latest dividend (OMS LAST.DIV rule: latest declaration with a record date).
    Percentages are parsed to numbers; text such as '980%C' vs '9%C' is never compared as text.
    """
    kind = it.kind or "cash"           # cash | yield | stock
    months = 18
    cutoff = md.datetime.strptime(md.days_ago(months * 30), "%Y%m%d").date()
    reg = sym.registry("DSE")
    prices = md.live_prices("DSE")
    include_funds = it.sector == "MutFund"

    items, stale = [], 0
    for r in md.latest_dividends_all():
        info = reg.symbols.get(r["symbol"])
        if not info or info.board != "PUBLIC":
            continue
        if info.instrument == "MF" and not include_funds:
            continue
        if it.sector and info.sector != it.sector:
            continue
        declared = md.datetime.strptime(str(r["declared"]), "%Y-%m-%d").date()
        if declared < cutoff:
            stale += 1
            continue
        cash, stock = _split_dividend(r["dividend"])
        if cash == 0 and stock == 0:
            continue
        face = 10.0
        if r["paid_up_capital"] and r["total_share"]:
            fv = float(r["paid_up_capital"]) * 1_000_000 / float(r["total_share"])
            face = next((float(x) for x in (1, 2, 5, 10, 20, 25, 50, 100, 1000) if abs(fv - x) / x < 0.02), 10.0)
        cash_tk = cash * face / 100
        price = prices.get(r["symbol"])
        items.append({
            "symbol": r["symbol"], "company": info.company_name, "sector": info.sector,
            "dividend": r["dividend"].strip(), "cash_pct": cash, "stock_pct": stock, "face_value": face,
            "cash_per_share": cash_tk, "price": price,
            "cash_yield_pct": cash_tk / price * 100 if price else None,
            "declared": str(r["declared"]), "record_date": str(r["record_date"]),
            "market_cap": r["market_cap"],
        })

    key = {"cash": lambda x: (x["cash_pct"], x["cash_per_share"]),
           "yield": lambda x: x["cash_yield_pct"] or -1,
           "stock": lambda x: (x["stock_pct"], x["cash_pct"])}[kind]
    if kind == "stock":
        items = [x for x in items if x["stock_pct"] > 0]
    if kind == "yield":
        items = [x for x in items if x["cash_yield_pct"] is not None]
    ranked = sorted(items, key=key, reverse=True)[:it.n]

    label = {"cash": "highest cash dividend", "yield": "highest dividend yield",
             "stock": "highest stock (bonus) dividend"}[kind]
    title = f"Top {len(ranked)} stocks by {label}"
    body = md_table(
        ["#", "Symbol", "Sector", "Last dividend", "Cash per share", "Price", "Cash yield", "Record date"],
        [[i + 1, x["symbol"], x["sector"] or "-", _parse_dividend(x["dividend"], x["face_value"])[0].split(" (")[0]
          + (f" + {x['stock_pct']:g}% stock" if x["stock_pct"] and x["cash_pct"] else ""),
          f"Tk {x['cash_per_share']:,.2f}", fnum(x["price"]),
          f"{x['cash_yield_pct']:.2f}%" if x["cash_yield_pct"] is not None else "-",
          fdate(x["record_date"])] for i, x in enumerate(ranked)])
    md_text = "\n".join([
        f"## {title}",
        f"_DSE equities{'' if not include_funds else ' and mutual funds'}, latest dividend with a record date, "
        f"declared in the last {months} months ({stale} older declarations not counted)._\n",
        body,
        "\n_Cash dividend % is of face value; cash per share = % × face value / 100. "
        "Cash yield = cash per share ÷ current price (LTP, or previous close if not traded today)._",
        _source("dividend_corp_action + basic_info (stockdb), dse_md_ltp (price)"),
    ])
    facts = {"ranking": label, "window": f"declared in the last {months} months",
             "items": [{"rank": i + 1, "symbol": x["symbol"], "dividend": x["dividend"],
                        "cash_per_share": f"Tk {x['cash_per_share']:,.2f}",
                        "cash_yield": f"{x['cash_yield_pct']:.2f}%" if x["cash_yield_pct"] is not None else None,
                        "record_date": fdate(x["record_date"])} for i, x in enumerate(ranked)]}
    return ToolResult(title=title, markdown=md_text, facts=facts, rows=ranked,
                      data_type=f"dividend_rank_{kind}", narrate=bool(ranked),
                      guidance="Name the leaders and note the difference between dividend % and yield. "
                               "No investment advice.")


# Best bid / offer and arbitrage — <x>_md_bbo (fast: one row per symbol, no depth decoding)
def _spread(q: dict) -> tuple[float | None, float | None]:
    if q.get("bid") and q.get("ask"):
        s = q["ask"] - q["bid"]
        return s, s / q["ask"] * 100
    return None, None


def bbo_quote(it: Intent) -> ToolResult:
    """Best bid/ask and spread for named symbols on both exchanges, or a spread ranking."""
    if not it.symbols:
        return _spread_rank(it)
    syms = [s for s in it.symbols[:10] if sym.get_symbol(s, "DSE") or sym.get_symbol(s, "CSE")]
    if not syms:
        raise ToolError("I couldn't find those symbols.")
    dse, cse = md.bbo("DSE", syms), md.bbo("CSE", syms)
    rows_md, rows = [], []
    for s in syms:
        for ex, book in (("DSE", dse), ("CSE", cse)):
            q = book.get(s)
            if not q:
                continue
            sp, sp_pct = _spread(q)
            rows_md.append([s, ex,
                            color(fnum(q["bid"]), _BID_GREEN) + f" × {fint(q['bid_qty'])}" if q["bid"] else "-",
                            color(fnum(q["ask"]), _ASK_RED) + f" × {fint(q['ask_qty'])}" if q["ask"] else "-",
                            f"{fnum(sp)} ({sp_pct:.2f}%)" if sp is not None else
                            ("no sellers" if q["bid"] else "no buyers" if q["ask"] else "no quotes")])
            rows.append({"symbol": s, "exchange": ex, **q, "spread": sp, "spread_pct": sp_pct})
    md_text = "\n".join([
        "## Best bid / ask",
        md_table(["Symbol", "Exchange", "Best bid × qty", "Best ask × qty", "Spread"], rows_md, html_cols=(2, 3)),
        "\n_Spread = best ask − best bid (% of the ask). Ask for \"market depth of X\" to see all price levels._",
    ])
    return ToolResult(title="Best bid / ask", markdown=md_text, rows=rows, data_type="bbo",
                      symbol="_".join(syms), symbols=syms, narrate=False)


def _spread_rank(it: Intent) -> ToolResult:
    tight = it.kind == "tight"
    book = md.bbo(it.exchange)
    items = []
    for s, q in book.items():
        sp, sp_pct = _spread(q)
        info = sym.get_symbol(s, it.exchange)
        if sp is None or sp < 0 or not info or info.board != "PUBLIC":
            continue
        if it.sector and info.sector != it.sector:
            continue
        items.append({"symbol": s, "sector": info.sector, **q, "spread": sp, "spread_pct": sp_pct})
    items.sort(key=lambda x: x["spread_pct"], reverse=not tight)
    items = items[:it.n]
    label = "Tightest" if tight else "Widest"
    if not items:
        raise ToolError(f"No {it.exchange} stock has both a bid and an ask right now, so no spreads can be measured.")
    md_text = "\n".join([
        f"## {label} bid-ask spreads — {it.exchange}",
        md_table(["#", "Symbol", "Sector", "Best bid × qty", "Best ask × qty", "Spread", "Spread %"],
                 [[i + 1, x["symbol"], x["sector"] or "-",
                   color(fnum(x["bid"]), _BID_GREEN) + f" × {fint(x['bid_qty'])}",
                   color(fnum(x["ask"]), _ASK_RED) + f" × {fint(x['ask_qty'])}",
                   fnum(x["spread"]), f"{x['spread_pct']:.2f}%"] for i, x in enumerate(items)], html_cols=(3, 4)),
        "\n_Only stocks with both a bid and an ask right now._",
    ])
    return ToolResult(title=f"{label} spreads", markdown=md_text, rows=items, data_type="bbo_spreads", narrate=False)


_MAX_ARB_PCT = 20.0  # DSE/CSE circuit limits make larger cross-exchange gaps implausible -> treat as bad quotes


def arbitrage(it: Intent) -> ToolResult:
    """
    DSE vs CSE arbitrage exactly as the OMS arbitrage monitor (dseitch/modules/arbitrage_sync.py):
      buy DSE / sell CSE when CSE bid > DSE ask; buy CSE / sell DSE when DSE bid > CSE ask;
      profit = sell bid - buy ask; % of buy price; tradable qty = min(ask qty, bid qty). PUBLIC board.
    """
    dse, cse = md.bbo("DSE", it.symbols or None), md.bbo("CSE", it.symbols or None)
    reg = sym.registry("DSE")
    found, unusual = [], []
    for s in set(dse) & set(cse):
        d, c = dse[s], cse[s]
        for buy_ex, buy, sell_ex, sell in (("DSE", d, "CSE", c), ("CSE", c, "DSE", d)):
            if buy["ask"] and sell["bid"] and sell["bid"] > buy["ask"]:
                profit = sell["bid"] - buy["ask"]
                pct = profit / buy["ask"] * 100
                qty = min(buy["ask_qty"], sell["bid_qty"])
                info = reg.symbols.get(s)
                row = {"symbol": s, "category": info.category if info else "", "buy_on": buy_ex,
                       "buy_price": buy["ask"], "sell_on": sell_ex, "sell_price": sell["bid"],
                       "profit_per_share": profit, "profit_pct": pct, "qty": qty, "total_profit": profit * qty}
                (unusual if pct > _MAX_ARB_PCT else found).append(row)
    found.sort(key=lambda r: r["profit_pct"], reverse=True)
    unusual.sort(key=lambda r: r["profit_pct"], reverse=True)

    def table(rows):
        return md_table(
            ["#", "Symbol", "Cat", "Buy at (ask)", "Sell at (bid)", "Gap / share", "Gap %", "Max qty", "Gross gap"],
            [[i + 1, r["symbol"], r["category"] or "-",
              color(f"{fnum(r['buy_price'])} {r['buy_on']}", _ASK_RED),
              color(f"{fnum(r['sell_price'])} {r['sell_on']}", _BID_GREEN),
              fnum(r["profit_per_share"]), f"{r['profit_pct']:.2f}%", fint(r["qty"]), ftk(r["total_profit"])]
             for i, r in enumerate(rows[:it.n])], html_cols=(3, 4))

    scope = ", ".join(it.symbols) if it.symbols else "all stocks on the PUBLIC board"
    parts = [f"## DSE ↔ CSE arbitrage — {scope}"]
    if found:
        parts += [f"{len(found)} price gap(s) right now where the best bid on one exchange is above the best ask "
                  f"on the other.", "", table(found)]
    else:
        parts.append("**No arbitrage opportunity right now**: no stock has a best bid on one exchange above the "
                     "best ask on the other.")
    if unusual:
        parts += [f"\n**Unusual quotes** (gap above {_MAX_ARB_PCT:.0f}%, likely a stale or erroneous quote; "
                  "verify before acting):", "", table(unusual)]
    parts.append("\n_Gross gap before brokerage commission, fees and settlement differences; quotes change "
                 "quickly. Max qty = the smaller of the ask and bid quantities._")
    return ToolResult(title="Arbitrage", markdown="\n".join(parts), rows=found + unusual,
                      data_type="arbitrage", symbols=list(it.symbols or []), narrate=False)


# Market depth (order book) — layout follows the OMS Market Depth widget (market_depth.js)
_BID_GREEN, _ASK_RED = "#22c55e", "#ef4444"


def market_depth(it: Intent) -> ToolResult:
    """One depth block per requested symbol (up to 5), e.g. "market depth of GP and ABBANK"."""
    if not it.symbols:
        raise ToolError("Which stock's market depth would you like? For example: \"market depth of IPDC\".")
    blocks, rows, found, missing = [], [], [], []
    for symbol in it.symbols[:5]:
        try:
            res = _depth_one(it, symbol)
        except ToolError:
            missing.append(symbol)
            continue
        blocks.append(res.markdown)
        rows += [{"symbol": res.symbol, **r} for r in res.rows]
        found.append(res.symbol)
    if not blocks:
        raise ToolError("I couldn't find " + ", ".join(f"**{m}**" for m in missing) + " on " + it.exchange + ".")
    if missing:
        blocks.append("_Not found: " + ", ".join(missing) + "._")
    divider = '\n\n<hr style="border:0;border-top:1px solid rgba(255,255,255,0.15);margin:18px 0">\n\n'
    return ToolResult(title="Market depth", markdown=divider.join(blocks), rows=rows,
                      data_type="market_depth", symbol="_".join(found), symbols=found, narrate=False)


def _depth_one(it: Intent, symbol: str) -> ToolResult:
    info = _require_symbol(symbol, it.exchange)
    s = info.symbol
    depth = md.market_depth(it.exchange, s, info.board)
    live = md.live_quote(it.exchange, s, info.board) or {}
    st = md.statistics(it.exchange, s, info.board) or {}

    ltp, ycp = md._f(live.get("ltp")), md._f(live.get("ycp"))
    change = ltp - ycp if ltp and ycp else None
    change_pct = pct_change(ltp, ycp) if ltp and ycp else None
    vol, value = md._f(live.get("volume")), md._f(live.get("turnover"))
    vwap = value / vol if vol and value else None

    # Two short rows instead of one 10-column row, so values do not wrap in the chat bubble
    header = md_table(
        ["Last", "Change", "Open", "High", "Low"],
        [[fnum(ltp), f"{fchg(change)} ({fpct(change_pct)})" if change is not None else "-",
          fnum(live.get("open")), fnum(live.get("high")), fnum(live.get("low"))]]) + "\n\n" + md_table(
        ["YCP", "Volume", "Value", "Trades", "VWAP"],
        [[fnum(ycp), fint(vol), ftk(value), fint(live.get("trades")), fnum(vwap)]])
    limits = kv_table([
        ("Circuit limits (low – high)",
         f"{fnum(live.get('circuit_down'))} – {fnum(live.get('circuit_up'))}" if live.get("circuit_up") else "-"),
        ("Last traded quantity", fint(live.get("last_qty"))),
        ("52-week high / low", f"{fnum(st.get('h_52w'))} / {fnum(st.get('l_52w'))}" if st else "-"),
        ("Category", info.category or "-"),
    ])

    bids, asks = depth["bids"], depth["asks"]
    parts = [f"## {s} — market depth ({it.exchange})", f"_{info.company_name} · {info.sector}_", "", header, "", limits]
    if not bids and not asks:
        parts.append("\n_No orders in the book right now (the market may not be open, or there are no "
                     "pending orders for this stock)._")
        return ToolResult(title=f"{s} market depth", markdown="\n".join(parts), narrate=False,
                          data_type="market_depth", symbol=s, symbols=[s])

    best_bid = bids[0]["price"] if bids else None
    best_ask = asks[0]["price"] if asks else None
    spread = best_ask - best_bid if best_bid and best_ask else None
    buy_txt = "Buy {:.2f}%".format(depth["buy_pct"])
    sell_txt = "Sell {:.2f}%".format(depth["sell_pct"])
    pressure = color(buy_txt, _BID_GREEN) + " &nbsp;·&nbsp; " + color(sell_txt, _ASK_RED)
    parts.append("\n**Order pressure:** " + pressure +
                 f" &nbsp;(total bid qty {fint(depth['total_bid'])} vs ask qty {fint(depth['total_ask'])})")
    if spread is not None:
        parts.append(f"\n**Best bid / ask:** {color(fnum(best_bid), _BID_GREEN)} / {color(fnum(best_ask), _ASK_RED)}"
                     f" &nbsp;(spread {fnum(spread)}, {spread / best_ask * 100:.2f}%)")

    rows_md, cum_b, cum_a = [], 0, 0
    for i in range(max(len(bids), len(asks))):
        b = bids[i] if i < len(bids) else None
        a = asks[i] if i < len(asks) else None
        cum_b += b["qty"] if b else 0
        cum_a += a["qty"] if a else 0
        rows_md.append([
            fint(b["orders"]) if b and b["orders"] is not None else " ",
            fint(cum_b) if b else " ", fint(b["qty"]) if b else " ",
            color(fnum(b["price"]), _BID_GREEN) if b else " ",
            color(fnum(a["price"]), _ASK_RED) if a else " ",
            fint(a["qty"]) if a else " ", fint(cum_a) if a else " ",
            fint(a["orders"]) if a and a["orders"] is not None else " ",
        ])
    parts.append("\n" + md_table(["Orders", "Cum qty", "Bid qty", "Bid", "Ask", "Ask qty", "Cum qty", "Orders"],
                                 rows_md, html_cols=(3, 4)))
    if depth["last_update"]:
        parts.append(f"\n_Order book updated {depth['last_update']}._")

    # Summary written from the numbers (the depth view needs no model interpretation)
    summary = []
    if depth["buy_pct"] > 60:
        summary.append(f"Buyers dominate the book: {depth['buy_pct']:.2f}% of pending quantity is on the bid side.")
    elif depth["sell_pct"] > 60:
        summary.append(f"Sellers dominate the book: {depth['sell_pct']:.2f}% of pending quantity is on the ask side.")
    else:
        summary.append(f"The book is fairly balanced: {depth['buy_pct']:.2f}% bid vs {depth['sell_pct']:.2f}% ask quantity.")
    if bids and asks:
        summary.append(f"Best bid {fnum(best_bid)}, best ask {fnum(best_ask)}; spread {fnum(spread)} "
                       f"({spread / best_ask * 100:.2f}% of the ask).")
    elif bids:
        summary.append(f"Only buy orders are pending (best bid {fnum(best_bid)}); there are no sell orders, so no spread.")
    else:
        summary.append(f"Only sell orders are pending (best ask {fnum(best_ask)}); there are no buy orders, so no spread.")
    summary.append(f"{len(bids)} bid level(s) totalling {fint(depth['total_bid'])} shares; "
                   f"{len(asks)} ask level(s) totalling {fint(depth['total_ask'])} shares.")
    parts.append("\n**Summary**\n\n" + "\n".join(f"- {x}" for x in summary))

    facts = {"symbol": s, "ltp": fnum(ltp), "change_pct": fpct(change_pct),
             "best_bid": fnum(best_bid), "best_ask": fnum(best_ask),
             "spread": fnum(spread) if spread is not None else None,
             "buy_pressure_pct": f"{depth['buy_pct']:.2f}%", "sell_pressure_pct": f"{depth['sell_pct']:.2f}%",
             "total_bid_qty": fint(depth["total_bid"]), "total_ask_qty": fint(depth["total_ask"]),
             "bid_levels": len(bids), "ask_levels": len(asks),
             "pressure_label": ("buyers dominate the book" if depth["buy_pct"] > 60 else
                                "sellers dominate the book" if depth["sell_pct"] > 60 else "book is fairly balanced"),
             "book_note": ("only buy orders are pending; there are no sell orders (asks) in the book, so no spread"
                           if bids and not asks else
                           "only sell orders are pending; there are no buy orders (bids) in the book, so no spread"
                           if asks and not bids else None)}
    rows = ([{"side": "bid", "level": i + 1, **b} for i, b in enumerate(bids)] +
            [{"side": "ask", "level": i + 1, **a} for i, a in enumerate(asks)])
    return ToolResult(title=f"{s} market depth", markdown="\n".join(parts), facts=facts, rows=rows,
                      data_type="market_depth", symbol=s, symbols=[s], narrate=False,
                      guidance="In 2-3 bullets: use pressure_label for who dominates and book_note if present, "
                               "state best bid/ask and the spread if there is one. Do not add other interpretation. "
                               "No trading advice.")


# News & status
def news(it: Intent) -> ToolResult:
    symbol = None
    if it.symbols:
        symbol = _require_symbol(it.symbols[0], it.exchange).symbol
    n = it.n if it.n != 10 else (5 if symbol else 10)
    items = md.news(it.exchange, symbol, n)
    title = f"Latest news — {symbol}" if symbol else f"Latest {it.exchange} news"
    if not items:
        return ToolResult(title=title, markdown=f"## {title}\n\nNo news found.", narrate=False,
                          data_type="news", symbol=symbol or "ALL")
    lines = [f"## {title}"]
    for x in items:
        text = (x["news_text"] or "").strip()
        if len(text) > 400:
            text = text[:400].rsplit(" ", 1)[0] + "…"
        lines.append(f"\n**{x['news_date']} · {x['news_ref']} · {x['news_type']}**  \n{x['news_title']}  \n{text}")
    lines.append(_source("dse_md_news (marketdb)"))
    facts = {"items": [{"date": x["news_date"], "ref": x["news_ref"], "type": x["news_type"],
                        "title": x["news_title"], "text": (x["news_text"] or "")[:300]} for x in items]}
    return ToolResult(title=title, markdown="\n".join(lines), facts=facts, rows=items, data_type="news",
                      symbol=symbol or "ALL", symbols=[symbol] if symbol else [],
                      guidance="Summarise the key points of these announcements in 2-4 bullets.")


def _exchange_open(exchange: str) -> dict:
    """
    The market is open when the PUBLIC board status is CONTINUOUS and that status was set today.
    (A CONTINUOUS status left over from a previous day means there is no session today.)
    """
    rows = md.market_status(exchange)
    pub = next((r for r in rows if r["board"] == "PUBLIC"), None)
    if not pub:
        return {"exchange": exchange, "open": False, "phase": None, "since": None, "stale": False}
    lu = str(pub["last_update"] or "")
    m = re.match(r"(\d{2})/(\d{2})/(\d{4})-(\d{1,2}:\d{2})(?::\d{2})?\s*([AP]M)?", lu)
    status_date = f"{m.group(3)}{m.group(2)}{m.group(1)}" if m else None
    since = f"{m.group(4)} {m.group(5) or ''}".strip() if m else None
    phase = (pub["event_msg"] or "").strip()
    stale = status_date is not None and status_date != md.bd_today()
    return {"exchange": exchange, "open": phase.upper() == "CONTINUOUS" and not stale,
            "phase": phase, "since": since, "status_date": status_date, "stale": stale}


def _status_sentence(s: dict) -> str:
    ex = s["exchange"]
    if s["open"]:
        return f"**{ex} is open.** Continuous trading on the main (PUBLIC) board since {s['since']} today."
    if not s["phase"]:
        return f"**{ex} is not open.** No trading status is available right now."
    if s["stale"]:
        return (f"**{ex} is not open.** There is no trading session today "
                f"(last status: {s['phase'].lower()} on {fdate(s['status_date'])}).")
    phase = s["phase"].lower()
    if "pre" in phase:
        return f"**{ex} is not open yet.** The market is in pre-trading (since {s['since']}); continuous trading has not started."
    if "closed" in phase:
        return f"**{ex} is closed.** Trading on the main (PUBLIC) board closed at {s['since']} today."
    return f"**{ex} is not open.** Current status: {s['phase']} (since {s['since']})."


def status(it: Intent) -> ToolResult:
    primary = _exchange_open(it.exchange)
    other = _exchange_open("CSE" if it.exchange == "DSE" else "DSE")
    answer = "Yes" if primary["open"] else "No"
    md_text = "\n\n".join([
        f"## {answer} — the {it.exchange} market is {'open' if primary['open'] else 'not open'}",
        _status_sentence(primary),
        _status_sentence(other),
    ])
    facts = {"dse_open": primary["open"] if it.exchange == "DSE" else other["open"],
             "cse_open": primary["open"] if it.exchange == "CSE" else other["open"]}
    return ToolResult(title="Market status", markdown=md_text, facts=facts,
                      rows=[primary, other], data_type="market_status", narrate=False)


# Shareholding
_HOLDERS = (("sponsor_director", "Sponsor / Director"), ("govt_share", "Government"),
            ("institute_share", "Institute"), ("foreign_share", "Foreign"), ("public_share", "Public"))


def _hold_date(ddmmyyyy: str) -> md.datetime:
    return md.datetime.strptime(ddmmyyyy, "%d%m%Y")


def _pp(v) -> str:
    """Change in percentage points, signed (coloured by the server)."""
    return "-" if v is None else f"{fchg(round(v, 2))} pp"


def shareholding(it: Intent) -> ToolResult:
    info = _require_symbol(it.symbols[0], it.exchange)
    s = info.symbol
    rows = md.shareholding(s, 13)
    if not rows:
        raise ToolError(f"No shareholding disclosure found for **{s}**.")
    latest, prev = rows[0], (rows[1] if len(rows) > 1 else None)
    d0 = _hold_date(latest["holding_date"])
    # Reference about 6 months back: the newest disclosure at least 170 days older than the latest.
    six = next((r for r in rows if (d0 - _hold_date(r["holding_date"])).days >= 170), None)
    fund = md.fundamentals(s) or {}
    total = md._f(fund.get("total_share"))

    def val(r, k):
        return md._f(r.get(k)) if r else None

    table = []
    for k, label in _HOLDERS:
        v = val(latest, k)
        shares = f"{int(round(v / 100 * total)):,}" if v is not None and total else "-"
        table.append([label, f"{fnum(v)}%", shares,
                      _pp(v - val(prev, k)) if prev and val(prev, k) is not None and v is not None else "-",
                      _pp(v - val(six, k)) if six and val(six, k) is not None and v is not None else "-"])
    prev_lbl = _hold_date(prev["holding_date"]).strftime("%b %Y") if prev else "previous"
    six_lbl = _hold_date(six["holding_date"]).strftime("%b %Y") if six else "6 months ago"

    parts = [f"## {s} — shareholding",
             f"_{info.company_name} · {info.sector} · as of {d0.strftime('%d %b %Y')} (latest monthly disclosure)_",
             "",
             md_table(["Holder", "% of shares", "Shares (approx.)", f"Change vs {prev_lbl}", f"Change vs {six_lbl}"],
                      table)]
    hist = rows[:12]
    if len(hist) > 1:
        parts.append("\n**Monthly history**\n\n" + md_table(
            ["Month"] + [label for _, label in _HOLDERS],
            [[_hold_date(r["holding_date"]).strftime("%b %Y")] + [f"{fnum(val(r, k))}%" for k, _ in _HOLDERS]
             for r in hist]))

    # Deterministic summary
    summary = []
    big_k, big_label = max(_HOLDERS, key=lambda h: val(latest, h[0]) or 0)
    summary.append(f"Largest holder group: **{big_label}** with {fnum(val(latest, big_k))}% of shares.")
    for ref, lbl in ((prev, prev_lbl), (six, six_lbl)):
        if not ref:
            continue
        moves = [(label, val(latest, k) - val(ref, k)) for k, label in _HOLDERS
                 if val(latest, k) is not None and val(ref, k) is not None and abs(val(latest, k) - val(ref, k)) >= 0.01]
        if moves:
            moves.sort(key=lambda m: -abs(m[1]))
            summary.append(f"Since {lbl}: " + ", ".join(f"{label} {_pp(d)}" for label, d in moves) + ".")
        else:
            summary.append(f"No change in holding composition since {lbl}.")
    if total:
        summary.append(f"Total shares: {int(total):,}. Share counts are % × total shares, rounded.")
    parts.append("\n**Summary**\n\n" + "\n".join(f"- {x}" for x in summary))

    out_rows = [{"symbol": s, "holding_date": fdate(_hold_date(r["holding_date"]).strftime("%Y%m%d")),
                 **{k: val(r, k) for k, _ in _HOLDERS}} for r in rows]
    return ToolResult(title=f"{s} shareholding", markdown="\n".join(parts), facts={}, rows=out_rows,
                      data_type="shareholding", symbol=s, symbols=[s], narrate=False)


_HOLD_KIND_COL = {"foreign": "foreign_share", "institute": "institute_share", "sponsor": "sponsor_director",
                  "govt": "govt_share", "public": "public_share"}


def shareholding_rank(it: Intent) -> ToolResult:
    kind = (it.kind or "foreign").replace("_low", "")
    lowest = (it.kind or "").endswith("_low")
    col = _HOLD_KIND_COL[kind]
    label = dict(_HOLDERS)[col]
    reg = sym.registry("DSE")
    cutoff = md.datetime.strptime(md.days_ago(120), "%Y%m%d")
    items = []
    for r in md.shareholding_latest_all():
        info = reg.symbols.get(r["symbol"])
        if not info or info.board != "PUBLIC" or info.instrument == "MF":
            continue
        if it.sector and info.sector != it.sector:
            continue
        if _hold_date(r["holding_date"]) < cutoff or md._f(r.get(col)) is None:
            continue
        items.append((info, r))
    if not items:
        raise ToolError("No recent shareholding disclosures found.")
    items.sort(key=lambda x: md._f(x[1][col]), reverse=not lowest)
    top = items[:it.n]
    title = f"{'Lowest' if lowest else 'Highest'} {label.lower()} holding" + (f" — {it.sector}" if it.sector else "")
    md_text = "\n".join([
        f"## {title}",
        f"_Latest monthly disclosure per company (last 4 months); mutual funds excluded. {len(items)} companies compared._",
        "",
        md_table(["#", "Symbol", "Sector"] + [lbl for _, lbl in _HOLDERS] + ["As of"],
                 [[str(i), info.symbol, info.sector]
                  + [f"{fnum(md._f(r[k]))}%" for k, _ in _HOLDERS]
                  + [_hold_date(r["holding_date"]).strftime("%b %Y")]
                  for i, (info, r) in enumerate(top, 1)]),
    ])
    rows = [{"symbol": info.symbol, "sector": info.sector, "holding_date": r["holding_date"],
             **{k: md._f(r[k]) for k, _ in _HOLDERS}} for info, r in top]
    return ToolResult(title=title, markdown=md_text, facts={}, rows=rows, data_type="shareholding_rank",
                      symbols=[info.symbol for info, _ in top[:5]], narrate=False)


TOOLS = {
    "overview": market_overview,
    "movers": movers,
    "near_52w": near_52w,
    "sector": sectors,
    "index": index_view,
    "index_live": index_live,
    "quote": quote,
    "history": history,
    "intraday": intraday,
    "compare": compare,
    "news": news,
    "status": status,
    "period_stats": period_stats,
    "period_movers": period_movers,
    "dividend": dividend,
    "dividend_rank": dividend_rank,
    "depth": market_depth,
    "bbo": bbo_quote,
    "arbitrage": arbitrage,
    "shareholding": shareholding,
    "shareholding_rank": shareholding_rank,
}


_PER_SYMBOL = {"dividend", "news", "intraday", "shareholding"}  # tools that describe one stock: repeat per symbol
_DIVIDER = '\n\n<hr style="border:0;border-top:1px solid rgba(255,255,255,0.15);margin:18px 0">\n\n'


def _run_per_symbol(intent: Intent) -> ToolResult:
    from dataclasses import replace
    results, missing = [], []
    for s in intent.symbols[:5]:
        try:
            results.append(TOOLS[intent.name](replace(intent, symbols=[s])))
        except ToolError:
            missing.append(s)
    if not results:
        raise ToolError("No data found for " + ", ".join(f"**{m}**" for m in missing) + ".")
    md_text = _DIVIDER.join(r.markdown for r in results)
    if missing:
        md_text += "\n\n_Not found: " + ", ".join(missing) + "._"
    first = results[0]
    return ToolResult(
        title=" / ".join(r.title for r in results), markdown=md_text,
        facts={"per_symbol": [r.facts for r in results]},
        rows=[{"symbol": r.symbol, **row} for r in results for row in r.rows],
        data_type=first.data_type, symbol="_".join(r.symbol for r in results),
        symbols=[r.symbol for r in results], narrate=first.narrate and len(results) <= 2,
        guidance=first.guidance)


def run_tool(intent: Intent) -> ToolResult:
    try:
        if intent.name in _PER_SYMBOL and len(intent.symbols) > 1:
            result = _run_per_symbol(intent)
        else:
            result = TOOLS[intent.name](intent)
        if intent.corrections:
            note = "; ".join(f"**{typed}** is not a listed code, showing **{real}**"
                             for typed, real in intent.corrections.items())
            result.markdown = f"> ℹ️ {note}.\n\n" + result.markdown
        return result
    except ToolError as exc:
        return ToolResult(title="Not found", markdown=str(exc), narrate=False, data_type="error")
    except LookupError as exc:
        return ToolResult(title="No data", markdown=str(exc), narrate=False, data_type="error")
