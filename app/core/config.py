import os
from pathlib import Path
from dotenv import load_dotenv

load_dotenv(dotenv_path=Path(__file__).with_name('.env'))


def _env(*names: str, default: str | None = None) -> str | None:
    """First non-empty value among several env var names (quotes stripped)."""
    for name in names:
        value = os.getenv(name)
        if value is not None and value.strip() not in ("", "''", '""'):
            return value.strip().strip("'\"")
    return default


def _env_bool(name: str, default: bool) -> bool:
    value = _env(name)
    if value is None:
        return default
    return value.lower() in ("1", "true", "yes", "on")


# PostgreSQL (same names as the OMS project: broker/app/config.py)
FINANCIAL_DB_URI = _env("FINANCIAL_DB_URI")                       # stockdb: fundamentals (EPS, dividends, basic_info)
MARKET_DB_URI = _env("MARKETDATA_DB_URI", "MARKET_DB_URI")        # marketdb: live LTP, indices, EOD, news
CHART_DB_URI = _env("CHART_DB_URI")                               # chartdb: per-symbol daily candles (eod_<sym>_<board>)
TICK_CHART_DB_URI = _env("TICK_CHART_DB_URI")                     # tick_chartdb: per-symbol 1-minute candles

# LLM (OpenAI-compatible endpoint on the local model server)
BASE_URL = _env("BASE_URL", default="http://10.20.8.30:8000/v1")
MODEL_API_KEY = _env("MODEL_API_KEY")
PRIMARY_MODEL = _env("PRIMARY_MODEL")
FALLBACK_MODEL = _env("FALLBACK_MODEL")

# Market analysis behaviour
DEFAULT_EXCHANGE = (_env("DEFAULT_EXCHANGE", default="DSE") or "DSE").upper()
# A session with fewer traded PUBLIC-board symbols than this is treated as partial
# (e.g. just after the open, or a test/holiday day) and the last full session is used instead.
MIN_SESSION_SYMBOLS = int(_env("MIN_SESSION_SYMBOLS", default="50"))
# Ask the LLM for a short written analysis below the data tables.
LLM_NARRATE = _env_bool("LLM_NARRATE", True)
# Daily history per symbol/index. The OMS keeps ~1 year in marketdb <x>_chart_eod and the full history in
# chartdb (eod_<ticker>_<board>, eod_<index>_index). Minute candles are in tick_chartdb (tick_<ticker>_<board>).
#   "market" = marketdb for the recent year, chartdb for everything older (default)
#   "chart"  = chartdb for the whole range
HISTORY_SOURCE = (_env("HISTORY_SOURCE", default="market") or "market").lower()
NARRATE_MAX_TOKENS = int(_env("NARRATE_MAX_TOKENS", default="600"))
LLM_TEMPERATURE = float(_env("LLM_TEMPERATURE", default="0.1"))

# Safety limits for database access
DB_STATEMENT_TIMEOUT_MS = int(_env("DB_STATEMENT_TIMEOUT_MS", default="20000"))
SQL_MAX_ROWS = int(_env("SQL_MAX_ROWS", default="5000"))

# Report output directory
REPORTS_DIR = "reports"

# App metadata
APP_TITLE = "finbot — OMS Financial Chatbot"
APP_VERSION = "2.1.0-live"  # shown in /health so you can verify which build is deployed
