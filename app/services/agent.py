#  finbot — Agent
#
#  1. Deterministic router (app/market/router.py) recognises market questions
#     (overview, movers, sectors, indices, quotes, history, intraday, compare, news, status).
#  2. Curated tools (app/market/tools.py) run verified SQL modelled on the OMS project and
#     compute every figure in Python. The data block is streamed to the user immediately.
#  3. The LLM only writes a short commentary from the pre-computed facts; numbers in the
#     commentary are checked against those facts.
#  4. Anything else (fundamentals, ad-hoc questions) falls back to LLM-generated SQL over a
#     curated schema (app/core/query_generator.py).

import asyncio
import json
import re
import time
import uuid
from collections import OrderedDict
from collections.abc import AsyncIterator

from app.core.config import LLM_NARRATE, NARRATE_MAX_TOKENS
from app.core.query_generator import generate_and_execute
from app.market import router
from app.market.colorize import colorize, StreamColorizer
from app.market.render import md_table
from app.market.tools import run_tool, ToolResult
from app.services.llm import ask_llm_stream
from app.services.report_store import save_report_data

# Conversation context (per browser session): last symbols discussed, for follow-ups
_SESSIONS: "OrderedDict[str, dict]" = OrderedDict()
_SESSION_TTL = 2 * 3600
_SESSION_MAX = 1000


def _get_context(session_id: str | None) -> dict:
    if not session_id:
        return {}
    ctx = _SESSIONS.get(session_id)
    if ctx and time.time() - ctx["ts"] < _SESSION_TTL:
        return ctx
    return {}


def _set_context(session_id: str | None, symbols: list[str]) -> None:
    if not session_id or not symbols:
        return
    _SESSIONS[session_id] = {"symbols": symbols, "ts": time.time()}
    _SESSIONS.move_to_end(session_id)
    while len(_SESSIONS) > _SESSION_MAX:
        _SESSIONS.popitem(last=False)


# Prompts
_NARRATE_SYSTEM = """\
You are finbot, a market analyst assistant for the Bangladesh stock market (DSE/CSE).
You receive VERIFIED FACTS computed directly from the exchange database. The user already sees the
data tables; your job is a short written analysis below them.

STRICT RULES:
- Use ONLY the facts provided. Copy numbers exactly as written in the facts (same rounding and units).
- Always keep the sign on changes exactly as in the facts, e.g. "GP +8.68%", "ABBANK -2.38%"
  (never "8.68% increase" without the + sign).
- Do NOT calculate new numbers, estimate, or bring in outside knowledge, news or prices.
- Do NOT compare numbers yourself to judge direction: use the descriptive fields provided
  (trend, rsi_zone, price_vs_averages, change signs) for any interpretation.
- If a fact is missing or "-", do not mention it or guess it.
- Do NOT speculate about causes or participants (news, block trades, investor sentiment, sector trends)
  and do not call a figure "significant", "high", "meaningful" or "strong" unless a fact says so.
- Never recommend buying, selling or holding. Describe; do not advise.
- Never mention databases, tables, columns, queries or where the data comes from.
- Indices (DSEX, DS30, DSES, CDSET, DSMEX, ATBX, CASPI, CSCX, CSE30, CSE50, CSI) are NOT tradable stocks:
  never list an index among gainers, losers or turnover leaders. Mention indices only as market direction.
- If the facts include a session note (partial session, data gap, excluded candles), mention it briefly.
- Format: 3 to 5 short bullet points ("- "), no headings, no tables. Maximum about 120 words.
- Currency is Bangladeshi Taka (Tk). Amounts written "Tk X cr" are crore (10 million). Amounts written
  "X taka" are plain taka: write them as "Tk X" and NEVER add "crore" to them."""

_RESPONSE_SYSTEM = """\
You are finbot, a financial data assistant for the Bangladesh stock market (DSE).
The user can already see the query result table. Write a short, accurate answer to their question.

RULES:
- Use ONLY the data provided. Copy numbers exactly; do not invent or estimate figures.
- Never recommend buying or selling.
- Never mention databases, tables, columns, SQL or where the data comes from.
- If the data is a large set, summarise counts, ranges and the most notable records.
- Keep it to a few sentences or up to 5 bullets. Format numbers with thousands separators.
- Dividend cash/stock values are percent of face value (Tk 10): cash 215 = 215% = Tk 21.50 per share."""

_WELCOME = """\
Hi! I'm **finbot**, your Bangladesh stock market assistant. I answer from the OMS market databases. Try:

- **Market:** "market overview", "how was the market yesterday", "sector performance"
- **Movers:** "top 10 gainers", "biggest losers in banks", "turnover leaders", "stocks near 52-week high"
- **Indices:** "DSEX trend last 3 months", "DS30"
- **A stock:** "GP", "SQURPHARMA 6 month performance", "BATBC intraday", "compare GP and ROBI"
- **News & status:** "latest news on BEXIMCO", "is the market open?"
- **Fundamentals:** "EPS of GP last 4 quarters", "dividend history of BATBC", "GP shareholding", "top foreign holding stocks", "companies with P/E below 10"

Add "report" or "download" to any question to export the data as PDF/CSV."""

_GREETING = re.compile(
    r"^\s*(hi|hello|hey|salam|assalamu ?alaikum|good (morning|afternoon|evening)|help|"
    r"what can you do|who are you|how to use|menu|start)\b[\s!.?]*$", re.I)


# Number verification for LLM commentary
_NUM_RE = re.compile(r"(?<![A-Za-z0-9])[-+]?\d[\d,]*(?:\.\d+)?")
_LABEL_AFTER = re.compile(r"\s*-?\s*(day|days|week|weeks|month|months|year|years|session|sessions|"
                          r"period|d\b|w\b|m\b|y\b)", re.I)
_LABEL_BEFORE = re.compile(r"(sma|ema|rsi|ma|top|last|past|q)\s*\(?\s*$", re.I)


def _numbers_in(text: str) -> list[float]:
    out = []
    for m in _NUM_RE.findall(text):
        try:
            out.append(float(m.replace(",", "")))
        except ValueError:
            pass
    return out


def _unsupported_numbers(answer: str, facts_text: str, scales: tuple[float, ...] = (1.0,)) -> list[str]:
    """Numbers in the LLM text that cannot be traced to the facts (small ints, years ignored)."""
    known = [abs(v) * s for v in _numbers_in(facts_text) for s in scales]
    bad = []
    # Unit check: a figure written as crore in the answer must be a crore figure in the facts
    crore_facts = [float(x.replace(",", "")) for x in re.findall(r"(\d[\d,]*(?:\.\d+)?)\s*cr\b", facts_text)]
    for m in re.finditer(r"(\d[\d,]*(?:\.\d+)?)\s*(?:crore|cr)\b", answer, re.I):
        v = float(m.group(1).replace(",", ""))
        if not any(abs(v - k) <= max(0.011, k * 0.005) for k in crore_facts):
            bad.append(m.group(0))
    for m in _NUM_RE.finditer(answer):
        raw = m.group()
        # "50-day moving average", "200 sessions", "SMA 200" are labels, not data values
        if _LABEL_AFTER.match(answer, m.end()) or _LABEL_BEFORE.search(answer[:m.start()]):
            continue
        try:
            v = abs(float(raw.replace(",", "")))
        except ValueError:
            continue
        if v <= 31 and float(v).is_integer():
            continue  # counts, ranks, days
        if 1990 <= v <= 2100 and float(v).is_integer():
            continue  # years
        if not any(abs(v - k) <= max(0.011, abs(k) * 0.005) for k in known):
            bad.append(raw)
    return bad


def _compact(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str, separators=(",", ":"))


_SMALL_TK = re.compile(r"Tk (\d[\d,]*)(?![\d,.]*\s*cr\b)")


async def _stream_commentary(question: str, facts: dict, guidance: str) -> AsyncIterator[str]:
    # "Tk 6,370" -> "6,370 taka" so the model cannot mistake small amounts for crore figures
    facts_text = _SMALL_TK.sub(r"\1 taka", _compact(facts))
    prompt = (f"USER QUESTION: {question}\n\nVERIFIED FACTS (JSON):\n{facts_text}\n\n"
              f"{('FOCUS: ' + guidance) if guidance else ''}\n\nWrite the analysis now.")
    text = ""
    async for chunk in ask_llm_stream(prompt, system=_NARRATE_SYSTEM, max_tokens=NARRATE_MAX_TOKENS):
        text += chunk
        yield chunk
    bad = _unsupported_numbers(text, facts_text)
    if len(bad) >= 2 or any("cr" in b.lower() for b in bad):
        yield ("\n\n> ⚠️ Some figures in this commentary ("
               + ", ".join(bad[:4]) + ") could not be matched to the data. Rely on the tables above.")


def _tk(text: str) -> str:
    """'21,500 taka' (how small amounts are given to the model) -> 'Tk 21,500' for display."""
    return re.sub(r"\b(?:Tk\.?\s*)?(\d[\d,]*(?:\.\d+)?)\s+taka\b", r"Tk \1", text, flags=re.I)


class CommentaryGuard:
    """
    Checks the model's commentary line by line against the verified facts before it is sent.
    Small models sometimes mix lists (a loser named under "Top gainers") or over-generalise
    ("all indices gained" when some were flat). Such lines are corrected or dropped.
    """

    _GAIN_LINE = re.compile(r"gainer|top gain|advancer|biggest ris|rose the most|best perform", re.I)
    _LOSS_LINE = re.compile(r"loser|decliner|biggest (fall|drop)|fell the most|worst perform", re.I)
    _SIGNED = re.compile(r"(?<![\w.])([+\-−])\d[\d,]*(?:\.\d+)?%?")
    _ALL_IDX = re.compile(r"\ball (the )?(major )?ind(ices|exes)\b", re.I)

    def __init__(self, facts: dict):
        self.buf = ""
        self.gainers = self._symbols(facts.get("top_gainers"))
        self.losers = self._symbols(facts.get("top_losers"))
        items = facts.get("items") or []
        if facts.get("list") == "Top gainers":
            self.gainers |= {i.get("symbol") for i in items if isinstance(i, dict)}
        if facts.get("list") == "Top losers":
            self.losers |= {i.get("symbol") for i in items if isinstance(i, dict)}
        self.index_summary = facts.get("index_summary")
        self.gainers_text = ", ".join(facts.get("top_gainers") or [])
        self.losers_text = ", ".join(facts.get("top_losers") or [])
        try:
            from app.market.symbols import registry
            self.known = set(registry("DSE").symbols)
            # Indices are not tradable in Bangladesh: never valid in a gainers/losers line.
            self.indices = set(registry("DSE").indices) | set(registry("CSE").indices)
        except Exception:
            self.known = set()
            self.indices = {"DSEX", "DS30", "DSES", "CDSET", "DSMEX", "ATBX", "CASPI", "CSCX", "CSE30", "CSE50", "CSI"}

    @staticmethod
    def _symbols(entries) -> set[str]:
        out = set()
        for e in entries or []:
            if isinstance(e, str) and e.split():
                out.add(e.split()[0])
        return out

    def _named(self, line: str) -> set[str]:
        """Stock symbols, index names, and any CAPS name directly followed by a signed figure."""
        tokens = set(re.findall(r"\b[A-Z][A-Z0-9&\-]{1,14}\b", line))
        named = {t for t in tokens if t in self.known or t in self.indices}
        named |= set(re.findall(r"\b([A-Z][A-Z0-9&\-]{1,14})\s*\(?\s*[+\-−]\d", line))
        return named

    def check(self, line: str) -> str | None:
        stripped = line.strip()
        if not stripped:
            return line
        signs = [m.group(1) for m in self._SIGNED.finditer(line)]
        named = self._named(line)
        is_gain, is_loss = bool(self._GAIN_LINE.search(line)), bool(self._LOSS_LINE.search(line))
        if is_gain and not is_loss:
            if any(s in "-−" for s in signs) or (self.gainers and named - self.gainers):
                print(f"[Guard] corrected gainers line: {stripped}")
                return f"- **Top gainers**: {self.gainers_text}\n" if self.gainers_text else None
        if is_loss and not is_gain:
            if "+" in signs or (self.losers and named - self.losers):
                print(f"[Guard] corrected losers line: {stripped}")
                return f"- **Top losers**: {self.losers_text}\n" if self.losers_text else None
        if re.search(r"turnover lead|volume lead|most traded|most active|top turnover", line, re.I) and \
                named & self.indices:
            print(f"[Guard] dropped leaders line naming an index: {stripped}")
            return None
        if self.index_summary and self._ALL_IDX.search(line):
            claims_up = re.search(r"gain|up\b|rose|rising|positive|higher|advanc", line, re.I)
            claims_down = re.search(r"los|down\b|fell|falling|negative|lower|declin", line, re.I)
            summary = self.index_summary.lower()
            if (claims_up and ("unchanged:" in summary or "down:" in summary)) or \
                    (claims_down and ("unchanged:" in summary or "up:" in summary)):
                print(f"[Guard] corrected index line: {stripped}")
                return f"- **Indices**: {self.index_summary}\n"
        return self._plain(line)

    # The model keeps adding judgement the data cannot support ("significant turnover of Tk 41",
    # "might have been block trades"): drop speculative sentences and trailing interpretive clauses.
    _SPECULATIVE = re.compile(
        r"\b(might|may|could|possibly|perhaps|likely)\b|investor (sentiment|interest|confidence)|market interest|"
        r"block trade|news event|potential (market )?trend|sign of|\bbullish\b|\bbearish\b|\bmomentum\b", re.I)
    _CLAUSE = re.compile(
        r",?\s*(?:indicating|suggesting|showcasing|reflecting|signall?ing|highlighting|demonstrating|"
        r"which (?:indicates|suggests|shows|reflects))\b[^.\n]*", re.I)
    _PUFF = re.compile(r"\b(?:significant|substantial|strong|notable|meaningful|impressive|robust|"
                       r"remarkable|considerable)\s+", re.I)

    def _plain(self, line: str) -> str | None:
        end = "\n" if line.endswith("\n") else ""
        body = line.rstrip("\n")
        if body.lstrip().startswith(">"):
            return line  # our own notes and warnings
        m = re.match(r"(\s*[-*]\s+(?:\*\*[^*]+\*\*:?\s*)?)(.*)", body)
        head, text = (m.group(1), m.group(2)) if m else ("", body)
        text = self._CLAUSE.sub("", text)
        sentences = re.split(r"(?<=[.!?])\s+", text)
        text = " ".join(s for s in sentences if not self._SPECULATIVE.search(s))
        text = self._PUFF.sub("", text)
        text = re.sub(r"\s+([.,;:])", r"\1", text).strip()
        if len(re.sub(r"[\W_]", "", text)) < 3:
            if text != body.strip():
                print(f"[Guard] dropped speculative line: {body.strip()}")
            return None if line.strip() else line
        if text and text[0].islower() and ("**" not in head or head.rstrip().endswith(":")):
            text = text[0].upper() + text[1:]
        return head + text + end

    def feed(self, chunk: str) -> list[str]:
        self.buf += chunk
        lines = []
        while "\n" in self.buf:
            line, self.buf = self.buf.split("\n", 1)
            checked = self.check(line + "\n")
            if checked is not None:
                lines.append(checked)
        return lines

    def flush(self) -> list[str]:
        rest, self.buf = self.buf, ""
        if not rest:
            return []
        checked = self.check(rest)
        return [checked] if checked is not None else []


# Fallback (LLM-written SQL) helpers
def _rows_table(rows: list[dict], max_rows: int = 25, max_cols: int = 10) -> str:
    if not rows:
        return ""
    cols = list(rows[0].keys())[:max_cols]

    def cell(v):
        if isinstance(v, float):
            return f"{v:,.2f}"
        if isinstance(v, int) and not isinstance(v, bool):
            return f"{v:,}"
        s = "" if v is None else str(v)
        return s if len(s) <= 80 else s[:77] + "…"

    table = md_table(cols, [[cell(r.get(c)) for c in cols] for r in rows[:max_rows]])
    more = f"\n\n_Showing {max_rows} of {len(rows)} rows. Ask for a report to download all._" if len(rows) > max_rows else ""
    return table + more


def _rows_for_llm(rows: list[dict]) -> str:
    if len(rows) <= 60:
        return _compact(rows)
    numeric = [k for k, v in rows[0].items() if isinstance(v, (int, float)) and k != "id"]
    stats = {}
    for k in numeric:
        vals = [r[k] for r in rows if isinstance(r.get(k), (int, float))]
        if vals:
            stats[k] = {"min": round(min(vals), 2), "max": round(max(vals), 2),
                        "avg": round(sum(vals) / len(vals), 2), "count": len(vals)}
    return _compact({"total_rows": len(rows), "column_stats": stats,
                     "first_rows": rows[:30], "last_rows": rows[-10:]})


_MARKET_HINT = re.compile(
    r"\b(price|close|closing|open|ltp|turnover|volume|trade|traded|trades|gains?|gainers?|loo?sers?|"
    r"decliners?|advancers?|index|dsex|ds30|board|session|chart|candle|market|movers?|circuit|news|ycp)\b", re.I)


def _choose_datasource(message: str) -> str:
    if router.is_fundamental_question(message.lower()):
        return "financial"
    if re.search(r"\bp/?e\b|\bnav\b|market cap|sector of|profile", message, re.I):
        return "financial"
    return "market" if _MARKET_HINT.search(message) else "financial"


def _detect_report_topic(sql: str) -> str:
    s = sql.lower()
    for key, label in (("financial_annual", "annual_financials"), ("financial_quarterly", "quarterly_financials"),
                       ("dividend_history", "dividend_history"), ("dividend_corp_action", "dividend_declarations"),
                       ("corporate_event", "corporate_events"), ("directors_share_holding", "shareholding"),
                       ("basic_info", "fundamentals"), ("chart_eod", "price_history"), ("md_ltp", "live_prices"),
                       ("index", "index_data"), ("news", "news")):
        if key in s:
            return label
    return "financial_report"


# Report intent
_REPORT_KEYWORDS = ("report", "export", "download", "pdf", "csv", "excel")


def _wants_report(message: str) -> bool:
    lower = message.lower()
    return any(re.search(rf"\b{kw}\b", lower) for kw in _REPORT_KEYWORDS)


def _strip_report_words(message: str) -> str:
    return re.sub(r"\b(create|make|generate|give me|download|export|as|a|an|in)?\s*\b(report|pdf|csv|excel|file)\b",
                  " ", message, flags=re.I).strip()


# Main streaming entry point
async def run_agent_stream(user_message: str, session_id: str | None = None) -> AsyncIterator[dict]:
    """Yields SSE events: status | chunk | response."""
    yield {"type": "status", "status": "thinking"}
    message = user_message.strip()
    wants_report = _wants_report(message)
    query_text = _strip_report_words(message) if wants_report else message

    if _GREETING.match(message):
        yield {"type": "chunk", "content": _WELCOME}
        yield {"type": "response", "response_type": "text"}
        yield {"type": "status", "status": "completed"}
        return

    ctx = _get_context(session_id)
    yield {"type": "status", "status": "extracting_symbol"}
    try:
        intent = await asyncio.to_thread(router.route, query_text, ctx.get("symbols"))
    except Exception as exc:  # symbol registry unavailable (market DB down) -> fallback path
        print(f"[Agent] router error: {exc}")
        intent = None

    if wants_report and intent is None and len(query_text.split()) <= 1:
        yield {"type": "response", "response_type": "text",
               "content": "Sure! What should the report contain? For example: \"GP 1 year price history report\", "
                          "\"top gainers report\" or \"dividend history of BATBC as PDF\"."}
        yield {"type": "status", "status": "completed"}
        return

    # Path A: curated market tool
    if intent is not None:
        yield {"type": "status", "status": "fetching_data"}
        try:
            result: ToolResult = await asyncio.to_thread(run_tool, intent)
        except Exception as exc:
            print(f"[Agent] tool '{intent.name}' failed: {exc}")
            result = None

        if result is not None:
            yield {"type": "chunk", "content": colorize(result.markdown)}
            if result.narrate and LLM_NARRATE and result.facts:
                yield {"type": "status", "status": "analyzing"}
                yield {"type": "chunk", "content": "\n\n**Analysis**\n\n"}
                guard = CommentaryGuard(result.facts)  # line-level fact check before sending
                try:
                    async for chunk in _stream_commentary(query_text, result.facts, result.guidance):
                        for line in guard.feed(chunk):
                            yield {"type": "chunk", "content": colorize(_tk(line))}
                    for line in guard.flush():
                        yield {"type": "chunk", "content": colorize(_tk(line))}
                except Exception as exc:
                    print(f"[Agent] commentary LLM error: {exc}")
                    yield {"type": "chunk", "content": "_AI commentary is unavailable right now; "
                                                       "the figures above are complete._"}
            _set_context(session_id, result.symbols)
            report_id = None
            if result.rows:
                report_id = uuid.uuid4().hex[:12]
                save_report_data(report_id, result.rows, symbol=result.symbol, data_type=result.data_type)
            yield {"type": "response",
                   "response_type": "ask_format" if (wants_report and report_id) else "text",
                   "symbol": result.symbol, "data_type": result.data_type, "report_id": report_id,
                   "total_rows": len(result.rows)}
            yield {"type": "status", "status": "completed"}
            return
        # tool crashed -> fall through to the SQL generator

    # Path B: LLM-generated SQL over a curated schema
    datasource = _choose_datasource(query_text)
    status_queue: asyncio.Queue[str] = asyncio.Queue()

    async def status_callback(status: str) -> None:
        await status_queue.put(status)

    task = asyncio.create_task(generate_and_execute(query_text, status_callback, datasource=datasource))
    while not task.done() or not status_queue.empty():
        try:
            status = await asyncio.wait_for(status_queue.get(), timeout=0.1)
            yield {"type": "status", "status": status}
        except asyncio.TimeoutError:
            continue
    result = await task

    if result.cannot_generate:
        yield {"type": "chunk", "content": (
            "I can only answer questions using the market and company data in the OMS databases, "
            "and I couldn't map this question to that data.\n\n" + _WELCOME)}
        yield {"type": "response", "response_type": "text"}
        yield {"type": "status", "status": "completed"}
        return

    if result.error:
        print(f"[Agent] SQL path failed for {query_text!r}: {result.error}\nSQL: {result.sql}")
        # Details (SQL, tables, DB errors) stay in the server log only.
        msg = ("⚠️ I couldn't find an answer to that question. Please rephrase it or name the stock "
               "symbol and the data you need (for example: \"EPS of GP last 4 quarters\").")
        yield {"type": "response", "response_type": "error", "content": msg}
        yield {"type": "status", "status": "completed"}
        return

    if not result.rows:
        yield {"type": "response", "response_type": "text", "total_rows": 0,
               "content": "No records were found for your query. Please check the symbol or the date range."}
        yield {"type": "status", "status": "completed"}
        return

    yield {"type": "chunk", "content": colorize(_rows_table(result.rows)) + "\n\n"}
    if result.truncated:
        yield {"type": "chunk", "content": f"> ℹ️ Result capped at {result.total_rows} rows.\n\n"}

    if LLM_NARRATE:
        yield {"type": "status", "status": "analyzing"}
        data_text = _rows_for_llm(result.rows)
        prompt = (f"USER QUESTION: {query_text}\n\nQUERY RESULT ({len(result.rows)} rows, JSON):\n{data_text}\n\n"
                  "Answer the question using only this data.")
        painter = StreamColorizer()
        try:
            text = ""
            async for chunk in ask_llm_stream(prompt, system=_RESPONSE_SYSTEM, max_tokens=NARRATE_MAX_TOKENS):
                text += chunk
                out = painter.feed(chunk)
                if out:
                    yield {"type": "chunk", "content": out}
            tail = painter.flush()
            if tail:
                yield {"type": "chunk", "content": tail}
            # x0.1: dividend % of the Tk 10 face value -> Tk per share (allowed by the prompt)
            if len(_unsupported_numbers(text, data_text, scales=(1.0, 0.1))) >= 2:
                yield {"type": "chunk", "content": "\n\n> ⚠️ Some figures above could not be matched to the "
                                                   "query result. Rely on the table."}
        except Exception as exc:
            print(f"[Agent] summary LLM error: {exc}")
            yield {"type": "chunk", "content": "_AI summary is unavailable right now._"}

    symbols_in_rows = {r.get("symbol") for r in result.rows if r.get("symbol")}
    final_symbol = next(iter(symbols_in_rows)) if len(symbols_in_rows) == 1 else "ALL"
    if len(symbols_in_rows) == 1:
        _set_context(session_id, [final_symbol])
    report_id = uuid.uuid4().hex[:12]
    data_type = _detect_report_topic(result.sql)
    save_report_data(report_id, result.rows, symbol=final_symbol, data_type=data_type, sql=result.sql)
    yield {"type": "response", "response_type": "ask_format" if wants_report else "text",
           "symbol": final_symbol, "data_type": data_type, "report_id": report_id,
           "total_rows": len(result.rows)}
    yield {"type": "status", "status": "completed"}


async def run_agent(user_message: str, session_id: str | None = None) -> dict:
    """Non-streaming variant: collects the stream into one response dict."""
    content, final = "", {}
    async for event in run_agent_stream(user_message, session_id):
        if event["type"] == "chunk":
            content += event.get("content", "")
        elif event["type"] == "response":
            final = event
    if final.get("content"):
        content = (content + "\n\n" + final["content"]).strip()
    return {
        "type": final.get("response_type", "text"),
        "content": content,
        "symbol": final.get("symbol"),
        "data_type": final.get("data_type"),
        "report_id": final.get("report_id"),
        "total_rows": final.get("total_rows"),
    }
