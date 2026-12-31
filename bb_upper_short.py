#!/usr/bin/env python3
"""Silent paper book bb_upper_short: shorts at the 4h upper Bollinger band with 1h confirmation.

Config id: BM|pooled_crypto|1h_2bar|bb2.5|touch|turn|rsi14|rr2|sl3.0|short
(study /workspace/seg-invest/bb_macd_study, lead of 31 Dec 2026; it did NOT pass the full
anti-overfit gate: holdout flat. Paper only, to watch it out of sample.)

Rule, mirrored from bb_macd_engine._sim_coin_1h_confirm:
- Zone: the last 4h candle STRICTLY closed at the close of 1h signal bar s touched the
  upper Bollinger band (20, 2.5 sigma, population std): high >= sma + 2.5*std.
- Confirmation on two consecutive closed 1h bars s-1 and s: MACD(12,26,9) histogram
  falling on both (hist[t] < hist[t-1]), and closes falling twice (C[s] < C[s-1] < C[s-2]).
- Momentum on s: RSI(14, Wilder) > 65 and RSI[s] < RSI[s-1].
- Entry at the open of the 1h bar after s.
- SL = entry + 3 * ATR14(4h, Wilder, at that closed 4h candle); TP = entry - 6 * ATR14(4h).
  Checked intrabar on 1h candles from the entry bar on; SL wins ties; gaps fill at the open.
- Time exit at the open once the position has been held 192 1h bars (8 days).
- One position per coin.

SILENT: this book never returns webhook events, never posts, never calls any order webhook.
It only writes data/bb_upper_short/open.json and trades.csv, and appears in the weekly
summary payload. Public info API only. No orders.
"""
import math

import bb_portfolio as bp
import paper

BOOK = "bb_upper_short"
CONFIG_ID = "BM|pooled_crypto|1h_2bar|bb2.5|touch|turn|rsi14|rr2|sl3.0|short"
SILENT = True

UNIVERSE = (
    "BTC", "ETH", "SOL", "BNB", "XRP", "ADA",
    "AVAX", "DOT", "LINK", "NEAR", "OP", "ARB", "AAVE", "UNI", "INJ", "SUI", "TIA", "ENA", "LDO", "ATOM",
    "DOGE", "kPEPE", "kBONK", "WIF", "kSHIB", "kFLOKI", "POPCAT", "BOME", "FARTCOIN", "MEME",
)

HOUR_MS = paper.HOUR_MS
FOUR_H_MS = paper.FOUR_H_MS
BB_PERIOD = 20
BB_MULT = 2.5
ATR_PERIOD = 14
SL_ATR = 3.0
TP_R = 2.0
RSI_PERIOD = 14
RSI_SHORT_MIN = 65.0
MACD_FAST, MACD_SLOW, MACD_SIG = 12, 26, 9
MAX_HOLD_BARS = 192  # 48 4h bars = 8 days, as in the study (MAX_HOLD_4H["rr2"] * 4)
MAX_POSITIONS = bp.MAX_POSITIONS  # frozen rules: max 10 open positions per book
RISK_USD = paper.RISK_USD  # 0.25% of 10,000 USDC = 25 USDC
# 1h candles fetched per coin: long warm-up so EMA/Wilder seeds match the study.
FETCH_BARS_1H = 4500

CFG = {
    "book": BOOK,
    "interval": HOUR_MS,
    "max_hold": MAX_HOLD_BARS,
    "max_positions": MAX_POSITIONS,
    "k": SL_ATR,
}


def _finite(x):
    return x is not None and isinstance(x, (int, float)) and math.isfinite(x)


def ema(x, period):
    """Study compute_ema: SMA seed of the first `period` finite values, reset on NaN."""
    n = len(x)
    out = [None] * n
    alpha = 2.0 / (period + 1.0)
    started = False
    val = 0.0
    run_sum = 0.0
    run_cnt = 0
    for t in range(n):
        v = x[t]
        if not _finite(v):
            started = False
            run_sum = 0.0
            run_cnt = 0
            continue
        if not started:
            run_sum += v
            run_cnt += 1
            if run_cnt == period:
                val = run_sum / period
                out[t] = val
                started = True
        else:
            val = alpha * v + (1.0 - alpha) * val
            out[t] = val
    return out


def bollinger(close, period=BB_PERIOD):
    """Study compute_bb: SMA and population std (ddof=0)."""
    n = len(close)
    sma = [None] * n
    std = [None] * n
    for t in range(period - 1, n):
        window = close[t - period + 1:t + 1]
        if not all(_finite(v) for v in window):
            continue
        m = sum(window) / period
        ss = sum((v - m) ** 2 for v in window)
        sma[t] = m
        std[t] = math.sqrt(ss / period)
    return sma, std


def macd_hist(close):
    ef = ema(close, MACD_FAST)
    es = ema(close, MACD_SLOW)
    line = [ef[t] - es[t] if _finite(ef[t]) and _finite(es[t]) else None for t in range(len(close))]
    sig = ema(line, MACD_SIG)
    return [line[t] - sig[t] if _finite(line[t]) and _finite(sig[t]) else None for t in range(len(close))]


def wilder_atr(high, low, close, period=ATR_PERIOD):
    """Study compute_wilder_atr (starts at index 1, resets on NaN)."""
    n = len(close)
    atr = [None] * n
    tr_sum = 0.0
    cnt = 0
    val = None
    for t in range(1, n):
        h, l, pc = high[t], low[t], close[t - 1]
        if not (_finite(h) and _finite(l) and _finite(pc)):
            tr_sum = 0.0
            cnt = 0
            val = None
            continue
        tr = max(h - l, max(abs(h - pc), abs(l - pc)))
        if val is None:
            tr_sum += tr
            cnt += 1
            if cnt == period:
                val = tr_sum / period
                atr[t] = val
        else:
            val = (val * (period - 1) + tr) / period
            atr[t] = val
    return atr


def rsi(close, period=RSI_PERIOD):
    """Study compute_rsi (Wilder)."""
    n = len(close)
    out = [None] * n
    g_sum = l_sum = 0.0
    cnt = 0
    avg_g = avg_l = None
    for t in range(1, n):
        c0, c1 = close[t - 1], close[t]
        if not (_finite(c0) and _finite(c1)):
            g_sum = l_sum = 0.0
            cnt = 0
            avg_g = avg_l = None
            continue
        diff = c1 - c0
        g = diff if diff > 0.0 else 0.0
        l = -diff if diff < 0.0 else 0.0
        if avg_g is None:
            g_sum += g
            l_sum += l
            cnt += 1
            if cnt == period:
                avg_g = g_sum / period
                avg_l = l_sum / period
                out[t] = 100.0 if avg_l == 0.0 else 100.0 - 100.0 / (1.0 + avg_g / avg_l)
        else:
            avg_g = (avg_g * (period - 1) + g) / period
            avg_l = (avg_l * (period - 1) + l) / period
            out[t] = 100.0 if avg_l == 0.0 else 100.0 - 100.0 / (1.0 + avg_g / avg_l)
    return out


def resample_4h(candles_1h):
    """4h candles from 1h candles, like pandas resample('4h') on open time (UTC aligned).

    Buckets with no candle are absent. A bucket is complete when its last hour
    (open = bucket + 3h) is present.
    """
    buckets = {}
    for c in candles_1h:
        b = c["t"] - (c["t"] % FOUR_H_MS)
        cur = buckets.get(b)
        if cur is None:
            buckets[b] = {"t": b, "o": c["o"], "h": c["h"], "l": c["l"], "c": c["c"], "last_t": c["t"]}
        else:
            cur["h"] = max(cur["h"], c["h"])
            cur["l"] = min(cur["l"], c["l"])
            if c["t"] >= cur["last_t"]:
                cur["c"] = c["c"]
                cur["last_t"] = c["t"]
    return [buckets[b] for b in sorted(buckets)]


def prepare(candles_1h):
    """Indicators for one coin from its closed 1h candles (sorted, deduped)."""
    candles = sorted({c["t"]: c for c in candles_1h}.values(), key=lambda c: c["t"])
    close = [c["c"] for c in candles]
    c4 = resample_4h(candles)
    sma4, std4 = bollinger([c["c"] for c in c4])
    return {
        "candles": candles,
        "by_t": {c["t"]: i for i, c in enumerate(candles)},
        "hist": macd_hist(close),
        "rsi": rsi(close),
        "c4": c4,
        "c4_t": [c["t"] for c in c4],
        "sma4": sma4,
        "std4": std4,
        "atr4": wilder_atr([c["h"] for c in c4], [c["l"] for c in c4], [c["c"] for c in c4]),
    }


def closed4h_index(prep, t_1h):
    """Index of the latest 4h candle strictly closed at the close of 1h bar t_1h.

    Study: ts4 + 4h <= ts + 1h, i.e. ts4 <= ts - 3h. Only complete buckets count.
    """
    import bisect
    target = t_1h - 3 * HOUR_MS
    k = bisect.bisect_right(prep["c4_t"], target) - 1
    while k >= 0 and prep["c4"][k]["last_t"] < prep["c4"][k]["t"] + 3 * HOUR_MS:
        k -= 1
    return k


def _macd_falling(hist, t):
    if t < 1:
        return False
    h1, h0 = hist[t], hist[t - 1]
    return _finite(h1) and _finite(h0) and h1 < h0


def short_signal(prep, s):
    """True plus context when closed 1h bar index s confirms a short. s is the 2nd confirming bar."""
    candles = prep["candles"]
    if prep.get("no_signals"):
        return None
    if s < 2 or s >= len(candles):
        return None
    # consecutive hours are required for s-2..s (a gap breaks the study's positional lookback)
    if candles[s]["t"] - candles[s - 1]["t"] != HOUR_MS or candles[s - 1]["t"] - candles[s - 2]["t"] != HOUR_MS:
        return None
    k4 = closed4h_index(prep, candles[s]["t"])
    if k4 < 1:
        return None
    av4 = prep["atr4"][k4]
    m4 = prep["sma4"][k4]
    sd4 = prep["std4"][k4]
    if not (_finite(av4) and av4 > 0.0 and _finite(m4) and _finite(sd4)):
        return None
    bar4 = prep["c4"][k4]
    if not (sd4 > 1e-12 and bar4["h"] >= m4 + BB_MULT * sd4):
        return None
    hist = prep["hist"]
    if not (_macd_falling(hist, s) and _macd_falling(hist, s - 1)):
        return None
    c_cur, c_prev, c_prev2 = candles[s]["c"], candles[s - 1]["c"], candles[s - 2]["c"]
    if not (c_cur < c_prev and c_prev < c_prev2):
        return None
    r1, r0 = prep["rsi"][s], prep["rsi"][s - 1]
    if not (_finite(r1) and _finite(r0) and r1 > RSI_SHORT_MIN and r1 < r0):
        return None
    return {"atr": av4, "signal_t": candles[s]["t"], "k4_t": bar4["t"], "rsi": r1}


def size_for(entry, stop, risk_usd=RISK_USD):
    dist = abs(stop - entry)
    if dist <= 0:
        return 0.0
    return risk_usd / dist


def _row(status, coin):
    row = {k: "" for k in paper.TRADE_FIELDS}
    row["status"] = status
    row["coin"] = coin
    row["side"] = "short"
    return row


def _close_row(pos, exit_px, exit_t, reason, funding_points, mark_exit=None):
    acct = paper.account(pos, exit_px, exit_t, funding_points)
    row = _row("closed", pos["coin"])
    row.update({
        "signal_time": paper.iso(pos.get("signal_t")),
        "entry_time": paper.iso(pos.get("entry_t")),
        "exit_time": paper.iso(exit_t),
        "entry": paper.csv_num(pos["entry"]),
        "exit": paper.csv_num(exit_px),
        "stop": paper.csv_num(pos["stop"]),
        "atr": paper.csv_num(pos.get("atr")),
        "size_coins": paper.csv_num(pos["size"]),
        "notional": paper.csv_num(pos["size"] * pos["entry"]),
        "risk_usd": paper.csv_num(pos["risk_usd"]),
        "gross_pnl": paper.csv_num(acct["gross_pnl"]),
        "fees": paper.csv_num(acct["fees"]),
        "funding_pnl": paper.csv_num(acct["funding_pnl"]) if acct["funding_ok"] else "",
        "net_pnl": paper.csv_num(acct["net_pnl"]),
        "r": paper.csv_num(acct["r"]),
        "exit_reason": reason,
        "mark_entry": paper.csv_num(pos.get("mark_entry")),
        "mark_exit": paper.csv_num(mark_exit),
        "funding_ok": "1" if acct["funding_ok"] else "0",
    })
    return row


def _open(coin, px, fill_t, spec, mark=None, ref=None):
    """Relative stop distance = SL_ATR * (signal-candle ATR) / reference price (frozen rules)."""
    atr = spec["atr"]
    base = ref if (ref and ref > 0) else px
    rel = SL_ATR * atr / base
    stop = px * (1.0 + rel)
    tp = px * (1.0 - TP_R * rel)
    return {
        "coin": coin,
        "side": "short",
        "entry": px,
        "stop": stop,
        "initial_stop": stop,
        "tp": tp,
        "atr": atr,
        "signal_t": spec.get("signal_t"),
        "entry_t": fill_t,
        "size": size_for(px, stop),
        "risk_usd": RISK_USD,
        "mark_entry": mark,
        "hold_bars": 0,
        "last_checked_t": None,
        "bn_ref": ref,
        "rel_stop": rel,
    }


def attach_exec(prep, hl_candles):
    """Signal indicators come from Binance candles; execution prices from Hyperliquid."""
    prep["exec"] = {c["t"]: c for c in hl_candles or []}
    return prep


def step(series, book, *, process_from, latest_closed, forming_t=None, forming_opens=None,
         marks=None, universe=UNIVERSE, funding=None, allow_entries=True, ledger=None):
    """Advance the book over closed 1h bars process_from..latest_closed, then the forming open.

    Mirrors the study loop order on each bar b: time exit at open, entry at open from the
    signal on bar b-1, then intrabar SL/TP on bar b.
    """
    import copy
    positions = {p["coin"]: copy.deepcopy(p) for p in (book.get("positions") or [])}
    pending = {p["coin"]: copy.deepcopy(p) for p in (book.get("pending_entries") or [])}
    if not allow_entries:
        pending = {}
    rows = []
    marks = marks or {}
    forming_opens = forming_opens or {}
    order = {c: i for i, c in enumerate(universe)}
    coins = list(universe) + [c for c in list(positions) + list(pending) if c not in order]

    def fund(coin):
        if funding is None:
            return None
        return funding.get(coin, [])

    def bar_at(coin, t):
        """Execution candle: Hyperliquid when attached, else the signal candle."""
        prep = series.get(coin)
        if not prep:
            return None
        ex = prep.get("exec")
        if ex is not None:
            return ex.get(t)
        i = prep["by_t"].get(t)
        return None if i is None else prep["candles"][i]

    def ref_at(coin, b):
        """Binance reference: open of the entry candle, else close of the signal candle."""
        prep = series.get(coin)
        if not prep or prep.get("exec") is None:
            return None
        i = prep["by_t"].get(b)
        if i is not None and prep["candles"][i]["o"] > 0:
            return prep["candles"][i]["o"]
        j = prep["by_t"].get(b - HOUR_MS)
        if j is not None:
            return prep["candles"][j]["c"]
        return None

    def close(coin, px, exit_t, reason):
        pos = positions.pop(coin)
        row = bp.fee_adjust_row(_close_row(pos, px, exit_t, reason, fund(coin), marks.get(coin)))
        rows.append(row)
        if ledger is not None:
            ledger.on_close(row)

    def skip(coin, b, px, sig, reason):
        row = _row(reason, coin)
        row.update({
            "signal_time": paper.iso(sig.get("signal_t")),
            "entry_time": paper.iso(b),
            "entry": paper.csv_num(px),
            "stop": paper.csv_num(px * (1.0 + SL_ATR * sig["atr"] / px)),
            "atr": paper.csv_num(sig["atr"]),
            "risk_usd": paper.csv_num(RISK_USD),
            "exit_reason": reason,
        })
        rows.append(row)
        if ledger is not None:
            ledger.note_skip(reason)

    def gate(coin, b, px, sig, ref):
        """Build the position or record why it is skipped. Returns position or None."""
        pos = _open(coin, px, b, sig, marks.get(coin), ref)
        if pos["tp"] <= 0:
            return None
        if ledger is not None:
            why = ledger.entry_block(list(positions.values()), pos["size"] * px)
            if why:
                skip(coin, b, px, sig, why)
                return None
        elif len(positions) >= MAX_POSITIONS:
            skip(coin, b, px, sig, "skipped_cap")
            return None
        return pos

    def try_entry(coin, b, px, fill_t):
        """Signal on the closed bar before b (b-1) opens a short at px."""
        if not allow_entries or coin in positions or coin not in universe:
            return False
        prep = series.get(coin)
        if not prep:
            return False
        s = prep["by_t"].get(b - HOUR_MS)
        if s is None:
            return False
        sig = short_signal(prep, s)
        if not sig:
            return False
        ref = ref_at(coin, b)
        if prep.get("exec") is not None and not ref:
            return False  # Binance reference missing: skip the new signal
        pos = gate(coin, fill_t, px, sig, ref)
        if pos is None:
            return False
        positions[coin] = pos
        return True

    def process_bar(b):
        if ledger is not None:
            ledger.start_bar(b)
        # exits and entries at the open, in universe order
        for coin in sorted(set(list(positions) + list(universe)), key=lambda c: order.get(c, 10 ** 9)):
            bar = bar_at(coin, b)
            pos = positions.get(coin)
            if pos is not None:
                if bar is None:
                    prep = series.get(coin) or {}
                    if prep.get("exec") is not None:
                        continue  # Hyperliquid candle missing: keep managing on the next run
                    # missing candle: study closes on missing data at the bar open; use last close
                    prev = [c for c in prep.get("candles") or [] if c["t"] < b]
                    if prev:
                        close(coin, prev[-1]["c"], b, "missing")
                    continue
                if int(pos.get("hold_bars") or 0) >= MAX_HOLD_BARS:
                    close(coin, bar["o"], b, "time")
                    pos = None
            pend = pending.get(coin)
            if pend is not None and int(pend.get("fill_t") or 0) < b:
                pending.pop(coin, None)  # stale pending entry
                pend = None
            if pos is None and pend is not None and pend.get("fill_t") == b:
                pending.pop(coin, None)
                if allow_entries and bar is not None and coin in universe and coin not in positions:
                    ref = ref_at(coin, b)
                    prep = series.get(coin) or {}
                    if not (prep.get("exec") is not None and not ref):
                        pos = gate(coin, b, bar["o"], pend, ref)
                        if pos is not None:
                            positions[coin] = pos
            elif pos is None and bar is not None:
                try_entry(coin, b, bar["o"], b)
        for coin in list(positions):
            pos = positions[coin]
            bar = bar_at(coin, b)
            if bar is None:
                continue
            if pos.get("last_checked_t") is not None and b <= pos["last_checked_t"]:
                continue
            if b < pos["entry_t"]:
                continue
            o, h, l = bar["o"], bar["h"], bar["l"]
            if h >= pos["stop"]:
                close(coin, o if o > pos["stop"] else pos["stop"], b if o > pos["stop"] else b + HOUR_MS, "stop")
            elif l <= pos["tp"]:
                close(coin, o if o < pos["tp"] else pos["tp"], b if o < pos["tp"] else b + HOUR_MS, "tp")
            else:
                pos["hold_bars"] = int(pos.get("hold_bars") or 0) + 1
                pos["last_checked_t"] = b
        if ledger is not None:
            m = {}
            for coin in positions:
                bar = bar_at(coin, b)
                if bar is not None:
                    m[coin] = bar["c"]
            ledger.mark_bar(b + HOUR_MS, list(positions.values()), m)

    if process_from is not None and latest_closed is not None and process_from <= latest_closed:
        t = int(process_from)
        while t <= int(latest_closed):
            process_bar(t)
            t += HOUR_MS

    # Forming bar: entries at its open (time exits too). SL/TP waits for its close.
    if forming_t is not None and latest_closed is not None and forming_t == latest_closed + HOUR_MS:
        if ledger is not None:
            ledger.start_bar(forming_t)
        for coin in sorted(set(list(positions) + list(universe)), key=lambda c: order.get(c, 10 ** 9)):
            px = forming_opens.get(coin)
            pos = positions.get(coin)
            if pos is not None and px and int(pos.get("hold_bars") or 0) >= MAX_HOLD_BARS:
                close(coin, px, forming_t, "time")
                pos = None
            if pos is None and px and coin not in positions:
                try_entry(coin, forming_t, px, forming_t)
        # No forming open yet: remember the signal as pending for the next run.
        if allow_entries:
            for coin in universe:
                if coin in positions or coin in pending or forming_opens.get(coin):
                    continue
                prep = series.get(coin)
                if not prep:
                    continue
                s = prep["by_t"].get(latest_closed)
                if s is None:
                    continue
                sig = short_signal(prep, s)
                if sig:
                    pending[coin] = {"coin": coin, "fill_t": forming_t, "atr": sig["atr"],
                                     "signal_t": sig["signal_t"], "side": "short"}

    return {
        "positions": [positions[c] for c in sorted(positions)],
        "pending_entries": [pending[c] for c in sorted(pending)],
        "pending_exits": [],
        "rows": rows,
        "events": [],  # silent book
    }


def run(closed_1h, forming_1h, listed, delisted, now_ms, marks=None, fetch_funding=None, binance_1h=None):
    """binance_1h: dict coin -> Binance USDT-M 1h candles (signal candles, frozen rules).

    None keeps the legacy behaviour (signals on the candles passed in closed_1h), used by
    the parity tests. When a dict is given, a coin missing from it opens no new signals.
    """
    """One paper pass for bb_upper_short. Returns (events=[], changed, log line).

    closed_1h / forming_1h: dict coin -> closed 1h candles / forming 1h candle.
    Never emits events: the book is silent.
    """
    book = paper.load_book(BOOK)
    book["silent"] = True
    book["config_id"] = CONFIG_ID
    book["data_source"] = "hyperliquid_1h" if binance_1h is None else "binance_1h+hyperliquid_exec"
    book["frozen_rules_version"] = bp.FROZEN_RULES_VERSION
    active = [c for c in UNIVERSE if c in listed and c not in delisted]
    for c in UNIVERSE:
        if c not in active:
            paper.log(f"{BOOK}: {c} no listado o deslistado; se omite")
    needed = set(active) | {p["coin"] for p in book.get("positions") or []}
    series = {}
    missing_bn = []
    for coin in sorted(needed):
        candles = closed_1h.get(coin)
        if binance_1h is None:
            if candles:
                series[coin] = prepare(candles)
            elif any(p["coin"] == coin for p in book.get("positions") or []):
                paper.log(f"{BOOK}: {coin} sin velas; la posición abierta sigue en el libro")
            continue
        bn = [c for c in (binance_1h.get(coin) or []) if c["t"] + HOUR_MS <= now_ms]
        if bn:
            series[coin] = attach_exec(prepare(bn), candles)
        else:
            if coin in active:
                missing_bn.append(coin)
            if candles:
                # manage open positions on Hyperliquid candles; no new signals without Binance
                prep = prepare(candles)
                prep["exec"] = {c["t"]: c for c in candles}
                prep["no_signals"] = True
                series[coin] = prep
    if missing_bn:
        paper.log(f"{BOOK}: sin datos Binance para {', '.join(missing_bn)}; sus señales nuevas se omiten")
    expected = paper.latest_closed_open(now_ms, HOUR_MS)
    latest = None
    if any(expected in prep["by_t"] for prep in series.values()):
        latest = expected
    else:
        prior = [max(t for t in prep["by_t"] if t <= expected) for prep in series.values() if any(t <= expected for t in prep["by_t"])]
        latest = max(prior) if prior else None
    last = book.get("last_processed_open_ms")
    pending = book.get("pending_entries") or []
    if latest is None and not pending:
        # No closed candles: leave the stored book untouched.
        return [], False, f"{BOOK} (silencioso): sin velas cerradas"
    if last is None:
        process_from = latest
        new_bars = 1 if latest is not None else 0
    else:
        process_from = int(last) + HOUR_MS
        new_bars = 0 if latest is None or process_from > latest else int((latest - process_from) / HOUR_MS) + 1
    if new_bars <= 0 and not pending:
        return [], False, f"{BOOK} (silencioso): al dia ({paper.iso(latest)})"
    if last is not None and series:
        earliest = min(min(prep["by_t"]) for prep in series.values() if prep["by_t"])
        if process_from < earliest:
            paper.log(f"{BOOK}: hueco de velas; solo se revisan las velas que hay")
            process_from = earliest
    # funding for open positions and positions that may close in this pass
    funding = None
    coins_f = {p["coin"] for p in book.get("positions") or []}
    if coins_f:
        funding = {}
        starts = [p["entry_t"] for p in book.get("positions") or [] if p.get("entry_t")]
        start = min(starts) if starts else now_ms
        for coin in sorted(coins_f):
            try:
                funding[coin] = (fetch_funding or paper.fetch_funding)(coin, start, now_ms)
            except Exception:
                paper.log(f"{BOOK} funding {coin}: no se pudo leer; el R de esta pasada no lo incluye")
                funding[coin] = None
    boundary = now_ms - (now_ms % HOUR_MS)
    forming_opens = {c: forming_1h[c]["o"] for c in needed if c in forming_1h and forming_1h[c] and forming_1h[c].get("o")}
    # universe for entries: active coins; open positions on inactive coins are still managed
    ledger = bp.load_ledger(BOOK, book)
    result = step(
        series, book, process_from=process_from, latest_closed=latest, forming_t=boundary,
        forming_opens=forming_opens, marks=marks or {}, universe=active, funding=funding,
        ledger=ledger,
    )
    book["positions"] = result["positions"]
    book["portfolio"] = ledger.state()
    if book["portfolio"]["review"]["flags"]:
        paper.log(f"{BOOK}: criterios de revision marcados (solo registro): {book['portfolio']['review']['flags']}")
    book["pending_entries"] = result["pending_entries"]
    book["pending_exits"] = []
    if new_bars > 0 and latest is not None:
        book["last_processed_open_ms"] = latest
    book["last_run"] = paper.iso(now_ms)
    paper.save_book(BOOK, book)
    if result["rows"]:
        paper.write_trades(BOOK, result["rows"])
    closed = sum(1 for r in result["rows"] if r["status"] == "closed")
    opened = sum(1 for r in result["rows"] if r["status"] == "skipped_cap")
    line = (
        f"{BOOK} (silencioso) vela={paper.iso(latest)} abiertas={len(result['positions'])} "
        f"cierres={closed} skipped_cap={opened}"
    )
    paper.log(line)
    return [], True, line
