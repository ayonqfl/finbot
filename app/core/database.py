#  finbot — Database Engines (SQLAlchemy)
#
#  Four PostgreSQL databases, mirroring the OMS project (broker/app/__init__.py):
#    financial -> stockdb       fundamentals: basic_info, financial_annual, dividends ...
#    market    -> marketdb      live LTP, indices, daily EOD, market health, news
#    chart     -> chartdb       one table per symbol: eod_<ticker>_<board>, eod_<index>_index
#    tick      -> tick_chartdb  one table per symbol: tick_<ticker>_<board> (1-minute candles)
#
#  Every query from finbot runs in a READ ONLY transaction with a statement timeout.

import re
import time
import threading
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

from app.core.config import (
    FINANCIAL_DB_URI,
    MARKET_DB_URI,
    CHART_DB_URI,
    TICK_CHART_DB_URI,
    DB_STATEMENT_TIMEOUT_MS,
)

DB_URIS: dict[str, str | None] = {
    "financial": FINANCIAL_DB_URI,
    "market": MARKET_DB_URI,
    "chart": CHART_DB_URI,
    "tick": TICK_CHART_DB_URI,
}

if not FINANCIAL_DB_URI:
    raise RuntimeError(
        "FINANCIAL_DB_URI is not set. Provide a valid PostgreSQL URL in app/core/.env."
    )

_engines: dict[str, Engine] = {}
_engines_lock = threading.Lock()


def get_engine(db: str = "financial") -> Engine:
    """Lazily create (and cache) the engine for a logical database name."""
    if db in _engines:
        return _engines[db]
    with _engines_lock:
        if db not in _engines:
            uri = DB_URIS.get(db)
            if not uri:
                raise RuntimeError(f"Database '{db}' is not configured (missing URI in app/core/.env).")
            _engines[db] = create_engine(
                uri,
                pool_pre_ping=True,
                pool_size=5,
                max_overflow=10,
                pool_recycle=1800,
                echo=False,
                connect_args={"connect_timeout": 5},
            )
    return _engines[db]


def is_configured(db: str) -> bool:
    return bool(DB_URIS.get(db))


# Backwards-compatible handle on the financial DB engine.
engine = get_engine("financial")


# Serialization helpers
def serialize_value(v):
    """Make Decimal / date / datetime values JSON-serialisable."""
    if isinstance(v, Decimal):
        return int(v) if v == v.to_integral_value() else float(v)
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    return v


def rows_to_dicts(result, max_rows: int | None = None) -> list[dict]:
    keys = list(result.keys())
    raw = result.fetchmany(max_rows) if max_rows else result.fetchall()
    return [{k: serialize_value(v) for k, v in zip(keys, row)} for row in raw]


def run_query(db: str, sql: str, params: dict | None = None, max_rows: int | None = None,
              timeout_ms: int | None = None) -> list[dict]:
    """Execute a SELECT in a read-only transaction and return JSON-safe dict rows."""
    timeout = int(timeout_ms or DB_STATEMENT_TIMEOUT_MS)
    with get_engine(db).connect() as conn:
        with conn.begin() as trans:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            conn.execute(text(f"SET LOCAL statement_timeout = {timeout}"))
            result = conn.execute(text(sql), params or {})
            rows = rows_to_dicts(result, max_rows)
            trans.rollback()
    return rows


# Table registry (chart / tick DBs have thousands of per-symbol tables)
_TABLE_CACHE_TTL = 3600
_table_cache: dict[str, tuple[float, set[str]]] = {}
_SAFE_IDENT = re.compile(r"^[a-z0-9_]+$")


def list_tables(db: str) -> set[str]:
    cached = _table_cache.get(db)
    if cached and time.time() - cached[0] < _TABLE_CACHE_TTL:
        return cached[1]
    rows = run_query(
        db,
        "SELECT table_name FROM information_schema.tables "
        "WHERE table_schema = 'public' AND table_type IN ('BASE TABLE', 'VIEW')",
    )
    tables = {r["table_name"] for r in rows}
    _table_cache[db] = (time.time(), tables)
    return tables


def table_exists(db: str, table: str) -> bool:
    return bool(_SAFE_IDENT.match(table)) and table in list_tables(db)


# Schema introspection
def get_db_schema(db: str = "financial", schema: str = "public",
                  tables: set[str] | None = None) -> dict[str, list[str]]:
    rows = run_query(
        db,
        """
        SELECT table_name, column_name, data_type
        FROM information_schema.columns
        WHERE table_schema = :schema
        ORDER BY table_name, ordinal_position
        """,
        {"schema": schema},
    )
    schema_dict: dict[str, list[str]] = {}
    for r in rows:
        if tables is not None and r["table_name"] not in tables:
            continue
        schema_dict.setdefault(r["table_name"], []).append(f"{r['column_name']} ({r['data_type']})")
    return schema_dict


def get_stockdb_schema(schema: str = "public") -> dict:
    """Backwards-compatible: full schema of the financial DB."""
    return get_db_schema("financial", schema)


# Health checks
def check_db(db: str) -> bool:
    try:
        run_query(db, "SELECT 1 AS ok", timeout_ms=5000)
        return True
    except Exception:
        return False


def check_db_connections() -> dict[str, str]:
    return {
        db: ("ok" if check_db(db) else "error") if is_configured(db) else "not_configured"
        for db in DB_URIS
    }


def check_db_connection() -> bool:
    """Backwards-compatible: financial DB reachable."""
    return check_db("financial")
