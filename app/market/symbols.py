# finbot — Symbol / sector / index resolver
#
# Loads the instrument master from marketdb (dse_md_symbols / cse_md_symbols), the same
# table the OMS uses for its watchlists, and resolves free text to tickers.
# A symbol trades on several boards (PUBLIC, BLOCK, BUYIN, ...). For analysis we always use
# the symbol's primary board: PUBLIC (main board), SPUBLIC (SME) or ATBPUB (ATB).

import re
import time
import threading
from dataclasses import dataclass

from app.core.database import run_query

PRIMARY_BOARDS = ("PUBLIC", "SPUBLIC", "ATBPUB")
_CACHE_TTL = 1800


@dataclass(frozen=True)
class SymbolInfo:
    symbol: str
    board: str
    company_name: str
    sector: str
    category: str
    instrument: str
    exchange: str


# Words that must not be read as tickers unless the user typed them in CAPITALS.
COMMON_WORDS = {
    "THE", "AND", "FOR", "ARE", "WAS", "CAN", "YOU", "ALL", "GET", "LET", "ITS", "HIS", "HER",
    "OUR", "BUT", "NOT", "USE", "HAS", "HAD", "OR", "OF", "TO", "IN", "IS", "IT", "BE", "AS",
    "AT", "SO", "WE", "DO", "ME", "MY", "AN", "A", "I", "ON", "BY", "UP", "VS", "PER", "NEW",
    "WHAT", "SHOW", "GIVE", "WANT", "FIND", "TELL", "LIST", "LAST", "LATEST", "CHECK", "LOOK",
    "NEED", "MAKE", "SHOULD", "WOULD", "COULD", "WILL", "FROM", "WITH", "THIS", "THAT", "THESE",
    "THOSE", "HAVE", "BEEN", "ALSO", "JUST", "MORE", "SOME", "THEY", "THEIR", "WERE", "WHEN",
    "THEN", "HERE", "THAN", "INTO", "OVER", "AFTER", "UNDER", "LIKE", "ONLY", "ABOUT", "HIGH",
    "LOW", "WEEK", "YEAR", "DAY", "DAYS", "MONTH", "QUARTER", "ANNUAL", "MONTHLY", "QUARTERLY",
    "HISTORY", "REPORT", "DATA", "INFO", "RATIO", "PRICE", "VALUE", "CURRENT", "RECENT", "EPS",
    "LTP", "NAV", "BUY", "SELL", "STOCK", "STOCKS", "MARKET", "TRADE", "SHARE", "SHARES",
    "DIVIDEND", "CORPORATE", "EVENT", "AGM", "PE", "DISPLAY", "FETCH", "PLEASE", "PDF", "CSV",
    "FILE", "HELLO", "HI", "HEY", "GOOD", "MORNING", "EVENING", "AFTERNOON", "HOW", "WHO", "WHY",
    "WHERE", "YES", "NO", "OK", "THANKS", "THANK", "FINBOT", "BOT", "ASSISTANT", "HELP", "TOP",
    "BEST", "WORST", "TODAY", "NOW", "LIVE", "CHART", "TREND", "VOLUME", "TURNOVER", "INDEX",
    "SECTOR", "NEWS", "GAIN", "LOSS", "OPEN", "CLOSE", "ONE", "TWO", "MAX", "MIN", "AVG", "YTD",
    "DSE", "CSE", "BD", "BDT", "TK", "TAKA", "COMPARE", "ANALYSIS", "ANALYZE", "SUMMARY",
    "OVERVIEW", "STATUS", "QUOTE", "DETAILS", "DETAIL", "PERFORMANCE", "RETURN", "RETURNS",
    "WHICH", "MOST", "LEAST", "AVERAGE", "TOTAL", "DOWN", "SINCE", "BETWEEN", "AGO", "PAST",
    "NEXT", "PREVIOUS", "SESSION", "INTRADAY", "MINUTE", "TECHNICAL", "SMA", "RSI", "EMA",
}

# Friendly names -> sector codes used in dse_md_symbols.sector
SECTOR_ALIASES = {
    "bank": "Bank", "banks": "Bank", "banking": "Bank",
    "cement": "Cement",
    "ceramic": "Ceramic", "ceramics": "Ceramic",
    "engineering": "Engineering",
    "financial institution": "Financial In", "financial institutions": "Financial In",
    "nbfi": "Financial In", "leasing": "Financial In",
    "food": "FoodAllied", "food & allied": "FoodAllied", "food and allied": "FoodAllied",
    "fuel": "FuelPower", "power": "FuelPower", "energy": "FuelPower", "fuel & power": "FuelPower",
    "fuel and power": "FuelPower",
    "insurance": "Insurance",
    "it sector": "IT", "information technology": "IT", "technology": "IT", "tech": "IT",
    "jute": "Jute",
    "miscellaneous": "Misc", "misc": "Misc",
    "mutual fund": "MutFund", "mutual funds": "MutFund", "mf": "MutFund",
    "paper": "PaperPrint", "paper & printing": "PaperPrint", "printing": "PaperPrint",
    "pharma": "PharmaChem", "pharmaceutical": "PharmaChem", "pharmaceuticals": "PharmaChem",
    "chemical": "PharmaChem", "chemicals": "PharmaChem",
    "real estate": "ServRealEst", "service": "ServRealEst", "services": "ServRealEst",
    "tannery": "Tannery", "leather": "Tannery", "footwear": "Tannery",
    "telecom": "Telecom", "telecommunication": "Telecom",
    "textile": "Textile", "textiles": "Textile", "garment": "Textile", "garments": "Textile",
    "travel": "TravelLeisur", "leisure": "TravelLeisur", "tourism": "TravelLeisur",
}

# Generic words that appear in company names but usually mean a sector/topic in a question.
_SECTOR_WORDS = {w for alias in SECTOR_ALIASES for w in alias.split()} | {
    "pharma", "pharmaceuticals", "textile", "textiles", "cement", "ceramic", "ceramics", "power",
    "energy", "insurance", "finance", "financial", "investment", "investments", "securities",
    "holdings", "group", "general", "national", "united", "eastern", "western", "standard",
    "islami", "islamic", "premier", "prime", "first", "global", "international", "market",
    "capital", "trust", "growth", "income", "share", "stock", "limited",
}

_NAME_STOPWORDS = {"LTD", "LIMITED", "PLC", "CO", "COMPANY", "BANGLADESH", "BD", "THE", "AND",
                   "INDUSTRIES", "INDUSTRY", "MILLS", "BANK", "INSURANCE", "FUND", "MUTUAL"}

_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9&\-]*(?:\([A-Za-z]+\))?")


class _Registry:
    def __init__(self, exchange: str):
        self.exchange = exchange
        self.loaded_at = 0.0
        self.symbols: dict[str, SymbolInfo] = {}
        self.name_index: dict[str, str] = {}     # normalised company name -> symbol
        self.first_word: dict[str, str] = {}     # unique first word of company name -> symbol
        self.word_pairs: dict[str, list[tuple[str, str]]] = {}  # first word -> [(second word, symbol)]
        self.sectors: set[str] = set()
        self.indices: set[str] = set()
        self.lock = threading.Lock()

    def load(self) -> None:
        prefix = self.exchange.lower()
        rows = run_query(
            "market",
            f"""
            SELECT DISTINCT ON (symbol) symbol, board, company_name, sector,
                   symbol_category, symbol_instr
            FROM {prefix}_md_symbols
            WHERE board IN ('PUBLIC', 'SPUBLIC', 'ATBPUB') AND symbol IS NOT NULL AND symbol <> ''
            ORDER BY symbol,
                     CASE board WHEN 'PUBLIC' THEN 0 WHEN 'SPUBLIC' THEN 1 ELSE 2 END
            """,
        )
        idx_rows = run_query("market", f"SELECT DISTINCT index_name FROM {prefix}_md_index")

        symbols: dict[str, SymbolInfo] = {}
        for r in rows:
            sym = (r["symbol"] or "").strip().upper()
            if not sym:
                continue
            symbols[sym] = SymbolInfo(
                symbol=sym,
                board=r["board"],
                company_name=(r["company_name"] or "").strip(),
                sector=(r["sector"] or "").strip(),
                category=(r["symbol_category"] or "").strip(),
                instrument=(r["symbol_instr"] or "").strip(),
                exchange=self.exchange,
            )

        name_index: dict[str, str] = {}
        first_counts: dict[str, list[str]] = {}
        word_pairs: dict[str, list[tuple[str, str]]] = {}
        for sym, info in symbols.items():
            raw = [w for w in re.findall(r"[A-Z0-9]+", info.company_name.upper())
                   if w not in ("LTD", "LIMITED", "PLC", "CO", "THE", "AND", "COMPANY", "OF")]
            if len(raw) >= 2:
                word_pairs.setdefault(raw[0], []).append((raw[1], sym))
            words = [w for w in re.findall(r"[A-Z0-9]+", info.company_name.upper())
                     if w not in _NAME_STOPWORDS]
            if not words:
                continue
            full = " ".join(words)
            if len(full) >= 6 and full.lower() not in _SECTOR_WORDS:
                name_index[full] = sym
            first = words[0]
            if len(first) >= 5 and first not in COMMON_WORDS and first.lower() not in _SECTOR_WORDS:
                first_counts.setdefault(first, []).append(sym)

        self.symbols = symbols
        self.name_index = name_index
        self.first_word = {w: s[0] for w, s in first_counts.items() if len(s) == 1}
        self.word_pairs = word_pairs
        self.sectors = {i.sector for i in symbols.values() if i.sector}
        self.indices = {(r["index_name"] or "").strip().upper() for r in idx_rows if r["index_name"]}
        self.loaded_at = time.time()

    def ensure(self) -> "_Registry":
        if time.time() - self.loaded_at > _CACHE_TTL or not self.symbols:
            with self.lock:
                if time.time() - self.loaded_at > _CACHE_TTL or not self.symbols:
                    self.load()
        return self


_registries: dict[str, _Registry] = {}


def registry(exchange: str = "DSE") -> _Registry:
    exchange = exchange.upper()
    if exchange not in _registries:
        _registries[exchange] = _Registry(exchange)
    return _registries[exchange].ensure()


def get_symbol(symbol: str, exchange: str = "DSE") -> SymbolInfo | None:
    return registry(exchange).symbols.get((symbol or "").strip().upper())


def symbol_exists(symbol: str, exchange: str = "DSE") -> bool:
    try:
        return get_symbol(symbol, exchange) is not None
    except Exception:
        return False


def extract_symbols(text: str, exchange: str = "DSE") -> list[str]:
    """Return tickers mentioned in the text, in order of appearance, without duplicates."""
    reg = registry(exchange)
    hits: list[tuple[int, str]] = []          # (position in text, symbol)
    consumed: set[int] = set()                # start offsets of words used by a company-name match

    # Two-word company names, second word may be abbreviated ("square pharma", "brac bank").
    # Done first so "beximco pharma" -> BXPHARMA rather than the separate ticker BEXIMCO.
    words = [(m.start(), m.group()) for m in re.finditer(r"[A-Za-z0-9]+", text)]
    for (pa, a), (pb, b) in zip(words, words[1:]):
        if len(b) < 3:
            continue
        cands = {s for second, s in reg.word_pairs.get(a.upper(), []) if second.startswith(b.upper())}
        if len(cands) == 1 and not (a.isupper() and a in reg.symbols and len(a) > 2):
            hits.append((pa, cands.pop()))
            consumed.add(pa)

    for m in _TOKEN_RE.finditer(text):
        cleaned = m.group().strip("-")
        upper = cleaned.upper()
        if m.start() in consumed or upper in reg.indices or upper not in reg.symbols:
            continue
        # A common English word only counts as a ticker when typed in capitals.
        if upper in COMMON_WORDS and cleaned != upper:
            continue
        if len(upper) <= 2 and cleaned != upper and upper not in ("GP",):
            continue
        hits.append((m.start(), upper))

    # Full / first-word company names ("Grameenphone", "Square Pharmaceuticals")
    upper_text = text.upper()
    norm_text = " ".join(w for w in re.findall(r"[A-Z0-9]+", upper_text) if w not in _NAME_STOPWORDS)
    for name, s in reg.name_index.items():
        if re.search(rf"\b{re.escape(name)}\b", norm_text):
            hits.append((max(upper_text.find(name.split()[0]), 0), s))
    for word, s in reg.first_word.items():
        m = re.search(rf"\b{re.escape(word)}\b", upper_text)
        if m and m.start() not in consumed:
            hits.append((m.start(), s))

    found: list[str] = []
    for _, s in sorted(hits):
        if s not in found:
            found.append(s)
    return found


_NOT_TICKERS = {"DSE", "CSE", "EPS", "NAV", "AGM", "BBO", "LTP", "YCP", "TTM", "IPO", "RSI", "SMA", "PDF", "CSV",
                "BUY", "SELL", "TODAY", "SHOW", "WHAT", "GIVE", "LIST", "PRICE", "MARKET", "STOCK"}


def correct_typos(text: str, exchange: str = "DSE") -> dict[str, str]:
    """
    Tickers typed in capitals that are not listed but are one small typo away from exactly one
    listed symbol ("ENVOYTEXT" -> "ENVOYTEX"). Only used when no symbol was found at all.
    """
    import difflib
    reg = registry(exchange)
    pool = sorted(reg.symbols)
    out: dict[str, str] = {}
    for m in _TOKEN_RE.finditer(text):
        tok = m.group().strip("-")
        if len(tok) < 4 or tok != tok.upper() or not tok.isalnum() or tok.isdigit():
            continue
        if tok in reg.symbols or tok in reg.indices or tok in COMMON_WORDS or tok in _NOT_TICKERS:
            continue
        scored = sorted(((difflib.SequenceMatcher(None, tok, s).ratio(), s) for s in pool
                         if abs(len(s) - len(tok)) <= 2), reverse=True)[:2]
        if not scored or scored[0][0] < 0.85:
            continue
        if len(scored) > 1 and scored[1][0] >= scored[0][0] - 0.03:
            continue  # ambiguous: two symbols equally close
        out[tok] = scored[0][1]
    return out


def extract_index(text: str, exchange: str = "DSE") -> str | None:
    reg = registry(exchange)
    upper = text.upper()
    # Longest names first so "DSES" is not shadowed by "DSEX" etc.
    for name in sorted(reg.indices, key=len, reverse=True):
        if re.search(rf"(?<![A-Z0-9]){re.escape(name)}(?![A-Z0-9])", upper):
            return name
    return None


def extract_sector(text: str, exchange: str = "DSE") -> str | None:
    reg = registry(exchange)
    lower = text.lower()
    for alias in sorted(SECTOR_ALIASES, key=len, reverse=True):
        if re.search(rf"\b{re.escape(alias)}\b", lower):
            code = SECTOR_ALIASES[alias]
            if code in reg.sectors:
                return code
    # Sector code typed as-is ("PharmaChem"); "IT" only when capitalised.
    for code in reg.sectors:
        if code == "IT":
            if re.search(r"\bIT\b", text) and re.search(r"\b(sector|stocks|companies)\b", lower):
                return code
            continue
        if re.search(rf"\b{re.escape(code.lower())}\b", lower):
            return code
    return None
