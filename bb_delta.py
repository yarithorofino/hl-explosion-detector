#!/usr/bin/env python3
"""Silent paper books bb_delta_majors and bb_delta_pool (intrabar 4h BB + 1h MACD/RSI + volume delta).

Study: /workspace/seg-invest/bb_intrabar_delta_study (31 Dec 2026), engine intrabar_engine.py.
  bb_delta_majors = majors|short|combo_macd1h_delta|bb2.5|sl2.0|rr3   (BTC ETH SOL BNB XRP ADA)
  bb_delta_pool   = pooled_crypto|short|combo_macd1h_delta|bb2.5|sl3.0|rr2 (30 crypto pairs)

Rule, mirrored from _sim_coin_intrabar_15m + _check_trigger(mode 7), SHORT only:
- Signal on a closed 15m bar s. The in-progress 4h candle is rebuilt from the 15m bars of
  its bucket up to s; partial BB(20, 2.5 sigma) and ATR14 use closed prior 4h candles plus
  that partial candle. Upper-band touch: partial high >= upper on s or on s-1.
- Last closed 1h candle k1 at the close of s: MACD(12,26,9) histogram falling twice
  (h[k1] < h[k1-1] < h[k1-2]), RSI14[k1-1] > 65 and RSI14[k1] < RSI14[k1-1].
- Volume delta (Binance USDT-M 15m): delta_z[s] <= -0.5 (causal 24h z-score of
  delta = 2*taker_buy - volume) and 1h CVD falling (cvd4[s] < cvd4[s-1]).
- Entry at the open of the next 15m bar. SL = entry + sl*ATR(partial 4h at s);
  TP = entry - rr*sl*ATR. SL/TP checked on 15m bars from the entry bar; SL wins ties;
  gaps fill at the open. Time exit at the open after 768 15m bars (8 days).
- One position per coin.

Live data: prices, fills and price indicators from Hyperliquid 15m candles; volume delta
from Binance USDT-M public klines (field taker_buy_base_volume). If Binance data is missing
for a coin, its new signals are skipped and the gap is logged; exits are still managed.

Cadence: the paper workflow runs hourly. Each run replays every 15m step closed since the
last processed step, in order, using only data closed at that step (no lookahead). Fills use
the study's 15m opens, so prices are the same; only the recording is delayed (up to ~1h).

SILENT: never returns webhook events, never posts, never calls any order webhook.
"""
import json
import math
import urllib.error
import urllib.request

import bb_portfolio as bp
import bb_upper_short as bu
import paper

M15 = 15 * 60 * 1000
HOUR_MS = paper.HOUR_MS
FOUR_H_MS = paper.FOUR_H_MS
BB_PERIOD = 20
BB_MULT = 2.5
MAX_HOLD_15M = 768
DELTA_Z_MAX = -0.5
Z_WIN = 96
FETCH_BARS_15M = 4900  # HL candleSnapshot keeps the most recent ~5000 candles
BINANCE_URL = "https://data-api.binance.vision/api/v3/klines"
BINANCE_LIMIT = 1000  # Binance Spot /api/v3/klines max limit per request
HL_INFO_URL = getattr(paper, "HL_URL", "https://api.hyperliquid.xyz/info")
UNSUPPORTED_SPOT_COINS = frozenset({"POPCAT", "FARTCOIN"})

POOL = tuple(bu.UNIVERSE)
MAJORS = ("BTC", "ETH", "SOL", "BNB", "XRP", "ADA")
MEMES = ("DOGE", "kPEPE", "kBONK", "WIF", "kSHIB", "kFLOKI", "POPCAT", "BOME", "FARTCOIN", "MEME")
ADX_MAX = 25.0

BOOKS = {
    "bb_delta_majors": {
        "config_id": "majors|short|combo_macd1h_delta|bb2.5|sl2.0|rr3",
        "universe": MAJORS, "sl_atr": 2.0, "rr": 3.0, "max_positions": bp.MAX_POSITIONS,
    },
    "bb_delta_pool": {
        "config_id": "pooled_crypto|short|combo_macd1h_delta|bb2.5|sl3.0|rr2",
        "universe": POOL, "sl_atr": 3.0, "rr": 2.0, "max_positions": bp.MAX_POSITIONS,
    },
    "bb_delta_adx_memes": {
        "config_id": "memes|short|adx_lt25|fixed_rr2|sl3.0",
        "universe": MEMES, "sl_atr": 3.0, "rr": 2.0, "max_positions": 10, "adx_max": ADX_MAX,
    },
}
BINANCE_SYMBOL = {c: c + "USDT" for c in POOL if c not in UNSUPPORTED_SPOT_COINS}
BINANCE_SYMBOL.update({"kPEPE": "PEPEUSDT", "kBONK": "BONKUSDT",
                       "kSHIB": "SHIBUSDT", "kFLOKI": "FLOKIUSDT"})
RISK_USD = paper.RISK_USD

_finite = bu._finite


def build_grid(candles, start_t, end_t):
    """Align candles to the 15m grid [start_t, end_t]; missing slots are None."""
    by_t = {int(c["t"]): c for c in candles}
    n = int((end_t - start_t) // M15) + 1
    return [by_t.get(start_t + i * M15) for i in range(max(n, 0))]


def partial_4h(grid, start_t, with_adx=False):
    """Port of build_partial_4h_indicators: partial H/L, ATR, BB sma/std at each 15m slot."""
    T = len(grid)
    H4p = [None] * T; L4p = [None] * T; atr4p = [None] * T
    sma4p = [None] * T; std4p = [None] * T
    bb_buf = [None] * 19
    bb_cnt = 0
    prev_c4 = None
    atr_val = None; atr_sum = 0.0; atr_cnt = 0
    cur_b = None
    b_has = False
    b_h = None; b_l = None; b_c = None
    for t in range(T):
        ts = start_t + t * M15
        bk = ts - (ts % FOUR_H_MS)
        if bk != cur_b:
            cur_b = bk
            b_has = False
            b_h = None; b_l = None; b_c = None
        c = grid[t]
        if c is not None:
            o, h, l, cl = c["o"], c["h"], c["l"], c["c"]
            if _finite(o) and _finite(h) and _finite(l) and _finite(cl):
                if not b_has:
                    b_h = h; b_l = l; b_c = cl; b_has = True
                else:
                    if h > b_h: b_h = h
                    if l < b_l: b_l = l
                    b_c = cl
        if b_has:
            H4p[t] = b_h; L4p[t] = b_l
            if bb_cnt == 19:
                s = b_c + sum(bb_buf)
                m = s / 20.0
                ss = (b_c - m) ** 2 + sum((x - m) ** 2 for x in bb_buf)
                sma4p[t] = m
                std4p[t] = math.sqrt(ss / 20.0)
            if _finite(prev_c4):
                tr = max(b_h - b_l, max(abs(b_h - prev_c4), abs(b_l - prev_c4)))
                if _finite(atr_val):
                    atr4p[t] = (atr_val * 13.0 + tr) / 14.0
                elif atr_cnt == 13:
                    atr4p[t] = (atr_sum + tr) / 14.0
        if (ts % FOUR_H_MS) == FOUR_H_MS - M15:  # bucket end
            if b_has:
                if bb_cnt < 19:
                    bb_buf[bb_cnt] = b_c
                    bb_cnt += 1
                else:
                    bb_buf = bb_buf[1:] + [b_c]
                if _finite(prev_c4):
                    tr = max(b_h - b_l, max(abs(b_h - prev_c4), abs(b_l - prev_c4)))
                    if not _finite(atr_val):
                        atr_sum += tr
                        atr_cnt += 1
                        if atr_cnt == 14:
                            atr_val = atr_sum / 14.0
                    else:
                        atr_val = (atr_val * 13.0 + tr) / 14.0
                prev_c4 = b_c
            else:
                bb_cnt = 0
                prev_c4 = None
                atr_val = None; atr_sum = 0.0; atr_cnt = 0
    adx4p = partial_adx(grid, start_t) if with_adx else None
    return {"H4p": H4p, "L4p": L4p, "atr4p": atr4p, "sma4p": sma4p, "std4p": std4p, "adx4p": adx4p}


def partial_adx(grid, start_t):
    """Port of proposals_engine.build_extra_partial_4h_indicators partial ADX(14).

    Wilder ADX on the partial 4h candle: one provisional update from the state of the
    previously closed 4h candles; state committed only at the end of the 4h bucket.
    """
    T = len(grid)
    out = [None] * T
    prev_h4 = prev_l4 = prev_c4 = None
    n_tr = 0
    tr_sum = pdm_sum = mdm_sum = 0.0
    tr_sm = pdm_sm = mdm_sm = None
    dx_buf = []
    adx_sm = None
    cur_b = None
    bh = bl = bc = None

    def trdm(bh, bl):
        tr = max(bh - bl, abs(bh - prev_c4), abs(bl - prev_c4))
        up = bh - prev_h4
        dn = prev_l4 - bl
        pdm = up if (up > dn and up > 0.0) else 0.0
        mdm = dn if (dn > up and dn > 0.0) else 0.0
        return tr, pdm, mdm

    for t in range(T):
        ts = start_t + t * M15
        bk = ts - (ts % FOUR_H_MS)
        if bk != cur_b:
            cur_b = bk
            bh = bl = bc = None
        c = grid[t]
        if c is not None and _finite(c["h"]) and _finite(c["l"]) and _finite(c["c"]):
            bh = c["h"] if bh is None or c["h"] > bh else bh
            bl = c["l"] if bl is None or c["l"] < bl else bl
            bc = c["c"]
        if bc is None:
            continue
        p_tr, p_pdm, p_mdm = tr_sm, pdm_sm, mdm_sm
        p_adx = adx_sm
        cur_dx = None
        have_prev = _finite(prev_c4) and _finite(prev_h4) and _finite(prev_l4)
        if have_prev:
            tr, pdm, mdm = trdm(bh, bl)
            if not _finite(tr_sm):
                if n_tr + 1 == 14:
                    p_tr = (tr_sum + tr) / 14.0
                    p_pdm = (pdm_sum + pdm) / 14.0
                    p_mdm = (mdm_sum + mdm) / 14.0
            else:
                p_tr = (tr_sm * 13.0 + tr) / 14.0
                p_pdm = (pdm_sm * 13.0 + pdm) / 14.0
                p_mdm = (mdm_sm * 13.0 + mdm) / 14.0
            if _finite(p_tr) and p_tr > 1e-12:
                dip = 100.0 * p_pdm / p_tr
                dim = 100.0 * p_mdm / p_tr
                den = dip + dim
                cur_dx = (100.0 * abs(dip - dim) / den) if den > 1e-12 else 0.0
                if not _finite(adx_sm):
                    if len(dx_buf) + 1 == 14:
                        p_adx = (cur_dx + sum(dx_buf[:13])) / 14.0
                else:
                    p_adx = (adx_sm * 13.0 + cur_dx) / 14.0
        out[t] = p_adx
        if (ts % FOUR_H_MS) == FOUR_H_MS - M15:
            if have_prev:
                tr, pdm, mdm = trdm(bh, bl)
                if not _finite(tr_sm):
                    tr_sum += tr; pdm_sum += pdm; mdm_sum += mdm
                    n_tr += 1
                    if n_tr == 14:
                        tr_sm = tr_sum / 14.0
                        pdm_sm = pdm_sum / 14.0
                        mdm_sm = mdm_sum / 14.0
                else:
                    tr_sm = (tr_sm * 13.0 + tr) / 14.0
                    pdm_sm = (pdm_sm * 13.0 + pdm) / 14.0
                    mdm_sm = (mdm_sm * 13.0 + mdm) / 14.0
                if _finite(tr_sm) and tr_sm > 1e-12:
                    dip = 100.0 * pdm_sm / tr_sm
                    dim = 100.0 * mdm_sm / tr_sm
                    den = dip + dim
                    dx = (100.0 * abs(dip - dim) / den) if den > 1e-12 else 0.0
                    if not _finite(adx_sm):
                        dx_buf.append(dx)
                        if len(dx_buf) == 14:
                            adx_sm = sum(dx_buf) / 14.0
                    else:
                        adx_sm = (adx_sm * 13.0 + dx) / 14.0
            prev_h4, prev_l4, prev_c4 = bh, bl, bc
    return out


def hourly_closes(grid, start_t):
    """1h closes from 15m: close of the last slot (:45) of each hour, None if missing."""
    out_t, out_c = [], []
    for t in range(len(grid)):
        ts = start_t + t * M15
        if ts % HOUR_MS == HOUR_MS - M15:
            out_t.append(ts - (HOUR_MS - M15))
            c = grid[t]
            out_c.append(c["c"] if c is not None else None)
    return out_t, out_c


def delta_features(bn_grid):
    """Port of compute_delta_features (delta, cvd4, delta_z) on Binance 15m volume."""
    T = len(bn_grid)
    delta = [None] * T
    for t in range(T):
        c = bn_grid[t]
        if c is not None and _finite(c.get("v")) and _finite(c.get("tb")):
            delta[t] = 2.0 * c["tb"] - c["v"]
    cvd4 = [None] * T
    for t in range(3, T):
        win = delta[t - 3:t + 1]
        if all(_finite(d) for d in win):
            cvd4[t] = sum(win)
    delta_z = [None] * T
    run_s = run_ss = 0.0
    run_cnt = 0
    for t in range(T):
        d = delta[t]
        if _finite(d):
            run_s += d; run_ss += d * d; run_cnt += 1
        if t >= Z_WIN:
            old = delta[t - Z_WIN]
            if _finite(old):
                run_s -= old; run_ss -= old * old; run_cnt -= 1
        if run_cnt >= Z_WIN // 2 and _finite(d):
            m = run_s / run_cnt
            var = run_ss / run_cnt - m * m
            delta_z[t] = (d - m) / math.sqrt(var) if var > 1e-24 else 0.0
    return delta, cvd4, delta_z


def prepare(hl_15m, bn_15m, start_t, end_t, with_adx=False):
    """Indicators for one coin on the 15m grid start_t..end_t.

    bn_15m None means Binance data unavailable: delta arrays are all None, so no signal.
    """
    grid = build_grid(hl_15m, start_t, end_t)
    p = partial_4h(grid, start_t, with_adx=with_adx)
    h_t, h_c = hourly_closes(grid, start_t)
    p.update({
        "grid": grid,
        "start_t": start_t,
        "T": len(grid),
        "h1_t": h_t,
        "h1_index": {t: i for i, t in enumerate(h_t)},
        "hist1h": bu.macd_hist(h_c),
        "rsi1h": bu.rsi(h_c, 14),
    })
    if bn_15m is None:
        p["delta_z"] = [None] * len(grid)
        p["cvd4"] = [None] * len(grid)
        p["bn_ok"] = False
    else:
        bn_grid = build_grid(bn_15m, start_t, end_t)
        p["bn_ref"] = [(c["o"] if c is not None and _finite(c.get("o")) else None) for c in bn_grid]
        p["bn_close"] = [(c["c"] if c is not None and _finite(c.get("c")) else None) for c in bn_grid]
        _d, cvd4, dz = delta_features(bn_grid)
        p["cvd4"] = cvd4
        p["delta_z"] = dz
        p["bn_ok"] = True
    return p


def k1_of(prep, s):
    """Index of the last closed 1h candle at the close of slot s (study: (s-3)//4 on aligned grid)."""
    ts = prep["start_t"] + s * M15
    close_ms = ts + M15
    hour_open = close_ms - (close_ms % HOUR_MS) - HOUR_MS
    return prep["h1_index"].get(hour_open, -1)


def short_signal(prep, s, adx_max=None):
    if s < 8 or s >= prep["T"]:
        return None
    av = prep["atr4p"][s]; m4 = prep["sma4p"][s]; s4 = prep["std4p"][s]
    hp = prep["H4p"][s]; lp = prep["L4p"][s]
    if not (_finite(av) and av > 0.0 and _finite(m4) and _finite(s4) and _finite(hp) and _finite(lp)):
        return None
    upper = m4 + BB_MULT * s4
    m4p, s4p, hpp = prep["sma4p"][s - 1], prep["std4p"][s - 1], prep["H4p"][s - 1]
    touch = (hp >= upper) or (_finite(m4p) and _finite(s4p) and _finite(hpp) and hpp >= m4p + BB_MULT * s4p)
    if not touch:
        return None
    k1 = k1_of(prep, s)
    if k1 < 2:
        return None
    hh = prep["hist1h"]; rr = prep["rsi1h"]
    h0, h1, h2 = hh[k1], hh[k1 - 1], hh[k1 - 2]
    r0, r1 = rr[k1], rr[k1 - 1]
    dz = prep["delta_z"][s]; c0 = prep["cvd4"][s]; c1 = prep["cvd4"][s - 1]
    if not all(_finite(x) for x in (h0, h1, h2, r0, r1, dz, c0, c1)):
        return None
    if adx_max is not None:
        adx = (prep.get("adx4p") or [None] * prep["T"])[s]
        if not (_finite(adx) and adx < adx_max):
            return None
    if (h0 < h1) and (h1 < h2) and (r1 > 65.0) and (r0 < r1) and (dz <= DELTA_Z_MAX) and (c0 < c1):
        return {"atr": av, "signal_t": prep["start_t"] + s * M15, "delta_z": dz}
    return None


def _row(status, coin):
    row = {k: "" for k in paper.TRADE_FIELDS}
    row["status"] = status
    row["coin"] = coin
    row["side"] = "short"
    return row


def _open(coin, px, fill_t, spec, sl_atr, rr, mark=None, ref=None):
    """Stop/target as relative distances of the (Binance) ATR to the reference price.

    ref defaults to the entry price, which reproduces stop = entry + sl*ATR exactly.
    """
    atr = spec["atr"]
    base = ref if (ref and ref > 0) else px
    rel = sl_atr * atr / base
    stop = px * (1.0 + rel)
    tp = px * (1.0 - rr * rel)
    dist = stop - px
    return {
        "coin": coin, "side": "short", "entry": px, "stop": stop, "initial_stop": stop, "tp": tp,
        "atr": atr, "signal_t": spec.get("signal_t"), "entry_t": fill_t,
        "size": RISK_USD / dist if dist > 0 else 0.0, "risk_usd": RISK_USD,
        "mark_entry": mark, "hold_bars": 0, "last_checked_t": None,
        "bn_ref": ref, "rel_stop": rel,
    }


def _ref_price(prep, i):
    refs = prep.get("bn_ref")
    if refs is None:
        return None
    if 0 <= i < len(refs) and refs[i]:
        return refs[i]
    closes = prep.get("bn_close") or []
    if 0 <= i - 1 < len(closes) and closes[i - 1]:
        return closes[i - 1]
    return None


def step(series, book, cfg, *, process_from, latest_closed, forming_t=None, forming_opens=None,
         marks=None, universe=None, funding=None, allow_entries=True, ledger=None):
    """Advance one delta book over closed 15m bars process_from..latest_closed, then forming open.

    Bar order as in the study: time exit at open, entry at open from signal on the previous
    15m bar, then intrabar SL/TP on this bar.
    """
    import copy
    universe = list(universe if universe is not None else cfg["universe"])
    sl_atr = float(cfg["sl_atr"]); rr = float(cfg["rr"])
    max_positions = int(cfg["max_positions"])
    positions = {p["coin"]: copy.deepcopy(p) for p in (book.get("positions") or [])}
    rows = []
    marks = marks or {}
    forming_opens = forming_opens or {}
    order = {c: i for i, c in enumerate(universe)}

    def fund(coin):
        return None if funding is None else funding.get(coin, [])

    def slot(coin, t):
        prep = series.get(coin)
        if not prep:
            return None, None
        i = int((t - prep["start_t"]) // M15)
        if i < 0 or i >= prep["T"] or prep["start_t"] + i * M15 != t:
            return None, None
        return prep, i

    def xbar(prep, i, t):
        """Execution candle (Hyperliquid) when separate from the signal grid, else the signal candle."""
        ex = prep.get("exec")
        if ex is None:
            return prep["grid"][i] if 0 <= i < prep["T"] else None
        return ex.get(t)

    def close(coin, px, exit_t, reason):
        pos = positions.pop(coin)
        row = bp.fee_adjust_row(bu._close_row(pos, px, exit_t, reason, fund(coin), marks.get(coin)))
        rows.append(row)
        if ledger is not None:
            ledger.on_close(row)

    def skip(coin, b, px, sig, reason):
        row = _row(reason, coin)
        row.update({"signal_time": paper.iso(sig["signal_t"]), "entry_time": paper.iso(b),
                    "entry": paper.csv_num(px), "stop": paper.csv_num(px * (1.0 + sl_atr * sig["atr"] / px)),
                    "atr": paper.csv_num(sig["atr"]), "risk_usd": paper.csv_num(RISK_USD),
                    "exit_reason": reason})
        rows.append(row)
        if ledger is not None:
            ledger.note_skip(reason)

    def try_entry(coin, b, px):
        if not allow_entries or coin in positions or coin not in universe:
            return
        prep, i = slot(coin, b)
        if prep is None or i < 1:
            return
        if prep.get("exec") is not None and xbar(prep, i, b) is None:
            return  # no Hyperliquid price for the entry candle: signal discarded
        sig = short_signal(prep, i - 1, cfg.get("adx_max"))
        if not sig:
            return
        ref = _ref_price(prep, i) if prep.get("exec") is not None else None
        if prep.get("exec") is not None and not ref:
            return
        pos = _open(coin, px, b, sig, sl_atr, rr, marks.get(coin), ref)
        if pos["tp"] <= 0:
            return
        if ledger is not None:
            why = ledger.entry_block(list(positions.values()), pos["size"] * px)
            if why:
                skip(coin, b, px, sig, why)
                return
        elif len(positions) >= max_positions:
            skip(coin, b, px, sig, "skipped_cap")
            return
        positions[coin] = pos

    def b_index_known(coin, b):
        prep = series.get(coin)
        return bool(prep) and prep.get("exec") is not None

    def mark_close(b):
        if ledger is None:
            return
        m = {}
        for coin, pos in positions.items():
            prep = series.get(coin)
            if not prep:
                continue
            i = int((b - prep["start_t"]) // M15)
            bar = xbar(prep, i, b)
            if bar is not None:
                m[coin] = bar["c"]
        ledger.mark_bar(b + M15, list(positions.values()), m)

    def process_bar(b):
        if ledger is not None:
            ledger.start_bar(b)
        for coin in sorted(set(list(positions) + universe), key=lambda c: order.get(c, 10 ** 9)):
            prep, i = slot(coin, b)
            if prep is None and b_index_known(coin, b):
                prep = series.get(coin)
                i = int((b - prep["start_t"]) // M15)
            bar = xbar(prep, i, b) if prep is not None else None
            pos = positions.get(coin)
            if pos is not None:
                if bar is None:
                    if prep is not None and prep.get("exec") is not None:
                        continue  # Hyperliquid candle missing: keep managing next run
                    # candle missing: close at the last known close (study closes on missing data)
                    if prep is not None:
                        prev = [g for g in prep["grid"][:max(i, 0)] if g is not None]
                        if prev:
                            close(coin, prev[-1]["c"], b, "missing")
                    continue
                if int(pos.get("hold_bars") or 0) >= MAX_HOLD_15M:
                    close(coin, bar["o"], b, "time")
                    pos = None
            if pos is None and bar is not None:
                try_entry(coin, b, bar["o"])
        for coin in list(positions):
            pos = positions[coin]
            prep, i = slot(coin, b)
            if prep is None and b_index_known(coin, b):
                prep = series.get(coin)
                i = int((b - prep["start_t"]) // M15)
            bar = xbar(prep, i, b) if prep is not None else None
            if bar is None or b < pos["entry_t"]:
                continue
            if pos.get("last_checked_t") is not None and b <= pos["last_checked_t"]:
                continue
            o, h, l = bar["o"], bar["h"], bar["l"]
            if h >= pos["stop"]:
                close(coin, o if o > pos["stop"] else pos["stop"], b if o > pos["stop"] else b + M15, "stop")
            elif l <= pos["tp"]:
                close(coin, o if o < pos["tp"] else pos["tp"], b if o < pos["tp"] else b + M15, "tp")
            else:
                pos["hold_bars"] = int(pos.get("hold_bars") or 0) + 1
                pos["last_checked_t"] = b
        mark_close(b)

    if process_from is not None and latest_closed is not None and process_from <= latest_closed:
        t = int(process_from)
        while t <= int(latest_closed):
            process_bar(t)
            t += M15

    if forming_t is not None and latest_closed is not None and forming_t == latest_closed + M15:
        if ledger is not None:
            ledger.start_bar(forming_t)
        for coin in sorted(set(list(positions) + universe), key=lambda c: order.get(c, 10 ** 9)):
            px = forming_opens.get(coin)
            if not px:
                continue
            pos = positions.get(coin)
            if pos is not None and int(pos.get("hold_bars") or 0) >= MAX_HOLD_15M:
                close(coin, px, forming_t, "time")
                pos = None
            if pos is None:
                try_entry(coin, forming_t, px)

    return {
        "positions": [positions[c] for c in sorted(positions)],
        "pending_entries": [],
        "pending_exits": [],
        "rows": rows,
        "events": [],
    }


def fetch_binance_15m(coin, start_ms, end_ms, opener=None, interval="15m"):
    """Closed+forming Binance Spot klines (data-api.binance.vision) with taker buy volume.

    Returns None when the coin has no Binance Spot USDT pair (e.g. POPCAT, FARTCOIN).
    Raises on HTTP / network failure so callers can log and skip new signals.
    """
    sym = BINANCE_SYMBOL.get(coin)
    if not sym:
        return None
    out = []
    cursor = int(start_ms)
    step_ms = M15 if interval == "15m" else HOUR_MS
    for _ in range(10):
        url = f"{BINANCE_URL}?symbol={sym}&interval={interval}&startTime={cursor}&endTime={int(end_ms)}&limit={BINANCE_LIMIT}"
        req = urllib.request.Request(url, headers={"User-Agent": "hl-explosion-detector-paper"})
        with (opener or urllib.request.urlopen)(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if not isinstance(data, list) or not data:
            break
        last = None
        for k in data:
            try:
                ts = int(k[0])
                if ts > 10**14:  # defensive microsecond -> millisecond normalization
                    ts //= 1000
                out.append({"t": ts, "o": float(k[1]), "h": float(k[2]), "l": float(k[3]),
                            "c": float(k[4]), "v": float(k[5]), "tb": float(k[9])})
                last = ts
            except (TypeError, ValueError, IndexError):
                continue
        if last is None or len(data) < BINANCE_LIMIT or last + step_ms > end_ms:
            break
        cursor = last + step_ms
    dedup = {c["t"]: c for c in out}
    return [dedup[t] for t in sorted(dedup)]


def check_connectivity(opener=None):
    """Startup connectivity probe for the silent BB paper data hosts. Never raises."""
    open_fn = opener or urllib.request.urlopen
    probes = [
        ("api.hyperliquid.xyz", urllib.request.Request(
            HL_INFO_URL,
            data=json.dumps({"type": "meta"}).encode("utf-8"),
            headers={"Content-Type": "application/json", "User-Agent": "hl-explosion-detector-paper"},
            method="POST",
        )),
        ("data-api.binance.vision", urllib.request.Request(
            f"{BINANCE_URL}?symbol=BTCUSDT&interval=15m&limit=1",
            headers={"User-Agent": "hl-explosion-detector-paper"},
        )),
    ]
    results = {}
    parts = []
    for host, req in probes:
        try:
            with open_fn(req, timeout=15) as resp:
                status = int(getattr(resp, "status", 200) or 200)
                resp.read(256)
            results[host] = {"ok": 200 <= status < 300, "status": status, "error": None}
            parts.append(f"{host}=HTTP {status}")
        except urllib.error.HTTPError as exc:
            results[host] = {"ok": False, "status": int(exc.code), "error": str(exc)}
            parts.append(f"{host}=HTTP {exc.code}")
        except Exception as exc:
            results[host] = {"ok": False, "status": None, "error": str(exc)}
            parts.append(f"{host}=ERR({exc})")
    paper.log("bb_paper conectividad: " + " ".join(parts))
    return results


def run(name, hl_closed, hl_forming, bn, listed, delisted, now_ms, marks=None, fetch_funding=None):
    """One paper pass for a delta book. Returns (events=[], changed, log line). Silent."""
    cfg = BOOKS[name]
    book = paper.load_book(name)
    book["silent"] = True
    book["config_id"] = cfg["config_id"]
    book["data_source"] = "binance_spot_15m+hyperliquid_exec"
    book["frozen_rules_version"] = bp.FROZEN_RULES_VERSION
    active = [c for c in cfg["universe"] if c in listed and c not in delisted]
    needed = sorted(set(active) | {p["coin"] for p in book.get("positions") or []})
    boundary15 = now_ms - (now_ms % M15)
    latest = boundary15 - M15  # last closed 15m bar
    last = book.get("last_processed_open_ms")
    if last is not None and int(last) >= latest:
        return [], False, f"{name} (silencioso): al dia ({paper.iso(latest)})"
    if not any(hl_closed.get(c) for c in needed) and not any(v for v in (bn or {}).values()):
        # No candles at all this pass: leave the stored book untouched.
        return [], False, f"{name} (silencioso): sin velas"
    series = {}
    missing_bn = []
    unsupported_spot = []
    for coin in needed:
        cs = hl_closed.get(coin) or []
        bn_c = bn.get(coin)
        if not cs and not bn_c:
            if any(p["coin"] == coin for p in book.get("positions") or []):
                paper.log(f"{name}: {coin} sin velas; la posición abierta sigue en el libro")
            continue
        starts = [c["t"] for c in cs] + [c["t"] for c in (bn_c or [])]
        start_t = min(starts)
        start_t -= start_t % M15
        if bn_c and all(k in bn_c[0] for k in ("o", "h", "l", "c")):
            # Frozen rules v2: signals from Binance Spot 15m candles; fills/exits on Hyperliquid.
            prep = prepare(bn_c, bn_c, start_t, latest, with_adx=cfg.get("adx_max") is not None)
            prep["exec"] = {c["t"]: c for c in cs}
            prep["exec_forming"] = None
        else:
            if coin in active:
                if coin in UNSUPPORTED_SPOT_COINS:
                    unsupported_spot.append(coin)
                else:
                    missing_bn.append(coin)
            # No Binance Spot data: no new signals (delta is None); manage exits on Hyperliquid candles.
            prep = prepare(cs, bn_c, start_t, latest, with_adx=cfg.get("adx_max") is not None)
        series[coin] = prep
    if unsupported_spot:
        paper.log(f"{name}: sin par Binance Spot para {', '.join(unsupported_spot)}; señales nuevas omitidas (reglas v2)")
    if missing_bn:
        paper.log(f"{name}: sin datos Binance Spot para {', '.join(missing_bn)}; sus señales nuevas se omiten")
    if last is None:
        process_from = latest
    else:
        process_from = int(last) + M15
        if series:
            earliest = min(p["start_t"] for p in series.values())
            if process_from < earliest:
                paper.log(f"{name}: hueco mayor que el historial descargado; solo se revisan las velas que hay")
                process_from = earliest
    funding = None
    coins_f = {p["coin"] for p in book.get("positions") or []}
    if coins_f:
        funding = {}
        start = min(p["entry_t"] for p in book["positions"] if p.get("entry_t"))
        for coin in sorted(coins_f):
            try:
                funding[coin] = (fetch_funding or paper.fetch_funding)(coin, start, now_ms)
            except Exception:
                funding[coin] = None
    forming_opens = {c: hl_forming[c]["o"] for c in needed if hl_forming.get(c) and hl_forming[c].get("o")
                     and hl_forming[c].get("t") == boundary15}
    before = len(book.get("positions") or [])
    ledger = bp.load_ledger(name, book)
    result = step(series, book, cfg, process_from=process_from, latest_closed=latest,
                  forming_t=boundary15, forming_opens=forming_opens, marks=marks or {},
                  universe=active, funding=funding, ledger=ledger)
    book["positions"] = result["positions"]
    book["portfolio"] = ledger.state()
    if book["portfolio"]["review"]["flags"]:
        paper.log(f"{name}: criterios de revision marcados (solo registro): {book['portfolio']['review']['flags']}")
    book["pending_entries"] = []
    book["pending_exits"] = []
    book["last_processed_open_ms"] = latest
    book["last_run"] = paper.iso(now_ms)
    paper.save_book(name, book)
    if result["rows"]:
        paper.write_trades(name, result["rows"])
    closed = sum(1 for r in result["rows"] if r["status"] == "closed")
    extra = []
    if missing_bn:
        extra.append(f"sin_binance={len(missing_bn)}")
    if unsupported_spot:
        extra.append(f"sin_par_spot={len(unsupported_spot)}")
    line = (f"{name} (silencioso) vela15m={paper.iso(latest)} abiertas={len(result['positions'])} "
            f"cierres={closed} antes={before}" + (" " + " ".join(extra) if extra else ""))
    paper.log(line)
    return [], True, line
