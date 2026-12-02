#  finbot — Database Utility Helpers
#  Market queries live in app/market/data.py; dynamic SQL in app/core/query_generator.py.

from app.core.database import run_query, serialize_value as _serialize_val  # noqa: F401 (re-export)


def _sym(symbol: str) -> str:
    """Normalise a DSE symbol: UPPER-CASE and stripped."""
    return symbol.upper().strip()


def symbol_exists(symbol: str) -> bool:
    """True if the symbol is listed (marketdb instrument master, else stockdb.basic_info)."""
    try:
        from app.market.symbols import symbol_exists as market_symbol_exists
        if market_symbol_exists(_sym(symbol)):
            return True
    except Exception:
        pass
    try:
        rows = run_query("financial", "SELECT 1 AS x FROM public.basic_info WHERE symbol = :sym LIMIT 1",
                         {"sym": _sym(symbol)})
        return bool(rows)
    except Exception:
        return False
