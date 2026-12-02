# finbot — Deterministic price analytics
#
# Every figure the chatbot reports is computed here in Python from database rows,
# so the language model never has to do arithmetic (the main source of wrong numbers).

import math
from statistics import mean, pstdev

TRADING_DAYS_PER_YEAR = 240  # DSE trades Sun–Thu


def _r(v, dp=2):
    return None if v is None or (isinstance(v, float) and math.isnan(v)) else round(v, dp)


def pct_change(new, old):
    if new is None or old in (None, 0):
        return None
    return (new - old) / old * 100.0


def sma(values: list[float], window: int) -> float | None:
    if len(values) < window:
        return None
    return mean(values[-window:])


def rsi(closes: list[float], period: int = 14) -> float | None:
    """Wilder's RSI."""
    if len(closes) <= period:
        return None
    gains, losses = [], []
    for prev, cur in zip(closes[:-1], closes[1:]):
        diff = cur - prev
        gains.append(max(diff, 0.0))
        losses.append(max(-diff, 0.0))
    avg_gain = mean(gains[:period])
    avg_loss = mean(losses[:period])
    for g, l in zip(gains[period:], losses[period:]):
        avg_gain = (avg_gain * (period - 1) + g) / period
        avg_loss = (avg_loss * (period - 1) + l) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - 100.0 / (1.0 + rs)


def max_drawdown(closes: list[float]) -> float | None:
    if len(closes) < 2:
        return None
    peak, worst = closes[0], 0.0
    for c in closes:
        peak = max(peak, c)
        if peak > 0:
            worst = min(worst, (c - peak) / peak * 100.0)
    return worst


def trend_label(close: float | None, sma20: float | None, sma50: float | None) -> str:
    if close is None or sma20 is None:
        return "not enough data"
    if sma50 is None:
        return "above 20-day average" if close > sma20 else "below 20-day average"
    if close > sma20 > sma50:
        return "uptrend (price > SMA20 > SMA50)"
    if close < sma20 < sma50:
        return "downtrend (price < SMA20 < SMA50)"
    return "sideways / mixed"


def rsi_label(value: float | None) -> str | None:
    if value is None:
        return None
    if value >= 70:
        return "overbought zone (RSI >= 70)"
    if value <= 30:
        return "oversold zone (RSI <= 30)"
    return "neutral zone (30-70)"


def position_vs_averages(close: float | None, s20, s50, s200) -> str | None:
    """Plain-language position of the price versus its moving averages (pre-computed for the LLM)."""
    if close is None:
        return None
    parts = []
    for label, avg in (("SMA20", s20), ("SMA50", s50), ("SMA200", s200)):
        if avg:
            diff = (close - avg) / avg * 100
            parts.append(f"{abs(diff):.2f}% {'above' if diff >= 0 else 'below'} {label}")
    return "price is " + ", ".join(parts) if parts else None


def summarize_bars(bars: list[dict], lookback_closes: list[float] | None = None) -> dict:
    """
    bars: ascending list of {date, open, high, low, close, volume, value, trades}
    lookback_closes: optional longer close history (ascending, ending at the same bar)
                     used for moving averages / RSI so short windows still get indicators.
    """
    if not bars:
        return {}
    closes = [b["close"] for b in bars]
    first, last = bars[0], bars[-1]
    highs = [(b["high"] if b.get("high") else b["close"], b["date"]) for b in bars]
    lows = [(b["low"] if b.get("low") else b["close"], b["date"]) for b in bars]
    hi_val, hi_date = max(highs, key=lambda x: x[0])
    lo_val, lo_date = min(lows, key=lambda x: x[0])

    daily_returns = [pct_change(c, p) for p, c in zip(closes[:-1], closes[1:]) if p]
    daily_returns = [r for r in daily_returns if r is not None]
    vol_daily = pstdev(daily_returns) if len(daily_returns) >= 2 else None

    volumes = [b.get("volume") or 0 for b in bars]
    values = [b.get("value") or 0 for b in bars]

    hist = lookback_closes or closes
    s20, s50, s200 = sma(hist, 20), sma(hist, 50), sma(hist, 200)
    r14 = rsi(hist, 14)

    # Change is measured from the close *before* the window when we have it.
    base_close = first["close"]
    if lookback_closes and len(lookback_closes) > len(closes):
        base_close = lookback_closes[-len(closes) - 1]

    return {
        "from_date": first["date"],
        "to_date": last["date"],
        "trading_days": len(bars),
        "start_close": _r(base_close),
        "last_close": _r(last["close"]),
        "change": _r(last["close"] - base_close),
        "change_pct": _r(pct_change(last["close"], base_close)),
        "period_high": _r(hi_val),
        "period_high_date": hi_date,
        "period_low": _r(lo_val),
        "period_low_date": lo_date,
        "pct_below_period_high": _r(pct_change(last["close"], hi_val)),
        "pct_above_period_low": _r(pct_change(last["close"], lo_val)),
        "up_days": sum(1 for r in daily_returns if r > 0),
        "down_days": sum(1 for r in daily_returns if r < 0),
        "best_day_pct": _r(max(daily_returns)) if daily_returns else None,
        "worst_day_pct": _r(min(daily_returns)) if daily_returns else None,
        "daily_volatility_pct": _r(vol_daily),
        "annualized_volatility_pct": _r(vol_daily * math.sqrt(TRADING_DAYS_PER_YEAR)) if vol_daily else None,
        "max_drawdown_pct": _r(max_drawdown(closes)),
        "avg_daily_volume": _r(mean(volumes), 0) if volumes else None,
        "avg_daily_turnover": _r(mean(values), 0) if values else None,
        "total_volume": sum(volumes),
        "total_turnover": _r(sum(values), 0),
        "sma20": _r(s20),
        "sma50": _r(s50),
        "sma200": _r(s200),
        "price_vs_sma": position_vs_averages(last["close"], s20, s50, s200),
        "rsi14": _r(r14, 1),
        "rsi_zone": rsi_label(r14),
        "trend": trend_label(last["close"], s20, s50),
    }
