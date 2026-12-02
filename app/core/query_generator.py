# finbot - Dynamic SQL Query Generator (fallback path)
#
# Flow: user_message + curated schema notes -> LLM -> SQL -> validate -> read-only execute -> rows
#
# Most market questions are answered by the curated tools in app/market/ (no LLM-written SQL).
# This generator handles everything else, mainly fundamentals in stockdb (EPS, dividends,
# shareholding, financial statements) and ad-hoc market questions on marketdb.
#
# Accuracy measures:
#   * Only a whitelist of relevant tables is shown to the model, in a compact format.
#   * Hand-written notes explain how the data is stored (text dates, boards, units).
#   * Worked examples show correct patterns for the most common questions.
#   * Today's date is given so relative periods ("last year") resolve correctly.
#   * Execution is READ ONLY with a statement timeout and a row cap.

import re
from collections.abc import Awaitable, Callable

from app.core.config import SQL_MAX_ROWS
from app.core.database import run_query, get_db_schema
from app.services.llm import ask_llm

# Datasources
DATASOURCES: dict[str, dict] = {
    "financial": {
        "db": "financial",
        "label": "stockdb — fundamentals of companies listed on the Dhaka Stock Exchange (DSE)",
        "tables": {
            "basic_info", "financial_annual", "financial_quarterly", "dividend_history",
            "dividend_corp_action", "corporate_event", "directors_share_holding", "profile",
            "company", "insider_activity_corp_action", "client_wise_statistics",
        },
        "notes": """\
- Symbols are DSE trading codes in UPPER CASE (e.g. 'GP', 'SQURPHARMA', 'BATBC').
- basic_info: ONE current snapshot row per symbol. p_e = audited P/E, trailing_pe, dividend_yield (%),
  market_cap (Tk), total_share, free_float (number of free-float SHARES, not %), paid_up_capital,
  reserve, yesterday_close, wh52/wl52 (52-week high/low), year_end (e.g. '31-Dec'), year_value (FY).
  nav is TEXT and may be '-': use CASE WHEN nav ~ '^-?[0-9.]+$' THEN nav::numeric END.
- financial_annual: one row per symbol per fiscal year; year_value is TEXT 'YYYY' (ORDER BY year_value DESC works).
  Columns: eps, nav, nocfps, revenue, net_income, total_assets, total_liabilities, total_equity, roe, roa, ...
- financial_quarterly: quarter_date is TEXT 'DDMMYYYY' (e.g. '30092026'); quarter is 'Q1'..'Q4'.
  NEVER order or compare quarter_date as text: use TO_DATE(quarter_date, 'DDMMYYYY').
- dividend_history: year is TEXT 'YYYY'; cash and stock are PERCENT OF FACE VALUE (face value Tk 10),
  so cash = 215 means 215% = Tk 21.50 per share; yield_pct = dividend yield %.
- dividend_corp_action: declaration_date and record_date are TEXT 'DDMMYYYY' (use TO_DATE(x, 'DDMMYYYY'));
  agm_date is TEXT 'YYYYMMDD' (use TO_DATE(agm_date, 'YYYYMMDD')). Any of these may be '-' or NULL when not
  set yet. dividend is text like '215%C' or '5%C | 10%S' (C = cash, S = stock/bonus) or '-'.
  NEVER sort or compare the dividend text (as text '980%C' < '9%C'). For numeric cash %, use
  dividend_history.cash, or extract: (substring(dividend from '([0-9.]+)%C'))::numeric.
- directors_share_holding: holding_date TEXT 'DDMMYYYY'; sponsor_director, govt_share, institute_share,
  foreign_share, public_share are percentages. Latest holding = ORDER BY TO_DATE(holding_date,'DDMMYYYY') DESC.
- corporate_event: action_date TEXT 'YYYY-MM-DD', declaration_date TEXT 'YYYYMMDD'; news describes the event
  (e.g. 'FINAL EPS', 'DIVIDEND'); impact = HIGH/MEDIUM/LOW.
- insider_activity_corp_action: declaration_date TEXT 'DDMMYYYY'; news_title/news_content describe buy/sell
  declarations by sponsors and directors.
- client_wise_statistics: market-wide daily participation (%) by investor type; date is a real DATE.
- profile: sector, industry, address, contact, web_address, company_profile per symbol.
- Monetary values in financial_annual / financial_quarterly are stored as provided by the source.""",
        "examples": """\
Q: EPS of GP for the last 4 quarters
SQL: SELECT symbol, quarter, TO_DATE(quarter_date, 'DDMMYYYY') AS quarter_end, eps FROM public.financial_quarterly WHERE symbol = 'GP' ORDER BY TO_DATE(quarter_date, 'DDMMYYYY') DESC LIMIT 4;

Q: dividend history of BATBC for the last 5 years
SQL: SELECT symbol, year, cash AS cash_dividend_pct, stock AS stock_dividend_pct, yield_pct FROM public.dividend_history WHERE symbol = 'BATBC' ORDER BY year DESC LIMIT 5;

Q: which companies have a P/E below 10
SQL: SELECT symbol, p_e, trailing_pe, market_cap, dividend_yield FROM public.basic_info WHERE p_e > 0 AND p_e < 10 ORDER BY p_e;

Q: upcoming AGMs
SQL: SELECT symbol, dividend, TO_DATE(record_date, 'DDMMYYYY') AS record_date, TO_DATE(agm_date, 'YYYYMMDD') AS agm_date FROM public.dividend_corp_action WHERE agm_date ~ '^[0-9]{8}$' AND TO_DATE(agm_date, 'YYYYMMDD') >= CURRENT_DATE ORDER BY TO_DATE(agm_date, 'YYYYMMDD');""",
    },
    "market": {
        "db": "market",
        "label": "marketdb — live and end-of-day trading data for DSE (dse_*) and CSE (cse_*)",
        "tables": {
            "dse_chart_eod", "dse_index_eod", "dse_market_health", "dse_md_ltp", "dse_md_symbols",
            "dse_md_index", "dse_md_news", "dse_md_suspended", "dse_md_mktstatus", "dsex_symbols",
            "dse_md_statistics", "cse_md_statistics", "dse_md_bbo", "cse_md_bbo",
            "cse_chart_eod", "cse_index_eod", "cse_market_health", "cse_md_ltp", "cse_md_symbols",
            "cse_md_index",
        },
        "notes": """\
- Default exchange is DSE (dse_* tables). Use cse_* only when the user asks about CSE.
- TODAY / current / live questions: use dse_md_ltp, dse_md_index and dse_market_health. These live tables
  are cleared before each trading day, so they hold exactly today's session. Use dse_chart_eod ONLY for
  past dates or multi-day history.
- RETENTION: dse_chart_eod / dse_index_eod keep only about the last 1 year. Do not expect older dates there.
- dse_md_bbo / cse_md_bbo: best bid and best ask per symbol and board, updated live (bid_price, bid_qty,
  ask_price, ask_qty; prices are real numbers; 0 or NULL means no order on that side). Use them for bid/ask,
  spread (ask_price - bid_price) and DSE-vs-CSE arbitrage (PUBLIC board): buy DSE / sell CSE when
  cse.bid_price > dse.ask_price; buy CSE / sell DSE when dse.bid_price > cse.ask_price.
- CSE also lists futures/options/bonds on the PUBLIC board: cse_md_symbols.symbol_instr IN
  ('FUT','OPT','MLEG','TBOND','TBILL'). Exclude them for stock questions (shares are 'CS' on CSE, 'EQ'/'MF' on DSE).
- dse_md_statistics: per symbol and board, h_w/l_w, h_2w/l_2w, h_4w/l_4w, h_26w/l_26w, h_52w/l_52w
  (period highs/lows) and ch_*/chp_* (change and % change over that period). Use it for 52-week
  high/low and weekly/monthly performance questions (board = 'PUBLIC').
- BOARDS: each symbol has one row PER BOARD (PUBLIC, BLOCK, BUYIN, DEBT, SPUBLIC, ATBPUB, ...).
  ALWAYS filter board = 'PUBLIC' for stock prices, gainers/losers, turnover and market statistics,
  otherwise rows are double counted.
- dse_chart_eod: one row per symbol per board per trading day. date is TEXT 'YYYYMMDD' (e.g. '20261201'),
  so compare dates as text: date >= '20261101'. Columns: open, high, low, close, volume (shares),
  total_value (turnover in Tk), total_trades, ltp_change, ltp_changeper (% change vs previous close).
  Latest trading day: (SELECT MAX(date) FROM dse_chart_eod WHERE board = 'PUBLIC').
- dse_md_ltp: live snapshot, one row per symbol per board: ltp (last traded price), ycp (previous close),
  ltp_change, ltp_changeper, total_qty (volume), total_value (turnover Tk), total_trades, circuit_up,
  circuit_down. Prices are real numbers in Tk (no scaling).
- dse_md_symbols: instrument master. company_name, sector, symbol_category (A/B/N/Z), symbol_instr
  (EQ = equity, MF = mutual fund). Join on symbol AND board = 'PUBLIC'.
- dse_index_eod: index_name ('DSEX','DS30','DSES','CDSET','DSMEX'), date TEXT 'YYYYMMDD', open/high/low/close.
- dse_md_index: live index_value, prev_value, index_change, index_changeper.
- dse_market_health: one row per date (TEXT 'YYYYMMDD'): total_turnover, total_volume, total_trade (all boards).
- dse_md_news: news_date TEXT 'DD/MM/YYYY', news_ref = symbol (or 'DSE NEWS'), news_type, news_title,
  news_text, exchange ('DSE'/'CSE'). Latest first: ORDER BY id DESC.
- last_update columns are TEXT 'DD/MM/YYYY-HH:MI:SS AM'; do not use them for date logic.""",
        "examples": """\
Q: today's total market turnover
SQL: SELECT date, total_turnover, total_volume, total_trade FROM public.dse_market_health ORDER BY date DESC, id DESC LIMIT 1;

Q: GP closing prices for the last 10 sessions
SQL: SELECT date, open, high, low, close, volume, total_value AS turnover FROM public.dse_chart_eod WHERE symbol = 'GP' AND board = 'PUBLIC' ORDER BY date DESC LIMIT 10;

Q: average daily market turnover in November 2026
SQL: SELECT AVG(day_turnover) AS avg_daily_turnover, COUNT(*) AS sessions FROM (SELECT date, SUM(total_value) AS day_turnover FROM public.dse_chart_eod WHERE board = 'PUBLIC' AND date BETWEEN '20261101' AND '20261130' GROUP BY date) d;

Q: mutual funds that traded on the latest day
SQL: SELECT e.symbol, e.close, e.ltp_changeper, e.total_value FROM public.dse_chart_eod e JOIN public.dse_md_symbols s ON s.symbol = e.symbol AND s.board = 'PUBLIC' WHERE e.board = 'PUBLIC' AND s.symbol_instr = 'MF' AND e.total_value > 0 AND e.date = (SELECT MAX(date) FROM public.dse_chart_eod WHERE board = 'PUBLIC') ORDER BY e.total_value DESC;""",
    },
}

_SQL_RULES = """\
You are a PostgreSQL expert for the Bangladesh stock market. Write ONE read-only SELECT query
(a WITH ... SELECT is allowed) that answers the user's question using ONLY the tables and columns listed.

RULES:
1. Output ONLY the SQL. No markdown, no code fences, no explanation.
2. Prefix tables with the public schema, e.g. public.basic_info.
3. Never use INSERT, UPDATE, DELETE, DROP, ALTER, CREATE, TRUNCATE, GRANT or any statement that changes data.
4. Only add LIMIT when the user asks for a number of rows ("top 5", "last 3 years") or when the question
   asks for "latest"/"recent" records. Results are capped at {max_rows} rows anyway.
5. Specific symbol mentioned -> WHERE symbol = 'SYMBOL' (UPPER CASE). No symbol mentioned -> do NOT invent one;
   query across all symbols.
6. Use ONLY columns that exist in the table you reference (check the schema). If data lives in two tables, JOIN on symbol.
7. Read the DATA NOTES carefully: many dates are stored as TEXT in specific formats.
8. Use readable column aliases. Order the most relevant/recent rows first.
9. Round computed ratios/averages with ROUND(x::numeric, 2).
10. If the question cannot be answered from these tables, or is not about financial/market data,
    output exactly: CANNOT_GENERATE"""


# Schema cache
_schema_cache: dict[str, dict] = {}


def get_schema_cached(datasource: str = "financial") -> dict:
    if datasource not in _schema_cache:
        cfg = DATASOURCES[datasource]
        try:
            _schema_cache[datasource] = get_db_schema(cfg["db"], tables=cfg["tables"])
        except Exception as exc:
            raise RuntimeError(f"Failed to fetch DB schema: {exc}") from exc
    return _schema_cache[datasource]


def get_allowed_tables(datasource: str = "financial") -> set[str]:
    return set(get_schema_cached(datasource).keys())


def _schema_text(schema: dict) -> str:
    """Compact 'table: col type, ...' lines (far fewer tokens than indented JSON)."""
    lines = []
    for table, cols in sorted(schema.items()):
        compact = ", ".join(c.replace(" (character varying)", " text").replace(" (double precision)", " float")
                            .replace(" (timestamp with time zone)", " timestamptz").replace(" (", " ").rstrip(")")
                            for c in cols if not c.startswith("id ("))
        lines.append(f"public.{table}: {compact}")
    return "\n".join(lines)


def _build_sql_prompt(user_message: str, datasource: str, schema: dict, today: str) -> str:
    cfg = DATASOURCES[datasource]
    return (
        f"{_SQL_RULES.format(max_rows=SQL_MAX_ROWS)}\n\n"
        f"DATABASE: {cfg['label']}\nTODAY: {today}\n\n"
        f"TABLES:\n{_schema_text(schema)}\n\n"
        f"DATA NOTES:\n{cfg['notes']}\n\n"
        f"EXAMPLES:\n{cfg['examples']}\n\n"
        f"Q: {user_message}\nSQL:"
    )


def _build_retry_prompt(user_message: str, datasource: str, schema: dict, today: str,
                        bad_sql: str, db_error: str) -> str:
    return (
        _build_sql_prompt(user_message, datasource, schema, today)[:-len("SQL:")]
        + f"\nYour previous SQL failed.\nPrevious SQL: {bad_sql}\nDatabase error: {db_error[:400]}\n"
        + "Write a corrected query. Output ONLY the SQL.\nSQL:"
    )


# SQL sanitizer / validator
_FORBIDDEN_PATTERN = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|TRUNCATE|ALTER|CREATE|GRANT|REVOKE|EXECUTE|EXEC|COPY|CALL|DO|"
    r"VACUUM|ANALYZE|REINDEX|CLUSTER|LISTEN|NOTIFY|LOCK|SET|RESET|DBLINK\w*|LO_\w+|PG_\w+|SET_CONFIG)\b",
    re.IGNORECASE,
)


def _extract_sql(raw: str) -> str:
    """Strip code fences / prose and keep the first statement only."""
    raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.DOTALL)
    fence = re.search(r"```(?:sql)?\s*(.*?)```", raw, flags=re.DOTALL | re.IGNORECASE)
    if fence:
        raw = fence.group(1)
    raw = raw.strip("` \n\r\t")
    m = re.search(r"\b(WITH|SELECT)\b", raw, re.IGNORECASE)
    if m and "CANNOT_GENERATE" not in raw.upper()[:40]:
        raw = raw[m.start():]
    if ";" in raw:
        raw = raw[: raw.index(";") + 1]
    return raw.strip()


_DATE_FORMATS = {
    "DDMMYYYY": r"^[0-9]{8}$", "YYYYMMDD": r"^[0-9]{8}$",
    "YYYY-MM-DD": r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$", "DD/MM/YYYY": r"^[0-9]{2}/[0-9]{2}/[0-9]{4}$",
}
_TO_DATE_RE = re.compile(r"\bTO_DATE\s*\(\s*([A-Za-z_][\w.]*)\s*,\s*'([^']+)'\s*\)", re.IGNORECASE)


def _harden_sql(sql: str) -> str:
    """
    Make LLM SQL robust to the data: text date columns hold '-' or '' until a date is set
    (e.g. dividend_corp_action.record_date), and TO_DATE('-', ...) aborts the whole query.
      TO_DATE(col, 'DDMMYYYY') -> TO_DATE(CASE WHEN col ~ '^[0-9]{8}$' THEN col END, 'DDMMYYYY')
      ... DESC                 -> ... DESC NULLS LAST   (rows without a date sort last)
    """
    def guard(m: re.Match) -> str:
        col, fmt = m.group(1), m.group(2)
        pattern = _DATE_FORMATS.get(fmt.upper())
        if not pattern:
            return m.group(0)
        return f"TO_DATE(CASE WHEN {col} ~ '{pattern}' THEN {col} END, '{fmt}')"

    sql = _TO_DATE_RE.sub(guard, sql)
    sql = re.sub(r"\bDESC\b(?!\s+NULLS)", "DESC NULLS LAST", sql, flags=re.IGNORECASE)
    return sql


def _strip_literals(sql: str) -> str:
    return re.sub(r"'(?:[^']|'')*'", "''", sql)


def _validate_sql(sql: str, datasource: str = "financial") -> tuple[bool, str]:
    if not sql or sql.upper().strip().rstrip(";") == "CANNOT_GENERATE":
        return False, "LLM indicated it cannot generate a query for this request."

    body = _strip_literals(sql)
    if not re.match(r"^\s*(SELECT|WITH)\b", body, re.IGNORECASE):
        return False, "Query must start with SELECT or WITH."
    if _FORBIDDEN_PATTERN.search(body):
        return False, "Query contains a forbidden keyword (mutating or system function)."
    if ";" in body.rstrip().rstrip(";"):
        return False, "Only a single statement is allowed."

    clean = re.sub(r"\b(EXTRACT|SUBSTRING|TRIM|OVERLAY|POSITION)\s*\([^)]*\)", "", body, flags=re.IGNORECASE)
    ctes = {c.lower() for c in re.findall(r"(?:\bWITH|,)\s*(?:RECURSIVE\s+)?(\w+)\s+AS\s*\(", clean, re.IGNORECASE)}
    allowed = get_allowed_tables(datasource) | ctes
    referenced = re.findall(r"\b(?:FROM|JOIN)\s+(?:public\.)?([A-Za-z_]\w*)", clean, re.IGNORECASE)
    referenced += re.findall(r"\bFROM\s+(?:public\.)?\w+\s+(?:AS\s+)?\w*\s*,\s*(?:public\.)?([A-Za-z_]\w*)",
                             clean, re.IGNORECASE)
    for table in referenced:
        if table.lower() in ("lateral", "unnest", "generate_series"):
            continue
        if table.lower() not in allowed:
            return False, f"Query references unknown or non-permitted table '{table}'."
    return True, ""


validate_sql = _validate_sql


# Execution
def execute_raw_sql(sql: str, datasource: str = "financial") -> tuple[list[dict], str | None]:
    """Execute a validated SELECT in a read-only transaction. Returns (rows, error)."""
    try:
        rows = run_query(DATASOURCES[datasource]["db"], sql.rstrip().rstrip(";"), max_rows=SQL_MAX_ROWS)
        return rows, None
    except Exception as exc:
        msg = str(exc).split("\n[SQL:")[0].strip()
        return [], f"Database error: {msg}"


class QueryResult:
    """Container returned by generate_and_execute."""

    __slots__ = ("sql", "rows", "error", "cannot_generate", "total_rows", "datasource", "truncated")

    def __init__(self, sql: str = "", rows: list[dict] | None = None, error: str | None = None,
                 cannot_generate: bool = False, total_rows: int = 0, datasource: str = "financial",
                 truncated: bool = False):
        self.sql = sql
        self.rows = rows or []
        self.error = error
        self.cannot_generate = cannot_generate
        self.total_rows = total_rows
        self.datasource = datasource
        self.truncated = truncated

    @property
    def ok(self) -> bool:
        return not self.error and not self.cannot_generate


async def generate_and_execute(
    user_message: str,
    status_callback: Callable[[str], Awaitable[None]] | None = None,
    datasource: str = "financial",
) -> QueryResult:
    """schema -> LLM SQL -> validate -> execute (one self-correcting retry on DB error)."""
    from app.market.data import bd_now

    try:
        schema = get_schema_cached(datasource)
    except RuntimeError as exc:
        return QueryResult(error=str(exc), datasource=datasource)

    today = bd_now().strftime("%Y-%m-%d (%A)")
    if status_callback:
        await status_callback("generating_sql")
    try:
        raw = await ask_llm(_build_sql_prompt(user_message, datasource, schema, today), temperature=0)
    except Exception as exc:
        return QueryResult(error=f"LLM request failed: {exc}", datasource=datasource)

    sql = _extract_sql(raw)
    if sql.upper().strip().rstrip(";") == "CANNOT_GENERATE" or not sql:
        return QueryResult(cannot_generate=True, datasource=datasource)

    sql = _harden_sql(sql)
    ok, reason = _validate_sql(sql, datasource)
    db_error = None
    rows: list[dict] = []
    if ok:
        print(f"[QueryGen:{datasource}] SQL:\n{sql}")
        if status_callback:
            await status_callback("executing_query")
        rows, db_error = execute_raw_sql(sql, datasource)
    else:
        db_error = reason

    if db_error:
        print(f"[QueryGen:{datasource}] attempt 1 failed: {db_error}\nSQL: {sql}\nRetrying...")
        if status_callback:
            await status_callback("generating_sql")
        try:
            raw_retry = await ask_llm(
                _build_retry_prompt(user_message, datasource, schema, today, sql, db_error), temperature=0)
        except Exception:
            return QueryResult(sql=sql, error=db_error, datasource=datasource)
        retry_sql = _extract_sql(raw_retry)
        if retry_sql.upper().strip().rstrip(";") == "CANNOT_GENERATE":
            return QueryResult(sql=sql, error=db_error, datasource=datasource)
        retry_sql = _harden_sql(retry_sql)
        ok2, reason2 = _validate_sql(retry_sql, datasource)
        if not ok2:
            return QueryResult(sql=retry_sql, error=reason2, datasource=datasource)
        print(f"[QueryGen:{datasource}] retry SQL:\n{retry_sql}")
        if status_callback:
            await status_callback("executing_query")
        rows, db_error2 = execute_raw_sql(retry_sql, datasource)
        if db_error2:
            return QueryResult(sql=retry_sql, error=db_error2, datasource=datasource)
        sql = retry_sql

    print(f"[QueryGen:{datasource}] {len(rows)} rows")
    return QueryResult(sql=sql, rows=rows, total_rows=len(rows), datasource=datasource,
                       truncated=len(rows) >= SQL_MAX_ROWS)
