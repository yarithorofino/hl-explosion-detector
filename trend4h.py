#!/usr/bin/env python3
"""Symmetric slow trend on Hyperliquid main-dex perps. Paper and alerts only.

Closed 4h candles. EMA100 crossing EMA200 is the signal. The paper fill is
the open of the next 4h candle. Exit on the opposite cross (stop-and-reverse),
on a 3*ATR stop, or 180 candles after entry. Never places an order.

Re-entry (REENTRY): while flat and the EMA100/EMA200 regime persists, a closed
candle that touched the EMA50 in the last REENTRY_TOUCH_BARS candles and closes
back beyond it in the trend direction (close > EMA50 and close > open for longs,
mirror for shorts) also signals. This re-enters after a stop or the 180-candle
time exit, and seeds a regime position after a flat start. Tested on 3 years of
Binance 4h data (31 coins, costs and funding): about 2.5x the entries, R per
month 8.7 -> 12.7, positive in 2024, 2025 and 2026 (the cross-only rule lost in 2025).
"""
import paper

UNIVERSE = (
    "AAVE", "ADA", "ASTER", "AVAX", "BNB", "BTC", "CRV", "DOGE", "ENA", "ETH",
    "FARTCOIN", "HYPE", "LINK", "LIT", "NEAR", "PAXG", "PUMP",
    "SOL", "SUI", "TAO", "WIF", "XPL", "XRP", "ZEC", "kPEPE",
)
WARMUP = 600
EMA_FAST = 100
EMA_SLOW = 200
EMA_PULLBACK = 50
REENTRY = True
REENTRY_TOUCH_BARS = 6
ATR_PERIOD = 14
FETCH_BARS = 820

CFG = {
    "book": "trend4h",
    "interval": paper.FOUR_H_MS,
    "max_hold": 180,
    "max_positions": 10,
    # Seeded/inherited positions (entry at or before 30 Nov 2026 12:00 UTC: the seeded shorts and the
    # 17 Nov kPEPE short) stay open but do not use a cap slot. Only new entries count toward the 10.
    "cap_exempt_through_ms": 1796040000000,
    "k": 3.0,
    "t_mult": None,
    "risk_usd": paper.RISK_USD,
}


def prepare(candles, ema_fast=EMA_FAST, ema_slow=EMA_SLOW, atr_period=ATR_PERIOD,
            ema_pullback=EMA_PULLBACK):
    closes = [c["c"] for c in candles]
    series = paper.index_series(candles, paper.wilder_atr(candles, atr_period))
    series["ema_fast"] = paper.ema_series(closes, ema_fast)
    series["ema_slow"] = paper.ema_series(closes, ema_slow)
    series["ema_pullback"] = paper.ema_series(closes, ema_pullback)
    return series


def reentry_side(prep, i, touch_bars=REENTRY_TOUCH_BARS):
    """Side of a pullback re-entry at closed candle i, or None."""
    fast = prep.get("ema_fast") or []
    slow = prep.get("ema_slow") or []
    mid = prep.get("ema_pullback") or []
    candles = prep.get("candles") or []
    if i < 1 or i >= len(candles) or i >= len(fast) or i >= len(slow) or i >= len(mid):
        return None
    if None in (fast[i], slow[i], mid[i], fast[i - 1], slow[i - 1]):
        return None
    up = fast[i] > slow[i]
    if up != (fast[i - 1] > slow[i - 1]):
        return None  # the cross candle belongs to the cross signal
    bar = candles[i]
    lo = max(0, i - int(touch_bars) + 1)
    if up:
        touched = any(candles[j]["l"] <= mid[j] for j in range(lo, i + 1) if mid[j] is not None)
        if touched and bar["c"] > mid[i] and bar["c"] > bar["o"]:
            return "long"
    else:
        touched = any(candles[j]["h"] >= mid[j] for j in range(lo, i + 1) if mid[j] is not None)
        if touched and bar["c"] < mid[i] and bar["c"] < bar["o"]:
            return "short"
    return None


def make_signal(series, warmup=WARMUP, reentry=REENTRY):
    """Cross detector plus optional pullback re-entry. Indexes below `warmup` cannot signal."""

    def signal(coin, i):
        prep = series.get(coin) or {}
        if i < int(warmup) - 1:
            return None
        side = paper.cross_side(prep.get("ema_fast"), prep.get("ema_slow"), i)
        kind = "cross"
        if not side and reentry and prep.get("ema_pullback"):
            side = reentry_side(prep, i)
            kind = "reentry"
        if not side:
            return None
        fast = prep.get("ema_fast") or []
        slow = prep.get("ema_slow") or []
        return {
            "side": side,
            "kind": kind,
            "ema100": fast[i] if i < len(fast) else None,
            "ema200": slow[i] if i < len(slow) else None,
        }

    return signal
