# finbot — Curated market-data queries
#
# Hand-written SQL modelled on how the OMS project reads its market databases
# (broker/app/shared.py, broker/app/home.py, dseitch/modules/*_sync.py). Rules that
# keep the numbers right:
#   * A symbol has one row per board (PUBLIC, BLOCK, BUYIN, DEBT, ...). Analysis always
#     uses the PUBLIC board (or the symbol's primary board), never a sum over boards.
#   * <x>_chart_eod.date / <x>_index_eod.date are 'YYYYMMDD' strings (one row per day).
#   * Prices in marketdb are real numbers (no price_decimal scaling needed).
#   * chartdb / tick_chartdb hold one table per symbol (eod_<ticker>_<board>,
#     tick_<ticker>_<board>) and mix DSE and CSE rows, so always filter by exchange.
#   * dse_md_statistics is not reliably maintained, so 52-week figures are computed
#     from daily history instead.

import re
from datetime import datetime, timedelta, timezone

from app.core.config import MIN_SESSION_SYMBOLS
from app.core.database import run_query, table_exists, is_configured

BD_TZ = timezone(timedelta(hours=6))  # Asia/Dhaka, no DST
_DATE_RE = r"'^[0-9]{8}$'"


def bd_now() -> datetime:
    return datetime.now(BD_TZ)


def bd_today() -> str:
    return bd_now().strftime("%Y%m%d")


def days_ago(days: int, ref: str | None = None) -> str:
    base = datetime.strptime(ref, "%Y%m%d") if ref else bd_now().replace(tzinfo=None)
    return (base - timedelta(days=days)).strftime("%Y%m%d")


def prefix(exchange: str) -> str:
    return "cse" if (exchange or "").upper() == "CSE" else "dse"


def _ticker_table(kind: str, symbol: str, board: str) -> str:
    ticker = "".join(ch for ch in symbol if ch.isalnum()).lower()
    return f"{kind}_{ticker}_{board.lower()}"


def _f(v):
    try:
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None


# Instruments that are not shares: CSE lists futures/options/multi-leg contracts and treasury bonds
# on the PUBLIC board next to common stock (CS). DSE uses EQ (equity) and MF (mutual fund).
NON_STOCK_INSTR = ("FUT", "OPT", "MLEG", "TBOND", "TBILL")
_NON_STOCK_SQL = "('FUT', 'OPT', 'MLEG', 'TBOND', 'TBILL')"


def _not_derivative(p: str, col: str = "symbol") -> str:
    """SQL condition excluding derivatives and bonds by the instrument master."""
    return (f"{col} NOT IN (SELECT symbol FROM {p}_md_symbols "
            f"WHERE board = 'PUBLIC' AND symbol_instr IN {_NON_STOCK_SQL})")


# Symbol master join (one row per symbol on the PUBLIC board)
def _symbols_subquery(p: str) -> str:
    return f"""(SELECT DISTINCT ON (symbol) symbol, company_name, sector, symbol_category, symbol_instr
               FROM {p}_md_symbols WHERE board = 'PUBLIC' ORDER BY symbol, id DESC)"""


# Trading sessions
def recent_sessions(exchange: str, limit: int = 30, on_or_before: str | None = None) -> list[dict]:
    p = prefix(exchange)
    params = {"limit": limit, "upto": on_or_before or "99999999",
              "since": days_ago(180, on_or_before) if on_or_before else days_ago(180)}
    sql = f"""
        SELECT date, COUNT(*) FILTER (WHERE volume > 0) AS traded, SUM(total_value) AS turnover
        FROM {p}_chart_eod
        WHERE board = 'PUBLIC' AND date ~ {_DATE_RE} AND date <= :upto AND date >= :since
        GROUP BY date ORDER BY date DESC LIMIT :limit
    """
    rows = run_query("market", sql, params)
    if not rows:  # long gap: look further back
        params["since"] = "00000000"
        rows = run_query("market", sql, params)
    return rows


_eod_start_cache: dict[str, tuple[str, str | None]] = {}


def market_eod_start(exchange: str) -> str | None:
    """First date held in marketdb <x>_chart_eod (the OMS keeps ~1 year there; full history is in chartdb)."""
    p = prefix(exchange)
    today = bd_today()
    cached = _eod_start_cache.get(p)
    if cached and cached[0] == today:
        return cached[1]
    rows = run_query("market", f"SELECT MIN(date) AS d FROM {p}_chart_eod WHERE board = 'PUBLIC' AND date ~ {_DATE_RE}")
    first = rows[0]["d"] if rows else None
    _eod_start_cache[p] = (today, first)
    return first


def retention_note(exchange: str, start: str) -> str | None:
    """Note for market-wide questions that reach further back than marketdb keeps."""
    first = market_eod_start(exchange)
    if first and start < first:
        return (f"Market-wide daily data is kept for about one year (from "
                f"{first[:4]}-{first[4:6]}-{first[6:]}), so this covers only that part of the period. "
                f"Full history is available per symbol or index, e.g. \"GP 5 year performance\" or \"DSEX last 10 years\".")
    return None


def resolve_session(exchange: str, date_hint: str | None = None) -> dict:
    """
    Pick a HISTORICAL session from <x>_chart_eod. Only used when the user asks for a past day;
    "today" is always answered from the live tables (see tools._session_view).
      date_hint 'prev'      -> latest session before today
      date_hint 'YYYYMMDD'  -> exactly that date (or, if no trading that day, the closest earlier one, with a note)
    Never substitutes a different day on its own.
    """
    notes: list[str] = []
    explicit = date_hint if date_hint and re.fullmatch(r"\d{8}", date_hint) else None
    if not explicit and date_hint != "prev":
        raise ValueError("resolve_session is for past sessions only; use the live tables for today.")
    upto = explicit or days_ago(1)
    first = market_eod_start(exchange)
    if explicit and first and explicit < first:
        raise LookupError(
            f"Market-wide session data (all stocks for one day) is kept for about one year, starting "
            f"{first[:4]}-{first[4:6]}-{first[6:]}, so {explicit[:4]}-{explicit[4:6]}-{explicit[6:]} isn't available. "
            f"Older prices are available per symbol or index, e.g. \"GP history on that date\" or \"DSEX last 5 years\".")
    sessions = recent_sessions(exchange, 30, on_or_before=upto)
    if not sessions:
        raise LookupError(f"No {exchange} end-of-day data found on or before {upto[:4]}-{upto[4:6]}-{upto[6:]}.")

    chosen_idx = 0
    if explicit and sessions[0]["date"] != explicit:
        notes.append(f"No trading on {explicit[:4]}-{explicit[4:6]}-{explicit[6:]}; "
                     f"showing the closest earlier session.")
    chosen = sessions[chosen_idx]
    if (chosen["traded"] or 0) < MIN_SESSION_SYMBOLS:
        notes.append(f"Only {chosen['traded']} symbol(s) traded in this session (thin session).")
    latest = sessions[0]
    earlier = sessions[chosen_idx + 1:]
    prev = earlier[0] if earlier else None
    return {
        "date": chosen["date"],
        "traded": chosen["traded"],
        "prev_date": prev["date"] if prev else None,
        "latest_date": latest["date"],
        "is_latest": chosen_idx == 0 and not explicit,
        "partial": (chosen["traded"] or 0) < MIN_SESSION_SYMBOLS,
        "note": " ".join(notes),
    }


# Live session (today) — mirrors the OMS broker APIs (broker/app/shared.py)
# The OMS clears the live tables before each trading day, so they hold exactly today's session.
#   getmarkethealth     -> <x>_market_health WHERE date = today (Asia/Dhaka)
#   indexswidgetdata    -> <x>_md_index (+ today's OHLC from <x>_index_eod WHERE date = today)
#   gettopgainer/loser  -> <x>_md_ltp JOIN <x>_md_symbols ON symbol AND board, board = 'PUBLIC',
#                          ltp/ycp/total_qty NOT NULL, sign of ltp_change, ORDER BY ltp_changeper
#   getadvancedecline   -> boards PUBLIC, SPUBLIC, ATBPUB, DEBT, YIELDDBT; total_qty NOT NULL; sign of ltp_change
#   getsectorfeed       -> PUBLIC board, change % = (ltp - ycp) / ycp, averaged over the sector's symbols
#   market_turnover_summary (home.py) -> board segments of <x>_md_ltp
_TS = "to_timestamp(last_update, 'DD/MM/YYYY-HH12:MI:SS AM')"
_TS_OK = r"last_update ~ '^[0-9]{2}/[0-9]{2}/[0-9]{4}-'"
AD_BOARDS = "('PUBLIC', 'SPUBLIC', 'ATBPUB', 'DEBT', 'YIELDDBT')"
CSE_MAIN_INDICES = ("CSCX", "CSE30", "CSE50", "CASPI", "CSI")
INDEX_ORDER = {"dse": ["DSEX", "DS30", "DSES", "DSMEX"], "cse": ["CSCX", "CSE50", "CSE30", "CASPI", "CSI"]}

SEGMENTS = {  # same grouping as the OMS market turnover summary (broker/app/home.py)
    "Main board (PUBLIC, BLOCK, DEBT, YIELDDBT)": ("PUBLIC", "BLOCK", "DEBT", "YIELDDBT"),
    "SME (SPUBLIC, SBLOCK)": ("SPUBLIC", "SBLOCK"),
    "ATB (ATBPUB, ATBDEBT)": ("ATBPUB", "ATBDEBT"),
    "Block trades (BLOCK, SBLOCK)": ("BLOCK", "SBLOCK"),
}


def live_info(exchange: str) -> dict:
    """Today's date (Dhaka) and the last update time of the live price feed."""
    p = prefix(exchange)
    rows = run_query("market", f"""
        SELECT to_char(MAX({_TS}), 'DD/MM/YYYY HH12:MI AM') AS updated,
               to_char(MAX({_TS}), 'YYYYMMDD') AS feed_date
        FROM {p}_md_ltp WHERE {_TS_OK}
    """)
    r = rows[0] if rows else {}
    return {"date": bd_today(), "updated": r.get("updated"), "feed_date": r.get("feed_date")}


def live_breadth(exchange: str) -> dict:
    """Advance/decline exactly as broker /getadvancedecline/, plus PUBLIC board totals."""
    p = prefix(exchange)
    ad = run_query("market", f"""
        SELECT SUM(CASE WHEN ltp_change > 0 THEN 1 ELSE 0 END) AS advancers,
               SUM(CASE WHEN ltp_change < 0 THEN 1 ELSE 0 END) AS decliners,
               SUM(CASE WHEN ltp_change = 0 THEN 1 ELSE 0 END) AS unchanged
        FROM {p}_md_ltp
        WHERE board IN {AD_BOARDS} AND total_qty IS NOT NULL
    """)[0]
    pub = run_query("market", f"""
        SELECT COUNT(*) FILTER (WHERE total_qty IS NOT NULL AND total_qty > 0) AS traded,
               SUM(total_value) AS turnover, SUM(total_qty) AS volume, SUM(total_trades) AS trades
        FROM {p}_md_ltp WHERE board = 'PUBLIC'
    """)[0]
    out = {k: int(ad[k] or 0) for k in ("advancers", "decliners", "unchanged")}
    out.update(pub)
    out["traded"] = int(pub["traded"] or 0)
    return out


def live_segments(exchange: str) -> list[dict]:
    p = prefix(exchange)
    rows = run_query("market", f"""
        SELECT board, SUM(total_value) AS turnover, SUM(total_qty) AS volume, SUM(total_trades) AS trades
        FROM {p}_md_ltp GROUP BY board
    """)
    by_board = {r["board"]: r for r in rows}
    out = []
    for label, boards in SEGMENTS.items():
        sel = [by_board[b] for b in boards if b in by_board]
        out.append({"segment": label,
                    "turnover": sum(_f(r["turnover"]) or 0 for r in sel),
                    "volume": sum(_f(r["volume"]) or 0 for r in sel),
                    "trades": sum(_f(r["trades"]) or 0 for r in sel)})
    return out


def health_on(exchange: str, date: str | None = None, before: str | None = None) -> dict | None:
    """<x>_market_health row for an exact date (as broker /getmarkethealth/), or the latest day before `before`."""
    p = prefix(exchange)
    cols = ("date, total_turnover, buy_turnover, sell_turnover, buy_percent, sell_percent, "
            "total_volume, total_trade, last_update")
    if date:
        rows = run_query("market", f"SELECT {cols} FROM {p}_market_health WHERE date = :d ORDER BY id DESC LIMIT 1",
                         {"d": date})
    else:
        rows = run_query("market", f"""
            SELECT {cols} FROM {p}_market_health
            WHERE date ~ {_DATE_RE} AND date < :b AND total_turnover > 0
            ORDER BY date DESC, id DESC LIMIT 1""", {"b": before or "99999999"})
    return rows[0] if rows else None


def live_indices(exchange: str, names: list[str] | None = None) -> list[dict]:
    """As broker /indexswidgetdata/: <x>_md_index values + today's OHLC from <x>_index_eod."""
    p = prefix(exchange)
    params: dict = {}
    if names:
        cond = " WHERE UPPER(index_name) IN (" + ", ".join(f":n{i}" for i in range(len(names))) + ")"
        params = {f"n{i}": n.upper() for i, n in enumerate(names)}
    else:
        cond = f" WHERE index_name IN {CSE_MAIN_INDICES}" if p == "cse" else ""
    md_rows = run_query("market", f"""
        SELECT index_name, index_value, prev_value, index_change, index_changeper, last_update
        FROM {p}_md_index{cond} ORDER BY id
    """, params)
    eod = {r["index_name"]: r for r in run_query("market", f"""
        SELECT index_name, open, high, low, close FROM {p}_index_eod WHERE date = :today
    """, {"today": bd_today()})}
    order = INDEX_ORDER.get(p, [])
    out = []
    for r in md_rows:
        o = eod.get(r["index_name"], {})
        out.append({
            "index_name": r["index_name"], "close": _f(r["index_value"]), "prev_close": _f(r["prev_value"]),
            "change": _f(r["index_change"]), "change_pct": _f(r["index_changeper"]),
            "open": _f(o.get("open")) or None, "high": _f(o.get("high")) or None, "low": _f(o.get("low")) or None,
            "last_update": r["last_update"],
        })
    out.sort(key=lambda x: (order.index(x["index_name"]) if x["index_name"] in order else len(order), x["index_name"]))
    return out


_LIVE_MOVER = {
    "gainers": ("d.ltp_change > 0", "d.ltp_changeper DESC"),
    "losers": ("d.ltp_change < 0", "d.ltp_changeper ASC"),
    "turnover": ("d.total_value > 0", "d.total_value DESC"),
    "volume": ("d.total_qty > 0", "d.total_qty DESC"),
    "trades": ("d.total_trades > 0", "d.total_trades DESC"),
}


def live_movers(exchange: str, kind: str, n: int = 10, sector: str | None = None,
                category: str | None = None) -> list[dict]:
    """As broker /gettopgainer/ and /gettoploser/ (extended to turnover/volume/trade leaders)."""
    p = prefix(exchange)
    where, order = _LIVE_MOVER[kind]
    params: dict = {"n": n}
    if sector:
        where += " AND d.sector = :sector"
        params["sector"] = sector
    if category:
        where += " AND s.symbol_category = :category"
        params["category"] = category
    return run_query("market", f"""
        SELECT d.symbol, s.company_name, d.sector, s.symbol_category AS category,
               d.ltp AS close, d.ycp, d.open, d.high, d.low,
               d.ltp_change AS change, d.ltp_changeper AS change_pct,
               d.total_qty AS volume, d.total_value AS turnover, d.total_trades AS trades, d.last_update
        FROM {p}_md_ltp d
        JOIN {p}_md_symbols s ON d.symbol = s.symbol AND d.board = s.board
        WHERE d.ltp IS NOT NULL AND d.ycp IS NOT NULL AND d.total_qty IS NOT NULL
          AND d.board = 'PUBLIC' AND COALESCE(s.symbol_instr, '') NOT IN {_NON_STOCK_SQL} AND {where}
        ORDER BY {order}
        LIMIT :n
    """, params)


def live_sectors(exchange: str) -> list[dict]:
    """
    Sector view exactly as the OMS dashboard builds it from three broker endpoints:
      turnover / share  -> /getsectordata/     SUM(total_value) over ALL boards (PUBLIC, BLOCK, SPUBLIC ...)
      adv / dec / unch  -> /getsectorgaindata/ sign of ltp_change on the A/D boards, total_trades > 0
      avg change %      -> /getsectorfeed/     PUBLIC board, (ltp - ycp) / ycp averaged over all symbols
    """
    p = prefix(exchange)
    chg = "CASE WHEN ycp > 0 THEN ROUND(((ltp - ycp) / ycp * 100)::numeric, 2) END"
    ad = f"board IN {AD_BOARDS} AND total_trades > 0"
    rows = run_query("market", f"""
        SELECT COALESCE(NULLIF(sector, ''), 'Unclassified') AS sector,
               COUNT(*) FILTER (WHERE board = 'PUBLIC') AS symbols,
               COUNT(*) FILTER (WHERE board = 'PUBLIC' AND total_qty > 0) AS traded,
               COUNT(*) FILTER (WHERE {ad} AND ltp_change > 0) AS advancers,
               COUNT(*) FILTER (WHERE {ad} AND ltp_change < 0) AS decliners,
               COUNT(*) FILTER (WHERE {ad} AND ltp_change = 0) AS unchanged,
               SUM(total_value) AS turnover, SUM(total_qty) AS volume,
               AVG({chg}) FILTER (WHERE board = 'PUBLIC') AS avg_change_pct
        FROM {p}_md_ltp WHERE {_not_derivative(p)}
        GROUP BY 1
        HAVING COUNT(*) FILTER (WHERE board = 'PUBLIC') > 0 OR SUM(total_value) > 0
        ORDER BY turnover DESC NULLS LAST, avg_change_pct DESC NULLS LAST
    """)
    total = sum((_f(r["turnover"]) or 0) for r in rows) or None
    for r in rows:
        r["turnover_share_pct"] = (_f(r["turnover"]) or 0) / total * 100 if total else None
    return rows


def live_prices(exchange: str = "DSE") -> dict[str, float]:
    """Current price per symbol on the PUBLIC board: LTP, or YCP if not traded today."""
    p = prefix(exchange)
    rows = run_query("market", f"""
        SELECT symbol, CASE WHEN ltp > 0 THEN ltp ELSE ycp END AS price
        FROM {p}_md_ltp WHERE board = 'PUBLIC'
    """)
    return {r["symbol"]: float(r["price"]) for r in rows if r["price"]}


def bbo(exchange: str, symbols: list[str] | None = None) -> dict[str, dict]:
    """
    Best bid / best ask per symbol (PUBLIC board) from <x>_md_bbo — kept up to date by the OMS for
    every symbol, so a quote or spread needs no market-depth decoding. Prices are real numbers.
    """
    p = prefix(exchange)
    cond, params = "", {}
    if symbols:
        cond = " AND symbol = ANY(:syms)"
        params["syms"] = list(symbols)
    rows = run_query("market", f"""
        SELECT symbol, bid_price, bid_qty, ask_price, ask_qty, last_update
        FROM {p}_md_bbo WHERE board = 'PUBLIC' AND {_not_derivative(p)}{cond}
    """, params)
    out = {}
    for r in rows:
        out[r["symbol"]] = {
            "bid": _f(r["bid_price"]) or None, "bid_qty": int(r["bid_qty"] or 0),
            "ask": _f(r["ask_price"]) or None, "ask_qty": int(r["ask_qty"] or 0),
            "last_update": r["last_update"],
        }
    return out


def market_depth(exchange: str, symbol: str, board: str) -> dict:
    """
    Order book from <x>_md_mktdepth, decoded like the OMS (broker /getmktdepth/ + convert_levels):
    each level is [price, qty, [order sizes], order count]; DSE prices are integers scaled by
    10^price_decimals, CSE prices are stored as-is. Levels with zero quantity are skipped.
    """
    import json
    p = prefix(exchange)
    rows = run_query("market", f"""
        SELECT bid_levels, ask_levels, price_decimals, last_update
        FROM {p}_md_mktdepth WHERE symbol = :s AND board = :b LIMIT 1
    """, {"s": symbol, "b": board})
    out = {"bids": [], "asks": [], "last_update": None, "total_bid": 0, "total_ask": 0,
           "buy_pct": 0.0, "sell_pct": 0.0}
    if not rows:
        return out
    r = rows[0]
    decimals = r["price_decimals"] if r["price_decimals"] is not None else 2

    def decode(raw: str | None, key: str) -> list[dict]:
        if not raw:
            return []
        try:
            levels = json.loads(raw).get(key) or []
        except (ValueError, AttributeError):
            return []
        res = []
        for lv in levels:
            try:
                price = float(lv[0]) / (10 ** decimals) if p == "dse" else float(lv[0])
                qty = int(float(lv[1]))
                orders = int(lv[3]) if len(lv) > 3 and lv[3] is not None else None
            except (TypeError, ValueError, IndexError):
                continue
            if qty > 0:
                res.append({"price": price, "qty": qty, "orders": orders})
        return res

    out["bids"] = decode(r["bid_levels"], "bid_level")
    out["asks"] = decode(r["ask_levels"], "ask_level")
    out["last_update"] = r["last_update"]
    out["total_bid"] = sum(x["qty"] for x in out["bids"])
    out["total_ask"] = sum(x["qty"] for x in out["asks"])
    total = out["total_bid"] + out["total_ask"]
    if total:
        out["buy_pct"] = out["total_bid"] / total * 100
        out["sell_pct"] = out["total_ask"] / total * 100
    return out


STATS_MAX_AGE_DAYS = 3
_STAT_PERIODS = (("w", 7), ("2w", 14), ("4w", 28), ("26w", 182), ("52w", 364))


def _stats_fresh(last_update) -> bool:
    """<x>_md_statistics is only trusted when the OMS chart sync refreshed it recently."""
    try:
        ts = datetime.fromisoformat(str(last_update).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return False
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - ts).days <= STATS_MAX_AGE_DAYS


def statistics(exchange: str, symbol: str, board: str) -> dict | None:
    """
    1w/2w/4w/26w/52w highs, lows and changes. Uses <x>_md_statistics (OMS chart sync) when
    that row is fresh; otherwise computes the same figures from the cleaned daily candles
    plus today's live price, so a stale sync never shows last year's ranges as current.
    """
    p = prefix(exchange)
    rows = run_query("market", f"""
        SELECT h_w, l_w, h_2w, l_2w, h_4w, l_4w, h_26w, l_26w, h_52w, l_52w,
               ch_w, chp_w, ch_2w, chp_2w, ch_4w, chp_4w, ch_26w, chp_26w, ch_52w, chp_52w,
               close_w, close_2w, close_4w, close_26w, close_52w, last_update
        FROM {p}_md_statistics WHERE symbol = :s AND board = :b ORDER BY id DESC LIMIT 1
    """, {"s": symbol, "b": board})
    if rows and _stats_fresh(rows[0].get("last_update")):
        return rows[0]
    return _stats_from_bars(exchange, symbol, board)


def _stats_from_bars(exchange: str, symbol: str, board: str) -> dict | None:
    bars, _ = price_bars(exchange, symbol, board, 372)
    live = live_quote(exchange, symbol, board) or {}
    today = bd_today()
    if live and (_f(live.get("volume")) or 0) > 0 and _f(live.get("ltp")):
        bars = [b for b in bars if b["date"] != today] + [{
            "date": today, "close": _f(live["ltp"]),
            "high": _f(live.get("high")) or _f(live["ltp"]), "low": _f(live.get("low")) or _f(live["ltp"])}]
    if not bars:
        return None
    price = _f(live.get("ltp")) or _f(live.get("ycp")) or bars[-1]["close"]
    out: dict = {"computed": True}
    for key, days in _STAT_PERIODS:
        start = days_ago(days)
        window = [b for b in bars if b["date"] > start]
        before = [b for b in bars if b["date"] <= start]
        if not window:
            continue
        out[f"h_{key}"] = max((b.get("high") or b["close"]) for b in window)
        out[f"l_{key}"] = min((b.get("low") or b["close"]) for b in window)
        ref = before[-1]["close"] if before else None
        out[f"close_{key}"] = ref
        out[f"ch_{key}"] = price - ref if ref else None
        out[f"chp_{key}"] = (price - ref) / ref * 100 if ref else None
    return out


def _stats_table_fresh(p: str) -> bool:
    rows = run_query("market", f"SELECT MAX(last_update) AS u FROM {p}_md_statistics WHERE board = 'PUBLIC'")
    return bool(rows) and _stats_fresh(rows[0]["u"])


def live_near_52w(exchange: str, kind: str, n: int = 10) -> list[dict]:
    """
    Current price (LTP, or YCP if not traded today) against the 52-week range. The range comes
    from <x>_md_statistics when the OMS sync keeps it fresh, otherwise from a year of daily
    candles (isolated bad prints more than 3x off the symbol's median close are ignored).
    """
    p = prefix(exchange)
    order = "pct_from_high DESC" if kind == "high" else "pct_from_low ASC"
    if _stats_table_fresh(p):
        rng = f"""SELECT symbol, h_52w, l_52w FROM {p}_md_statistics WHERE board = 'PUBLIC'"""
    else:
        rng = f"""
            WITH hist AS (
                SELECT symbol, close,
                       CASE WHEN high BETWEEN close AND close * 1.5 THEN high ELSE close END AS high,
                       CASE WHEN low BETWEEN close / 1.5 AND close THEN low ELSE close END AS low
                FROM {p}_chart_eod
                WHERE board = 'PUBLIC' AND date ~ {_DATE_RE} AND date >= '{days_ago(364)}'
                  AND volume > 0 AND close > 0
            ), med AS (
                SELECT symbol, percentile_cont(0.5) WITHIN GROUP (ORDER BY close) AS m FROM hist GROUP BY symbol
            )
            SELECT h.symbol, MAX(h.high) AS h_52w, MIN(h.low) AS l_52w
            FROM hist h JOIN med ON med.symbol = h.symbol
            WHERE h.close BETWEEN med.m / 3 AND med.m * 3
            GROUP BY h.symbol"""
    return run_query("market", f"""
        WITH cur AS (
            SELECT symbol, sector, CASE WHEN ltp > 0 THEN ltp ELSE ycp END AS price,
                   COALESCE(total_qty, 0) > 0 AS traded_today
            FROM {p}_md_ltp WHERE board = 'PUBLIC' AND {_not_derivative(p)}
        ), rng AS ({rng}
        ), st AS (
            SELECT c.symbol, GREATEST(r.h_52w, CASE WHEN c.traded_today THEN c.price END) AS h_52w,
                   LEAST(r.l_52w, CASE WHEN c.traded_today THEN c.price END) AS l_52w
            FROM cur c JOIN rng r ON r.symbol = c.symbol
        )
        SELECT c.symbol, s.company_name, c.sector, c.price AS close, c.traded_today,
               st.h_52w AS high_52w, st.l_52w AS low_52w,
               (c.price - st.h_52w) / st.h_52w * 100 AS pct_from_high,
               (c.price - st.l_52w) / st.l_52w * 100 AS pct_from_low
        FROM cur c
        JOIN st ON st.symbol = c.symbol
        LEFT JOIN {_symbols_subquery(p)} s ON s.symbol = c.symbol
        WHERE c.price > 0 AND st.h_52w > 0 AND st.l_52w > 0 AND st.h_52w > st.l_52w
        ORDER BY {order}
        LIMIT :n
    """, {"n": n})


# Market-wide (historical sessions, from <x>_chart_eod)
def breadth(exchange: str, date: str) -> dict:
    p = prefix(exchange)
    rows = run_query("market", f"""
        SELECT COUNT(*) FILTER (WHERE volume > 0) AS traded,
               COUNT(*) FILTER (WHERE volume > 0 AND ltp_changeper > 0) AS advancers,
               COUNT(*) FILTER (WHERE volume > 0 AND ltp_changeper < 0) AS decliners,
               COUNT(*) FILTER (WHERE volume > 0 AND COALESCE(ltp_changeper, 0) = 0) AS unchanged,
               SUM(total_value) AS turnover, SUM(volume) AS volume, SUM(total_trades) AS trades
        FROM {p}_chart_eod WHERE board = 'PUBLIC' AND date = :d
    """, {"d": date})
    return rows[0] if rows else {}


def market_health(exchange: str, date: str) -> dict | None:
    p = prefix(exchange)
    rows = run_query("market", f"""
        SELECT date, total_turnover, total_volume, total_trade, last_update
        FROM {p}_market_health WHERE date = :d ORDER BY id DESC LIMIT 1
    """, {"d": date})
    return rows[0] if rows else None


def index_levels(exchange: str, date: str) -> list[dict]:
    """Close of every index on `date` and its change vs the previous recorded day."""
    p = prefix(exchange)
    rows = run_query("market", f"""
        SELECT index_name, date, open, high, low, close
        FROM {p}_index_eod
        WHERE date ~ {_DATE_RE} AND date <= :d AND date >= :since
        ORDER BY index_name, date
    """, {"d": date, "since": days_ago(60, date)})
    by_name: dict[str, list[dict]] = {}
    for r in rows:
        by_name.setdefault(r["index_name"], []).append(r)
    out = []
    for name, series in by_name.items():
        if series[-1]["date"] != date:
            continue
        cur = series[-1]
        close = _f(cur["close"])
        # previous record, skipping isolated bad prints (> 3x away)
        prev = next((r for r in reversed(series[:-1])
                     if close and _f(r["close"]) and close / 3 <= _f(r["close"]) <= close * 3), None)
        prev_close = _f(prev["close"]) if prev else None
        change = close - prev_close if close is not None and prev_close else None
        out.append({
            "index_name": name, "date": date, "close": close,
            "open": _f(cur["open"]), "high": _f(cur["high"]), "low": _f(cur["low"]),
            "prev_close": prev_close, "prev_date": prev["date"] if prev else None,
            "change": change,
            "change_pct": change / prev_close * 100 if change is not None and prev_close else None,
        })
    order = ["DSEX", "DS30", "DSES", "CDSET", "DSMEX", "ATBX", "CASPI", "CSCX", "CSE30", "CSE50", "CSI", "CSESMEX"]
    out.sort(key=lambda r: (order.index(r["index_name"]) if r["index_name"] in order else 99, r["index_name"]))
    return out


_MOVER_SQL = {
    "gainers": ("e.volume > 0 AND e.ltp_changeper > 0", "e.ltp_changeper DESC, e.total_value DESC"),
    "losers": ("e.volume > 0 AND e.ltp_changeper < 0", "e.ltp_changeper ASC, e.total_value DESC"),
    "turnover": ("e.total_value > 0", "e.total_value DESC"),
    "volume": ("e.volume > 0", "e.volume DESC"),
    "trades": ("e.total_trades > 0", "e.total_trades DESC"),
}


def top_movers(exchange: str, date: str, kind: str, n: int = 10,
               sector: str | None = None, category: str | None = None) -> list[dict]:
    p = prefix(exchange)
    where, order = _MOVER_SQL[kind]
    filters, params = [], {"d": date, "n": n}
    if sector:
        filters.append("s.sector = :sector")
        params["sector"] = sector
    if category:
        filters.append("s.symbol_category = :category")
        params["category"] = category
    extra = "".join(f" AND {f}" for f in filters)
    return run_query("market", f"""
        SELECT e.symbol, s.company_name, s.sector, s.symbol_category AS category,
               e.open, e.high, e.low, e.close, e.ltp_change AS change, e.ltp_changeper AS change_pct,
               e.volume, e.total_value AS turnover, e.total_trades AS trades
        FROM {p}_chart_eod e
        LEFT JOIN {_symbols_subquery(p)} s ON s.symbol = e.symbol
        WHERE e.board = 'PUBLIC' AND e.date = :d AND COALESCE(s.symbol_instr, '') NOT IN {_NON_STOCK_SQL}
          AND {where}{extra}
        ORDER BY {order}
        LIMIT :n
    """, params)


def near_52w(exchange: str, date: str, kind: str, n: int = 10) -> list[dict]:
    """Stocks closest to (or at) their 52-week high/low, measured on `date`."""
    p = prefix(exchange)
    order = "pct_from_high DESC" if kind == "high" else "pct_from_low ASC"
    return run_query("market", f"""
        WITH last AS (
            SELECT symbol, close FROM {p}_chart_eod
            WHERE board = 'PUBLIC' AND date = :d AND close > 0
        ), rng AS (
            SELECT symbol,
                   MAX(CASE WHEN high > 0 THEN high ELSE close END) AS high_52w,
                   MIN(CASE WHEN low > 0 THEN low ELSE close END) AS low_52w,
                   COUNT(*) AS days
            FROM {p}_chart_eod
            WHERE board = 'PUBLIC' AND date ~ {_DATE_RE} AND date > :start AND date <= :d AND close > 0
            GROUP BY symbol
        )
        SELECT l.symbol, s.company_name, s.sector, l.close, r.high_52w, r.low_52w,
               (l.close - r.high_52w) / r.high_52w * 100 AS pct_from_high,
               (l.close - r.low_52w) / r.low_52w * 100 AS pct_from_low
        FROM last l JOIN rng r USING (symbol)
        LEFT JOIN {_symbols_subquery(p)} s ON s.symbol = l.symbol
        WHERE r.high_52w > 0 AND r.low_52w > 0 AND r.days >= 20
        ORDER BY {order}
        LIMIT :n
    """, {"d": date, "start": days_ago(365, date), "n": n})


def sector_performance(exchange: str, date: str) -> list[dict]:
    """Past session, same rules as live_sectors (turnover over all boards, OMS A/D and average change)."""
    p = prefix(exchange)
    ad = f"e.board IN {AD_BOARDS} AND e.volume > 0"
    rows = run_query("market", f"""
        SELECT COALESCE(NULLIF(s.sector, ''), 'Unclassified') AS sector,
               COUNT(*) FILTER (WHERE e.board = 'PUBLIC' AND e.volume > 0) AS traded,
               COUNT(*) FILTER (WHERE {ad} AND e.ltp_change > 0) AS advancers,
               COUNT(*) FILTER (WHERE {ad} AND e.ltp_change < 0) AS decliners,
               COUNT(*) FILTER (WHERE {ad} AND COALESCE(e.ltp_change, 0) = 0) AS unchanged,
               SUM(e.total_value) AS turnover, SUM(e.volume) AS volume,
               AVG(COALESCE(e.ltp_changeper, 0)) FILTER (WHERE e.board = 'PUBLIC') AS avg_change_pct
        FROM {p}_chart_eod e
        JOIN {_symbols_subquery(p)} s ON s.symbol = e.symbol
        WHERE e.date = :d AND COALESCE(s.symbol_instr, '') NOT IN {_NON_STOCK_SQL}
        GROUP BY 1 HAVING COUNT(*) FILTER (WHERE e.board = 'PUBLIC' AND e.volume > 0) > 0
        ORDER BY turnover DESC NULLS LAST
    """, {"d": date})
    total = sum((r["turnover"] or 0) for r in rows) or None
    for r in rows:
        r["turnover_share_pct"] = (r["turnover"] or 0) / total * 100 if total else None
    return rows


def period_sessions(exchange: str, start: str, end: str) -> list[dict]:
    """Per-session market aggregates (PUBLIC board) between two YYYYMMDD dates, inclusive."""
    p = prefix(exchange)
    return run_query("market", f"""
        SELECT date, COUNT(*) FILTER (WHERE volume > 0) AS traded,
               COUNT(*) FILTER (WHERE volume > 0 AND ltp_changeper > 0) AS advancers,
               COUNT(*) FILTER (WHERE volume > 0 AND ltp_changeper < 0) AS decliners,
               SUM(total_value) AS turnover, SUM(volume) AS volume, SUM(total_trades) AS trades
        FROM {p}_chart_eod
        WHERE board = 'PUBLIC' AND date ~ {_DATE_RE} AND date BETWEEN :start AND :end
        GROUP BY date ORDER BY date
    """, {"start": start, "end": end})


def period_movers(exchange: str, start: str, end: str, kind: str, n: int = 10,
                  sector: str | None = None, category: str | None = None) -> list[dict]:
    """
    Performance of each symbol over a period: last close on/before `end` versus the last close
    BEFORE `start` (so the first day's move is included). Turnover/volume summed over the period.
    """
    p = prefix(exchange)
    order = {
        "gainers": "change_pct DESC", "losers": "change_pct ASC", "turnover": "turnover DESC",
        "volume": "volume DESC", "trades": "trades DESC",
    }[kind]
    where = {"gainers": "change_pct > 0", "losers": "change_pct < 0"}.get(kind, "turnover > 0")
    filters, params = [], {"base_from": days_ago(30, start), "start": start, "end": end, "n": n}
    if sector:
        filters.append("s.sector = :sector")
        params["sector"] = sector
    if category:
        filters.append("s.symbol_category = :category")
        params["category"] = category
    extra = "".join(f" AND {f}" for f in filters)
    return run_query("market", f"""
        WITH rows AS (
            SELECT symbol, date, close, volume, total_value, total_trades
            FROM {p}_chart_eod
            WHERE board = 'PUBLIC' AND date ~ {_DATE_RE} AND date BETWEEN :base_from AND :end AND close > 0
        ), base AS (
            SELECT DISTINCT ON (symbol) symbol, close AS base_close, date AS base_date
            FROM rows WHERE date < :start ORDER BY symbol, date DESC
        ), last AS (
            SELECT DISTINCT ON (symbol) symbol, close AS last_close, date AS last_date
            FROM rows WHERE date >= :start ORDER BY symbol, date DESC
        ), agg AS (
            SELECT symbol, SUM(volume) AS volume, SUM(total_value) AS turnover,
                   SUM(total_trades) AS trades, COUNT(*) FILTER (WHERE volume > 0) AS sessions
            FROM rows WHERE date >= :start GROUP BY symbol
        ), perf AS (
            SELECT l.symbol, b.base_close, b.base_date, l.last_close, l.last_date,
                   (l.last_close - b.base_close) / b.base_close * 100 AS change_pct,
                   a.volume, a.turnover, a.trades, a.sessions
            FROM last l JOIN base b USING (symbol) JOIN agg a USING (symbol)
            -- discard pairs more than 3x apart: bad prints, not real moves
            WHERE l.last_close BETWEEN b.base_close / 3 AND b.base_close * 3
        )
        SELECT perf.*, s.company_name, s.sector, s.symbol_category AS category
        FROM perf LEFT JOIN {_symbols_subquery(p)} s ON s.symbol = perf.symbol
        WHERE {where}{extra}
        ORDER BY {order}
        LIMIT :n
    """, params)


def market_status(exchange: str) -> list[dict]:
    p = prefix(exchange)
    return run_query("market", f"""
        SELECT board, event_code, event_msg, last_update FROM {p}_md_mktstatus ORDER BY id
    """)


# Single symbol
def live_quote(exchange: str, symbol: str, board: str) -> dict | None:
    p = prefix(exchange)
    rows = run_query("market", f"""
        SELECT symbol, board, sector, ltp, ycp, open, high, low, close,
               ltp_change, ltp_changeper, total_qty AS volume, total_value AS turnover,
               total_trades AS trades, circuit_up, circuit_down, trading_state, last_qty, last_update
        FROM {p}_md_ltp WHERE symbol = :s AND board = :b LIMIT 1
    """, {"s": symbol, "b": board})
    return rows[0] if rows else None


def last_sessions_for_symbol(exchange: str, symbol: str, board: str, n: int = 2) -> list[dict]:
    p = prefix(exchange)
    return run_query("market", f"""
        SELECT date, open, high, low, close, ltp_change AS change, ltp_changeper AS change_pct,
               volume, total_value AS turnover, total_trades AS trades
        FROM {p}_chart_eod
        WHERE symbol = :s AND board = :b AND date ~ {_DATE_RE} AND volume > 0
        ORDER BY date DESC LIMIT :n
    """, {"s": symbol, "b": board, "n": n})


def is_suspended(exchange: str, symbol: str, board: str) -> bool:
    p = prefix(exchange)
    rows = run_query("market", f"SELECT 1 AS x FROM {p}_md_suspended WHERE symbol = :s AND board = :b LIMIT 1",
                     {"s": symbol, "b": board})
    return bool(rows)


def fundamentals(symbol: str) -> dict | None:
    """Snapshot fundamentals from stockdb.basic_info (DSE listed companies)."""
    rows = run_query("financial", """
        SELECT symbol, p_e, trailing_pe, nav, dividend_yield, market_cap, total_share, free_float,
               paid_up_capital, reserve, year_end, year_value, wh52, wl52, last_update
        FROM public.basic_info WHERE symbol = :s ORDER BY id DESC LIMIT 1
    """, {"s": symbol})
    return rows[0] if rows else None


def face_value(symbol: str) -> tuple[float, bool]:
    """Face value per share = paid_up_capital (Tk million) / total_share. Returns (value, derived?)."""
    rows = run_query("financial", """
        SELECT paid_up_capital, total_share FROM public.basic_info WHERE symbol = :s ORDER BY id DESC LIMIT 1
    """, {"s": symbol})
    if rows and rows[0]["total_share"] and rows[0]["paid_up_capital"]:
        fv = float(rows[0]["paid_up_capital"]) * 1_000_000 / float(rows[0]["total_share"])
        for standard in (1, 2, 5, 10, 20, 25, 50, 100, 1000):
            if abs(fv - standard) / standard < 0.02:
                return float(standard), True
    return 10.0, False


def dividend_history(symbol: str) -> list[dict]:
    """Yearly dividends: cash and stock as % of face value, yield %."""
    return run_query("financial", """
        SELECT year, cash, stock, rights, yield_pct
        FROM public.dividend_history
        WHERE symbol = :s AND year ~ '^[0-9]{4}$'
        ORDER BY year DESC
    """, {"s": symbol})


def dividend_declarations(symbol: str, n: int = 10) -> list[dict]:
    """
    Declarations from dividend_corp_action. Date fields hold '-' or NULL until set, so they are
    parsed only when they are 8 digits (declaration/record: DDMMYYYY, AGM: YYYYMMDD).
    """
    return run_query("financial", """
        SELECT dividend,
               CASE WHEN declaration_date ~ '^[0-9]{8}$' THEN TO_DATE(declaration_date, 'DDMMYYYY') END AS declared,
               CASE WHEN record_date ~ '^[0-9]{8}$' THEN TO_DATE(record_date, 'DDMMYYYY') END AS record_date,
               CASE WHEN agm_date ~ '^[0-9]{8}$' THEN TO_DATE(agm_date, 'YYYYMMDD') END AS agm_date
        FROM public.dividend_corp_action
        WHERE symbol = :s
        ORDER BY declared DESC NULLS LAST, id DESC
        LIMIT :n
    """, {"s": symbol, "n": n})


def last_dividend(symbol: str) -> dict | None:
    """
    OMS "LAST.DIV" (broker/app/quote.py getLatestCashAndStockDividend): the latest declaration that has
    a valid record date and declaration date.
    """
    rows = run_query("financial", """
        SELECT dividend, TO_DATE(record_date, 'DDMMYYYY') AS record_date,
               TO_DATE(declaration_date, 'DDMMYYYY') AS declared
        FROM public.dividend_corp_action
        WHERE symbol = :s AND record_date ~ '^[0-9]{8}$' AND declaration_date ~ '^[0-9]{8}$'
        ORDER BY TO_DATE(declaration_date, 'DDMMYYYY') DESC LIMIT 1
    """, {"s": symbol})
    return rows[0] if rows else None


def latest_dividends_all() -> list[dict]:
    """
    Per symbol, the OMS "LAST.DIV" declaration, with what is needed to rank it:
    face value inputs (paid_up_capital in Tk million / total_share) and basic_info.market_cap.
    """
    return run_query("financial", """
        WITH last AS (
            SELECT DISTINCT ON (symbol) symbol, dividend,
                   TO_DATE(declaration_date, 'DDMMYYYY') AS declared,
                   TO_DATE(record_date, 'DDMMYYYY') AS record_date
            FROM public.dividend_corp_action
            WHERE record_date ~ '^[0-9]{8}$' AND declaration_date ~ '^[0-9]{8}$'
              AND dividend IS NOT NULL AND dividend <> '-'
            ORDER BY symbol, TO_DATE(declaration_date, 'DDMMYYYY') DESC
        )
        SELECT l.*, b.paid_up_capital, b.total_share, b.market_cap, b.dividend_yield
        FROM last l
        LEFT JOIN (SELECT DISTINCT ON (symbol) symbol, paid_up_capital, total_share, market_cap, dividend_yield
                   FROM public.basic_info ORDER BY symbol, id DESC) b USING (symbol)
    """)


def annual_eps(symbol: str, n: int = 2) -> list[dict]:
    """As OMS getLatestFinancialAnnualEPSRecords."""
    return run_query("financial", """
        SELECT year_value, eps FROM public.financial_annual
        WHERE symbol = :s ORDER BY year_value DESC LIMIT :n
    """, {"s": symbol, "n": n})


def eps_ttm(symbol: str) -> tuple[float | None, list[dict]]:
    """
    OMS EPS (TTM): when the latest Q1 belongs to a year after the latest audited annual EPS,
    TTM = average(latest year's Q1..Q3 EPS) x 4. Returns (ttm or None, latest-year quarter rows).
    """
    rows = run_query("financial", """
        WITH q AS (
            SELECT UPPER(TRIM(quarter)) AS quarter, eps, TO_DATE(quarter_date, 'DDMMYYYY') AS qd
            FROM public.financial_quarterly
            WHERE symbol = :s AND quarter_date ~ '^[0-9]{8}$' AND UPPER(TRIM(quarter)) IN ('Q1', 'Q2', 'Q3')
        ), l AS (SELECT MAX(qd) AS d FROM q WHERE quarter = 'Q1')
        SELECT q.quarter, q.qd AS quarter_end, q.eps FROM q, l WHERE q.qd >= l.d ORDER BY q.qd
    """, {"s": symbol})
    annual = annual_eps(symbol, 1)
    if not rows or not annual or not annual[0]["year_value"]:
        return None, rows
    q1_year = int(str(rows[0]["quarter_end"])[:4])
    try:
        annual_year = int(annual[0]["year_value"])
    except (TypeError, ValueError):
        return None, rows
    vals = [float(r["eps"]) for r in rows if r["eps"] is not None]
    if q1_year > annual_year and vals:
        return round(sum(vals) / len(vals) * 4, 2), rows
    return None, rows


def latest_eps(symbol: str, n: int = 4) -> list[dict]:
    return run_query("financial", """
        SELECT quarter, quarter_date, eps FROM public.financial_quarterly
        WHERE symbol = :s AND quarter_date ~ '^[0-9]{8}$'
        ORDER BY TO_DATE(quarter_date, 'DDMMYYYY') DESC LIMIT :n
    """, {"s": symbol, "n": n})


def _clean_bars(rows: list[dict]) -> list[dict]:
    """One candle per date, positive close, implausible high/low removed."""
    by_date: dict[str, dict] = {}
    for r in rows:
        close = _f(r.get("close"))
        if not close or close <= 0:
            continue
        high, low, opn = _f(r.get("high")) or None, _f(r.get("low")) or None, _f(r.get("open")) or None
        if high is not None and (high < close or high > close * 1.5):
            high = None
        if low is not None and (low > close or low < close / 1.5):
            low = None
        if opn is not None and not (close / 1.5 <= opn <= close * 1.5):
            opn = None
        by_date[r["date"]] = {
            "date": r["date"],
            "open": opn,
            "high": high,
            "low": low,
            "close": close,
            "volume": _f(r.get("volume")) or 0,
            "value": _f(r.get("total_value")) or 0,
            "trades": _f(r.get("total_trades")) or 0,
        }
    return [by_date[d] for d in sorted(by_date)]


def drop_outliers(bars: list[dict]) -> tuple[list[dict], list[str]]:
    """
    Remove isolated bad prints: a close more than 3x (or under 1/3) the median of the
    surrounding closes. DSE circuit breakers cap genuine daily moves at ~10%, so such
    candles are feed/test-data errors and would corrupt returns, highs and averages.
    """
    if len(bars) < 3:
        return bars, []

    def med(vals):
        vals = sorted(vals)
        return vals[len(vals) // 2] if vals else None

    def off(price, ref, limit):
        return ref and ref > 0 and (price > ref * limit or price < ref / limit)

    closes = [b["close"] for b in bars]
    keep, dropped = [], []
    for i, b in enumerate(bars):
        before, after = closes[max(0, i - 5):i], closes[i + 1:i + 6]
        c = b["close"]
        if len(before) >= 2 and len(after) >= 2:
            # Isolated spike: far from BOTH sides. A real level shift (e.g. stock-dividend
            # price adjustment) differs from one side only and is kept.
            bad = off(c, med(before), 1.6) and off(c, med(after), 1.6)
        else:
            side = before if len(before) >= 2 else after
            bad = len(side) >= 2 and off(c, med(side), 3)
        if bad:
            dropped.append(b["date"])
            continue
        keep.append(b)
    return keep, dropped


def _chart_rows(table: str, exchange: str, start: str, before: str | None) -> list[dict]:
    if not is_configured("chart") or not table_exists("chart", table):
        return []
    try:
        return run_query("chart", f"""
            SELECT date, open, high, low, close, volume, total_value, total_trades
            FROM {table}
            WHERE exchange = :ex AND date ~ {_DATE_RE} AND date >= :start AND date < :before
            ORDER BY date, id
        """, {"ex": exchange.upper(), "start": start, "before": before or "99999999"})
    except Exception:
        return []


def _merge_history(market_rows: list[dict], chart_table: str, exchange: str, start: str) -> tuple[list[dict], str, list[str]]:
    """
    marketdb (<x>_chart_eod / <x>_index_eod, written by the live OMS sync) is the primary
    source. chartdb only extends the series to dates before marketdb's first record,
    unless HISTORY_SOURCE=chart.
    """
    from app.core.config import HISTORY_SOURCE
    if HISTORY_SOURCE == "chart":
        chart = _clean_bars(_chart_rows(chart_table, exchange, start, None))
        if chart:
            bars, dropped = drop_outliers(chart)
            return bars, "chartdb", dropped
    market = _clean_bars(market_rows)
    source = "marketdb"
    earliest = market[0]["date"] if market else None
    if earliest is None or earliest > days_ago(7, start):
        older = _clean_bars(_chart_rows(chart_table, exchange, start, earliest))
        if older:
            market = older + market
            source = "marketdb + chartdb (older history)" if earliest else "chartdb"
    bars, dropped = drop_outliers(market)
    return bars, source, dropped


def price_bars(exchange: str, symbol: str, board: str, days: int) -> tuple[list[dict], str]:
    """Daily candles (ascending) for a symbol on its primary board."""
    bars, source, _ = price_bars_ex(exchange, symbol, board, days)
    return bars, source


def price_bars_ex(exchange: str, symbol: str, board: str, days: int) -> tuple[list[dict], str, list[str]]:
    start = days_ago(days)
    p = prefix(exchange)
    rows = run_query("market", f"""
        SELECT date, open, high, low, close, volume, total_value, total_trades
        FROM {p}_chart_eod
        WHERE symbol = :s AND board = :b AND date ~ {_DATE_RE} AND date >= :start
        ORDER BY date, id
    """, {"s": symbol, "b": board, "start": start})
    return _merge_history(rows, _ticker_table("eod", symbol, board), exchange, start)


def index_bars(exchange: str, index_name: str, days: int) -> tuple[list[dict], str, list[str]]:
    start = days_ago(days)
    p = prefix(exchange)
    rows = run_query("market", f"""
        SELECT date, open, high, low, close FROM {p}_index_eod
        WHERE index_name = :n AND date ~ {_DATE_RE} AND date >= :start ORDER BY date, id
    """, {"n": index_name, "start": start})
    table = "eod_" + "".join(ch for ch in index_name if ch.isalnum()).lower() + "_index"
    return _merge_history(rows, table, exchange, start)


def intraday_bars(exchange: str, symbol: str, board: str, date: str | None = None) -> tuple[list[dict], str | None]:
    """1-minute candles for one session from tick_chartdb (latest session by default)."""
    if not is_configured("tick"):
        return [], None
    table = _ticker_table("tick", symbol, board)
    if not table_exists("tick", table):
        return [], None
    ex = exchange.upper()
    if not date:
        latest = run_query("tick", f"""
            SELECT date FROM {table} WHERE exchange = :ex AND date ~ {_DATE_RE}
            ORDER BY id DESC LIMIT 1
        """, {"ex": ex})
        if not latest:
            return [], None
        date = latest[0]["date"]
    rows = run_query("tick", f"""
        SELECT time, open, high, low, close, volume FROM {table}
        WHERE exchange = :ex AND date = :d ORDER BY time, id
    """, {"ex": ex, "d": date})
    bars = []
    for r in rows:
        close = _f(r["close"])
        if not close:
            continue
        ts = datetime.fromtimestamp(float(r["time"]), BD_TZ) if r["time"] else None
        bars.append({
            "time": ts.strftime("%H:%M") if ts else "-",
            "open": _f(r["open"]) or close, "high": _f(r["high"]) or close,
            "low": _f(r["low"]) or close, "close": close, "volume": _f(r["volume"]) or 0,
        })
    return bars, date


def news(exchange: str, symbol: str | None = None, n: int = 10) -> list[dict]:
    params: dict = {"ex": exchange.upper(), "n": n}
    cond = ""
    if symbol:
        cond = " AND UPPER(news_ref) = :s"
        params["s"] = symbol.upper()
    return run_query("market", f"""
        SELECT news_date, news_ref, news_type, news_title, news_text
        FROM dse_md_news WHERE exchange = :ex{cond}
        ORDER BY id DESC LIMIT :n
    """, params)


# Shareholding composition (stockdb directors_share_holding, as OMS quote / analysis pages)
_HOLD_COLS = ("sponsor_director", "govt_share", "institute_share", "foreign_share", "public_share")


def shareholding(symbol: str, n: int = 13) -> list[dict]:
    """Monthly holding composition (% of shares), newest first. holding_date is 'DDMMYYYY'."""
    return run_query("financial", f"""
        SELECT holding_date, {", ".join(_HOLD_COLS)}
        FROM directors_share_holding
        WHERE symbol = :s AND holding_date ~ '^[0-9]{{8}}$'
        ORDER BY TO_DATE(holding_date, 'DDMMYYYY') DESC, id DESC
        LIMIT :n
    """, {"s": symbol, "n": n})


def shareholding_latest_all() -> list[dict]:
    """Latest holding row per symbol."""
    return run_query("financial", f"""
        SELECT DISTINCT ON (symbol) symbol, holding_date, {", ".join(_HOLD_COLS)}
        FROM directors_share_holding
        WHERE holding_date ~ '^[0-9]{{8}}$'
        ORDER BY symbol, TO_DATE(holding_date, 'DDMMYYYY') DESC, id DESC
    """)
