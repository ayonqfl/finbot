# finbot — Server-side colouring of signed figures
#
# Wraps numbers that carry an explicit sign in coloured HTML spans before they are streamed:
#   +1.52%  -> green     -2.38%  -> red     +0.00  -> grey
# Only a sign at the start of a word counts, so dates (2026-11-25), ranges (540.40 – 628.00)
# and markdown bullets ("- text") are left alone.

import re

UP = "#22c55e"
DOWN = "#ef4444"
FLAT = "#9ca3af"

_SIGNED = re.compile(
    r"(^|[\s(|/>])([+\-−])(\d[\d,]*(?:\.\d+)?)(%?)(?=$|[\s,;:)|/<]|\.(?:\s|$))",
    re.M,
)


def _span(m: re.Match) -> str:
    pre, sign, num, pct = m.groups()
    value = float(num.replace(",", ""))
    if value == 0:
        color, weight = FLAT, ""
    else:
        color, weight = (UP if sign == "+" else DOWN), ";font-weight:600"
    sign = "-" if sign == "−" else sign
    return f'{pre}<span class="num-{"flat" if value == 0 else "up" if sign == "+" else "down"}" ' \
           f'style="color:{color}{weight}">{sign}{num}{pct}</span>'


_UP_WORDS = (r"increase|increases|increased|increasing|gain|gains|gained|gaining|rise|rises|rose|risen|rising|"
             r"up|higher|advance|advanced|advancing|jump|jumped|climbed|grew|grown|surged")
_DOWN_WORDS = (r"decrease|decreases|decreased|decreasing|decline|declines|declined|declining|drop|drops|dropped|"
               r"dropping|fall|falls|fell|fallen|falling|loss|losses|lost|losing|down|lower|slipped|slid|plunged")
_PCT = r"\d[\d,]*(?:\.\d+)?%"
# "8.68% increase" / "a 2.38% decrease"   and   "rose 8.68%" / "down by 2.38%"
_WORD_AFTER = re.compile(rf"(?<![+\-\w>])({_PCT})(\s+(?:{_UP_WORDS}|{_DOWN_WORDS})\b)", re.I)
_WORD_BEFORE = re.compile(rf"(\b(?:{_UP_WORDS}|{_DOWN_WORDS})(?:\s+by)?\s+(?:of\s+)?)(?<![+\-])({_PCT})(?![\w<])", re.I)


_JOINER = re.compile(rf"(?:{_UP_WORDS}|{_DOWN_WORDS}|by|of)", re.I)


def _plain_span(value: str, up: bool) -> str:
    return f'<span class="num-{"up" if up else "down"}" style="color:{UP if up else DOWN};font-weight:600">{value}</span>'


def _is_up(word: str) -> bool:
    return re.fullmatch(_UP_WORDS, word.strip().split()[0], re.I) is not None


# Internal names that must never reach the user (database, table and per-symbol chart table names).
_INTERNAL = re.compile(
    r"<sub>\s*Source:.*?</sub>"
    r"|\b(?:dse|cse)_(?:md_[a-z_]+|chart_eod|index_eod|market_health|time_sale|gsec_data)\b"
    r"|\b(?:marketdb|stockdb|chartdb|tick_chartdb|qtraderdb|tradedb)\b"
    r"|\b(?:eod|tick)_[a-z0-9]+_(?:public|spublic|atbpub|index|block)\b"
    r"|\b(?:basic_info|dividend_corp_action|dividend_history|financial_annual|financial_quarterly|"
    r"directors_share_holding|corporate_event|insider_activity_corp_action|client_wise_statistics|dsex_symbols)\b",
    re.I | re.S,
)


def scrub(text: str) -> str:
    """Remove internal data-source names from user-facing text."""
    if not _INTERNAL.search(text):
        return text
    text = _INTERNAL.sub("", text)
    text = re.sub(r"\(\s*\)|\[\s*\]", "", text)
    text = re.sub(r"\b(?:and|or|from|in|of)\s+(?=[.,;:]|\s+(?:and|or)\b)", "", text)  # dangling joiners
    text = re.sub(r"[ \t]{2,}", " ", text)
    return re.sub(r"\s+([.,;:])", r"\1", text)


# _italic_ markdown -> <em> (the chat frontend only understands *italic*); whole words only,
# so identifiers like market_depth are untouched.
_ITALIC = re.compile(r"(?<![\w*/])_(?=\S)([^_\n|<>]+?)(?<=\S)_(?!\w)")


def colorize(text: str) -> str:
    if not text:
        return text
    text = scrub(text)
    text = _ITALIC.sub(r"<em>\1</em>", text)
    text = _SIGNED.sub(_span, text)
    text = _WORD_AFTER.sub(lambda m: _plain_span(m.group(1), _is_up(m.group(2))) + m.group(2), text)
    text = _WORD_BEFORE.sub(lambda m: m.group(1) + _plain_span(m.group(2), _is_up(m.group(1))), text)
    return text


class StreamColorizer:
    """
    Colours a token stream. A signed number may arrive split across chunks ("-2." + "38%"),
    so text is only released up to the last whitespace; the tail waits for the next chunk.
    """

    def __init__(self) -> None:
        self._buf = ""

    def feed(self, chunk: str) -> str:
        # Hold back the last few words so "8.68%" + " increase" or "down by" + " 2.38%" are
        # coloured together even when they arrive in different chunks.
        self._buf += chunk
        # Candidate cut points: whitespace runs, excluding the last word (it may be incomplete).
        gaps = [m for m in re.finditer(r"\s+", self._buf)][:-1]
        for gap in reversed(gaps):
            before = re.search(r"(\S+)$", self._buf[:gap.start()])
            after = re.match(r"(\S+)", self._buf[gap.end():])
            if not before or not after:
                continue
            if _JOINER.fullmatch(before.group(1).rstrip(".,;:")) or _JOINER.fullmatch(after.group(1).rstrip(".,;:")):
                continue  # a direction word / "by" / "of" next to the cut: keep them together
            ready, self._buf = self._buf[:gap.end()], self._buf[gap.end():]
            return colorize(ready)
        return ""

    def flush(self) -> str:
        ready, self._buf = self._buf, ""
        return colorize(ready)
