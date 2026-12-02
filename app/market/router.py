# finbot — Deterministic intent router
#
# Maps a user message to a curated market tool without calling the LLM.
# Deterministic routing is faster on a CPU-hosted model and never picks the wrong table.
# Anything not matched here falls back to LLM-generated SQL.

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from app.core.config import DEFAULT_EXCHANGE
from app.market import symbols as sym
from app.market.data import bd_now


@dataclass
class Intent:
    name: str                       # overview | movers | near_52w | sector | index | quote | history
                                    # | intraday | compare | news | status
    exchange: str = DEFAULT_EXCHANGE
    symbols: list[str] = field(default_factory=list)
    kind: str | None = None         # movers: gainers|losers|turnover|volume|trades ; near_52w: high|low
    index: str | None = None
    sector: str | None = None
    category: str | None = None
    n: int = 10
    days: int | None = None
    date: str | None = None         # 'today' | 'prev' | 'YYYYMMDD'
    start: str | None = None        # period_stats / period_movers: YYYYMMDD range
    end: str | None = None
    period_label: str | None = None
    used_context: bool = False
    corrections: dict = field(default_factory=dict)  # typed code -> listed symbol


SHAREHOLDING_RE = (r"share ?holding|shareholder|holding (pattern|structure|composition|percent)|ownership|"
                   r"who owns|\bsponsors?\b|\bdirectors?\b|\bgovt\b|government (share|holding)|"
                   r"institut\w* (share|holding|investor|ownership)|foreign (share|holding|investor|ownership)|"
                   r"public (share|holding)|\bholdings?\b")
HOLDER_KINDS = (("foreign", r"foreign"), ("institute", r"institut"), ("sponsor", r"sponsor|director"),
                ("govt", r"govt|government"), ("public", r"public"))


def _has(text: str, *patterns: str) -> bool:
    return any(re.search(p, text) for p in patterns)


FUNDAMENTAL_PATTERNS = (
    r"\beps\b", r"earning", r"dividend", r"\brevenue", r"\bprofit", r"net income", r"\broe\b",
    r"\broa\b", r"\bagm\b", r"record date", r"balance sheet", r"cash ?flow", r"share ?holding",
    r"\bdirector", r"\bsponsor", r"financial statement", r"\bresult", r"book value", r"\bbvps\b",
    r"\bdebt\b", r"\bloan", r"\breserve", r"paid[ -]?up", r"authori[sz]ed capital", r"\bprofile\b",
    r"\baddress\b", r"\bcontact\b", r"\bwebsite\b", r"\bemail\b", r"\binsider", r"\bbonus\b",
    r"\bright share", r"\brights\b", r"\byield\b", r"\bemployee", r"\bsecretary", r"\bnocfps\b",
    r"\bassets?\b", r"\bliabilit", r"\bequity\b", r"\bebit\b", r"gross profit", r"operating income",
    r"\bquarter(ly)? (eps|result|report)", r"\bannual (eps|result|report)", r"free ?float",
    r"retail|institution(al)? (buy|sell|investor)|foreign (buy|sell|investor)",
)
SCREEN_PATTERNS = (r"\bp/?e\b", r"\bpe ratio", r"price.to.earning", r"\bnav\b", r"market cap")

DEPTH_PATTERNS = (r"market ?depth", r"\bdepth\b", r"order ?book", r"\bbuy ?(and|/|&) ?sell (pressure|queue|orders)",
                  r"\bpending orders\b", r"\bqueue\b", r"\bbuyers? (and|vs) sellers?\b", r"all (price )?levels")
ARBITRAGE_PATTERNS = (r"arbitrage", r"\barb\b", r"price (gap|difference) between (dse|cse)",
                      r"(dse|cse) (vs|versus|and) (dse|cse) (price|gap|difference)", r"cross[- ]?exchange")
BBO_PATTERNS = (r"\bbbo\b", r"best bid", r"best ask", r"best offer", r"\bbid\b.*\bask\b", r"\bbid ?/ ?ask\b",
                r"\bspreads?\b", r"\bbid and offer\b", r"\bquote\b.*\b(bid|ask)\b")
NEWS_PATTERNS = (r"\bnews\b", r"announcement", r"disclosure", r"\bnotice", r"price sensitive", r"\bpsi\b")
STATUS_PATTERNS = (r"market (open|closed|status|session)", r"is (the )?market (open|closed|running)",
                   r"session status", r"trading status", r"\bmarket hours?\b",
                   r"\bis (the )?(dse|cse) (open|closed|running|trading)\b", r"\b(dse|cse) (is )?(open|closed)\b",
                   r"\bis trading (open|on|going on)\b", r"\b(open|closed) (now|today)\?*$")
INTRADAY_PATTERNS = (r"intra ?day", r"\bminute", r"\btick", r"today'?s (chart|movement|trading|price action)",
                     r"\bhourly\b", r"during (the )?(day|session)")
HISTORY_PATTERNS = (r"histor", r"\btrend", r"performance", r"\breturns?\b", r"\blast \d+", r"\bpast\b",
                    r"\b\d+ ?(d|day|days|w|wk|week|weeks|m|mo|month|months|y|yr|year|years)\b",
                    r"\bsince\b", r"52[ -]?w", r"\bweekly\b", r"\bmonthly\b", r"\byearly\b",
                    r"technical", r"\brsi\b", r"moving average", r"\bsma\b", r"volatil", r"drawdown",
                    r"\bchart\b", r"this (week|month|year)", r"\bytd\b", r"year to date", r"\bmomentum\b")
COMPARE_PATTERNS = (r"compar", r"\bvs\.?\b", r"\bversus\b", r"\bbetter\b", r"\bdifference between\b")
OVERVIEW_PATTERNS = (r"\bmarket\b", r"overview", r"summary", r"\bbreadth\b", r"advance", r"decline",
                     r"how (is|was|did) (the )?(market|dse|cse|today)", r"\btoday(?:'?s)?\b", r"\bupdate\b",
                     r"\bsentiment\b", r"what happened", r"\bwrap\b", r"\bsnapshot\b")

AGGREGATE_RE = r"\b(average|avg|mean|median|total|sum|cumulative|how many|number of|count)\b"

MOVER_KINDS = (
    ("gainers", (r"gainer", r"top gain", r"\bgain(ed|ing)? (the )?most", r"(biggest|highest|top|most) (gain|rise|increase)",
                 r"\bup the most\b", r"\bwinners?\b", r"\bgaining (stocks|shares|companies)\b", r"\brising\b")),
    ("losers", (r"loser", r"decliner", r"\blos(t|ing) (the )?most", r"(biggest|highest|top|most) (loss|fall|drop|decline)",
                r"\bdown the most\b", r"\blosing (stocks|shares|companies)\b", r"\bfall(en|ing)?\b", r"\bdropp?(ed|ing)?\b")),
    ("turnover", (r"turnover leader", r"top turnover", r"(highest|most|top|biggest) (turnover|value)",
                  r"\bturnover\b", r"\bvalue traded\b", r"most traded")),
    ("volume", (r"(highest|most|top|biggest) volume", r"\bvolume leader", r"\bvolume\b")),
    ("trades", (r"(highest|most|top) (number of )?trades", r"most active", r"\btrades\b")),
)


def parse_days(text: str) -> int | None:
    t = text.lower()
    if re.search(r"52[ -]?w(ee)?k", t):
        return 365
    if re.search(r"\bytd\b|year to date|this year", t):
        now = bd_now()
        return max((now - now.replace(month=1, day=1)).days, 7)
    if re.search(r"this month", t):
        return max(bd_now().day, 7)
    if re.search(r"this week", t):
        return 7
    m = re.search(r"(\d+)\s*(d|day|days|w|wk|wks|week|weeks|m|mo|mon|month|months|y|yr|yrs|year|years)\b", t)
    if m:
        n, unit = int(m.group(1)), m.group(2)
        mult = 1 if unit.startswith("d") else 7 if unit.startswith("w") else 365 if unit.startswith("y") else 30
        return min(max(n * mult, 1), 365 * 20)
    for word, d in (("week", 7), ("month", 30), ("quarter", 91), ("year", 365)):
        if re.search(rf"\b(last|past|previous|one|a)\s+{word}\b", t):
            return d
    if re.search(r"\bweekly\b", t):
        return 7
    if re.search(r"\bmonthly\b", t):
        return 30
    if re.search(r"\byearly\b|\bannual\b", t):
        return 365
    return None


def parse_top_n(text: str, default: int = 10) -> int:
    m = re.search(r"\btop\s+(\d{1,3})\b", text, re.I) or \
        re.search(r"\b(\d{1,3})\s+(?:top\s+)?(?:gainers?|losers?|stocks?|companies|symbols?|shares?|scrips?|decliners?)\b", text, re.I)
    if m:
        return min(max(int(m.group(1)), 1), 50)
    return default


def _valid(y: int, m: int, d: int) -> str | None:
    try:
        return datetime(y, m, d).strftime("%Y%m%d")
    except ValueError:
        return None


def find_dates(text: str) -> list[str]:
    """All explicit calendar dates in the text, as YYYYMMDD, in order of appearance."""
    t = text.lower()
    found: list[tuple[int, str]] = []
    for m in re.finditer(r"\b(20\d{2})[-/.](\d{1,2})[-/.](\d{1,2})\b", t):
        v = _valid(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        if v:
            found.append((m.start(), v))
    for m in re.finditer(r"\b(\d{1,2})[-/.](\d{1,2})[-/.](20\d{2})\b", t):
        v = _valid(int(m.group(3)), int(m.group(2)), int(m.group(1)))
        if v:
            found.append((m.start(), v))
    for m in re.finditer(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+([a-z]{3,9})\.?,?\s+(20\d{2})\b", t):
        mon = _MONTHS.get(m.group(2)[:3])
        v = mon and _valid(int(m.group(3)), mon, int(m.group(1)))
        if v:
            found.append((m.start(), v))
    for m in re.finditer(r"\b([a-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(20\d{2})\b", t):
        mon = _MONTHS.get(m.group(1)[:3])
        v = mon and _valid(int(m.group(3)), mon, int(m.group(2)))
        if v:
            found.append((m.start(), v))
    return [v for _, v in sorted(found)]


_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


def _month_range(year: int, month: int) -> tuple[str, str]:
    first = datetime(year, month, 1)
    nxt = datetime(year + (month == 12), month % 12 + 1, 1)
    return first.strftime("%Y%m%d"), (nxt - timedelta(days=1)).strftime("%Y%m%d")


def parse_period(text: str) -> tuple[str, str, str] | None:
    """A date range mentioned in the text -> (start, end, label), or None."""
    t = text.lower()
    now = bd_now().replace(tzinfo=None)
    today = now.strftime("%Y%m%d")

    dates = find_dates(t)
    if len(dates) >= 2:
        a, b = sorted(dates[:2])
        return a, b, f"{a[:4]}-{a[4:6]}-{a[6:]} to {b[:4]}-{b[4:6]}-{b[6:]}"

    if re.search(r"\b(last|previous|prior) month\b", t):
        first_this = now.replace(day=1)
        prev = first_this - timedelta(days=1)
        s, e = _month_range(prev.year, prev.month)
        return s, e, prev.strftime("%B %Y")
    if re.search(r"\bthis month\b|\bmonth to date\b|\bmtd\b", t):
        return now.replace(day=1).strftime("%Y%m%d"), today, "month to date"

    month_re = (r"\b(january|february|march|april|june|july|august|september|october|november|december|"
                r"jan|feb|mar|apr|jun|jul|aug|sept?|oct|nov|dec)\b\.?(?:\s*,?\s*(20\d{2}))?"
                r"|\b(?:in|of|during|for)\s+(may)\b(?:\s*,?\s*(20\d{2}))?|\b(may)\s+(20\d{2})\b")
    m = re.search(month_re, t)
    if m:
        name = next(g for g in (m.group(1), m.group(3), m.group(5)) if g)
        year_s = m.group(2) or m.group(4) or m.group(6)
        month = _MONTHS[name[:3]]
        year = int(year_s) if year_s else (now.year if month <= now.month else now.year - 1)
        s, e = _month_range(year, month)
        return s, min(e, today), f"{datetime(year, month, 1):%B %Y}"

    if re.search(r"\bytd\b|year to date|this year", t):
        return f"{now.year}0101", today, f"{now.year} year to date"
    m = re.search(r"\b(?:in|for|during|of|year)\s+(20\d{2})\b", t)
    if m:
        y = int(m.group(1))
        return f"{y}0101", min(f"{y}1231", today), str(y)

    days = parse_days(t)
    if days and not re.search(r"52[ -]?w", t):
        start = (now - timedelta(days=days)).strftime("%Y%m%d")
        return start, today, f"last {days} days"
    return None


def parse_date(text: str) -> str | None:
    t = text.lower()
    dates = find_dates(t)
    if len(dates) == 1:
        return dates[0]
    if re.search(r"\byesterday\b|previous (session|trading day|day)|last (session|trading day)", t):
        return "prev"
    if re.search(r"\btoday(?:'?s)?\b|\bnow\b|\blive\b|\bcurrent(ly)?\b|right now|so far", t):
        return "today"
    return None


def parse_category(text: str) -> str | None:
    m = re.search(r"\b([abgnz])[ -](?:category|cat|group)\b|\b(?:category|group)[ -]([abgnz])\b", text, re.I)
    if m:
        return (m.group(1) or m.group(2)).upper()
    return None


def parse_exchange(text: str) -> str:
    if re.search(r"\bcse\b|chittagong|chattogram|caspi|cscx", text, re.I):
        return "CSE"
    return DEFAULT_EXCHANGE


FOLLOW_UP = re.compile(r"\b(it|its|it's|this|that|same|them|their|these|those|the stock|the company|the share)\b", re.I)


def is_fundamental_question(text: str) -> bool:
    return _has(text.lower(), *FUNDAMENTAL_PATTERNS)


# Common misspellings, fixed before any pattern runs ("top looser" -> "top loser").
_SPELLING = (
    (r"\bloo?s+ers?\b", lambda m: "losers" if m.group().endswith("s") else "loser"),
    (r"\bloosing\b", "losing"),
    (r"\bgain+[ae]rs?\b|\bgainers?s\b|\bgaine?rs?\b", "gainers"),
    (r"\bturn ?ov[ae]r\b|\btunover\b|\bturnovr\b", "turnover"),
    (r"\bvolumn?e?\b|\bvolum\b", "volume"),
    (r"\bover ?veiw\b|\bover ?vew\b|\bovervie\b", "overview"),
    (r"\bdecliners?s\b|\bdeclinner?s?\b", "decliners"),
    (r"\bdivid[ae]nd?s?\b|\bdevidends?\b|\bdivedends?\b", "dividend"),
    (r"\bsecter\b|\bsectr\b", "sector"),
    (r"\bshare ?holdings?\b|\bshare ?holdng\b", "shareholding"),
)


def normalize_spelling(low: str) -> str:
    for pat, rep in _SPELLING:
        low = re.sub(pat, rep, low)
    return low


def route(message: str, context_symbols: list[str] | None = None) -> Intent | None:
    text = message.strip()
    low = normalize_spelling(text.lower())
    exchange = parse_exchange(text)

    symbols = sym.extract_symbols(text, exchange)
    corrections: dict[str, str] = {}
    if not symbols:
        corrections = sym.correct_typos(text, exchange)  # "ENVOYTEXT" -> ENVOYTEX
        symbols = list(dict.fromkeys(corrections.values()))
    index = sym.extract_index(text, exchange)
    sector = sym.extract_sector(text, exchange)
    category = parse_category(text)
    days = parse_days(low)
    date = parse_date(low)
    n = parse_top_n(text)

    used_context = False
    if not symbols and context_symbols and not index and not sector and FOLLOW_UP.search(text):
        symbols = list(context_symbols)
        used_context = True

    base = dict(exchange=exchange, symbols=symbols, index=index, sector=sector, category=category,
                n=n, days=days, date=date, used_context=used_context)
    if corrections:
        base["corrections"] = corrections

    # Shareholding composition (sponsor/director, govt, institute, foreign, public)
    if re.search(SHAREHOLDING_RE, low):
        if symbols:
            return Intent("shareholding", **base)
        if re.search(r"\btop\b|highest|most|lowest|least|\bmax|\bmin|which|list|rank|largest|biggest|smallest", low):
            kind = next((k for k, pat in HOLDER_KINDS if re.search(pat, low)), "foreign")
            low_first = bool(re.search(r"lowest|least|\bmin|smallest", low))
            return Intent("shareholding_rank", **{**base, "kind": kind + ("_low" if low_first else "")})

    # Dividends of a specific stock -> curated tool (safe date handling, Tk per share)
    if symbols and re.search(r"dividend|record date|\bagm\b|\bbonus\b|cash div|stock div", low) and \
            not re.search(r"\beps\b|earning|revenue|profit|net income|balance sheet|cash ?flow", low):
        return Intent("dividend", **base)

    # Market-wide dividend ranking -> curated tool (numeric parsing of '980%C' etc.)
    if not symbols and re.search(r"dividend|\byield\b|\bbonus\b", low) and \
            re.search(r"\btop\b|highest|most|best|rank|largest|biggest|maximum|\bmax\b|which|list|high", low) and \
            not re.search(r"\beps\b|earning|revenue|profit|\bp/?e\b|\bnav\b", low):
        kind = "yield" if re.search(r"\byield\b", low) else \
            "stock" if re.search(r"stock div|bonus|stock dividend", low) else "cash"
        return Intent("dividend_rank", **{**base, "kind": kind})

    # Fundamentals (EPS, financial statements, screens ...) -> SQL over stockdb
    if is_fundamental_question(low):
        return None
    if not symbols and _has(low, *SCREEN_PATTERNS):
        return None  # screening on P/E, NAV, market cap -> stockdb

    period = parse_period(low)
    if period and symbols and not days:
        # "GP in November" -> history covering that period
        days = max((bd_now().replace(tzinfo=None) - datetime.strptime(period[0], "%Y%m%d")).days, 7)
        base["days"] = days

    if _has(low, *STATUS_PATTERNS) and not symbols:
        return Intent("status", **base)

    if _has(low, *ARBITRAGE_PATTERNS):
        return Intent("arbitrage", **{**base, "n": parse_top_n(text, 20)})

    if _has(low, *DEPTH_PATTERNS):
        return Intent("depth", **base)

    if _has(low, *BBO_PATTERNS):
        kind = "tight" if re.search(r"tight|narrow|lowest|smallest|lowest", low) else "wide"
        return Intent("bbo", **{**base, "kind": kind})

    if _has(low, *NEWS_PATTERNS):
        return Intent("news", **base)

    if symbols:
        if _has(low, *INTRADAY_PATTERNS) and not _has(low, *COMPARE_PATTERNS):
            return Intent("intraday", **base)  # one intraday view per symbol
        if len(symbols) >= 2 and (_has(low, *COMPARE_PATTERNS) or len(symbols) <= 5):
            return Intent("compare", **{**base, "days": days or 90})
        if _has(low, *HISTORY_PATTERNS) or (period and not (date and date.isdigit())):
            return Intent("history", **{**base, "days": days or 90})
        return Intent("quote", **base)

    if index or re.search(r"\bindex\b|\bindices\b|\bindexes\b", low):
        if not index and re.search(r"\bindices\b|\bindexes\b|all ind", low):
            return Intent("overview", **base)
        wants_range = days or period or _has(low, *HISTORY_PATTERNS) or (date and date.isdigit())
        if not wants_range:
            return Intent("index_live", **base)  # today's value only; no range unless asked
        return Intent("index", **{**base, "index": index or ("CASPI" if exchange == "CSE" else "DSEX"),
                                  "days": days or 30})

    if re.search(r"52[ -]?w(ee)?k|year(ly)? (high|low)|all[- ]time (high|low)", low) and \
            re.search(r"\b(high|highs|low|lows)\b", low):
        kind = "low" if re.search(r"\blows?\b", low) and not re.search(r"\bhighs?\b", low) else "high"
        return Intent("near_52w", **{**base, "kind": kind})

    # Multi-session questions: "top gainers this week", "average turnover in November"
    if period and not (date and date.isdigit()):
        pbase = {**base, "start": period[0], "end": period[1], "period_label": period[2]}
        for kind, patterns in MOVER_KINDS:
            if _has(low, *patterns) and (kind in ("gainers", "losers") or re.search(
                    r"\btop\b|highest|most|leader|biggest|which|list|stocks|companies|symbols", low)):
                return Intent("period_movers", **{**pbase, "kind": kind})
        if re.search(AGGREGATE_RE, low) or re.search(
                r"\b(market|turnover|volume|trades|breadth|performance|summary|overview|activity)\b", low):
            return Intent("period_stats", **pbase)

    for kind, patterns in MOVER_KINDS:
        if _has(low, *patterns):
            if kind in ("turnover", "volume", "trades") and not re.search(
                    r"\btop\b|highest|most|leader|biggest|which|list|stocks|companies|symbols", low):
                break  # "what is today's turnover" -> overview
            return Intent("movers", **{**base, "kind": kind})

    if re.search(r"\bsectors?\b|sector[- ]wise|industr(y|ies)", low) or (sector and not symbols):
        return Intent("sector", **base)

    if _has(low, *OVERVIEW_PATTERNS):
        return Intent("overview", **base)

    return None
