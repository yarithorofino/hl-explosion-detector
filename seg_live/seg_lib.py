"""Indicadores del libro seg_v1, copiados de seg_lib (research).

La señal se confirma al cierre de la vela i. La entrada del paper es la apertura de i+1.
No incluye el simulador numba: el motor de papel y el piloto usan la misma caminata en Python.
"""
import numpy as np
import pandas as pd

COST = {
    "majors": 0.00045 + 0.0002,
    "midcaps": 0.00045 + 0.0005,
    "memes": 0.00045 + 0.0008,
    "commod": 0.00045 + 0.0003,
}
# Comisión base de Hyperliquid, sin el deslizamiento que COST suma por segmento.
MAKER_FEE = 0.00015
TAKER_FEE = 0.00045
# Comisión del constructor de WunderTrading, por lado, encima de la de Hyperliquid.
WT_BUILDER_FEE = 0.00035
SLIP = {"majors": 0.0002, "midcaps": 0.0005, "memes": 0.0008, "commod": 0.0003}


def ema(s, n):
    return s.ewm(span=n, adjust=False).mean()


def rma(s, n):
    return s.ewm(alpha=1 / n, adjust=False).mean()


def atr(d, n=14):
    pc = d.c.shift()
    tr = pd.concat([d.h - d.l, (d.h - pc).abs(), (d.l - pc).abs()], axis=1).max(axis=1)
    return rma(tr, n)


def rsi(c, n=14):
    dlt = c.diff()
    up = rma(dlt.clip(lower=0), n)
    dn = rma((-dlt).clip(lower=0), n)
    return 100 - 100 / (1 + up / dn.replace(0, np.nan))


def supertrend(d, n, m):
    a = atr(d, n).values
    hl2 = ((d.h + d.l) / 2).values
    c = d.c.values
    nbar = len(d)
    ub = hl2 + m * a
    lb = hl2 - m * a
    fu = ub.copy()
    fl = lb.copy()
    dirn = np.ones(nbar)
    for i in range(1, nbar):
        fu[i] = ub[i] if (ub[i] < fu[i - 1] or c[i - 1] > fu[i - 1]) else fu[i - 1]
        fl[i] = lb[i] if (lb[i] > fl[i - 1] or c[i - 1] < fl[i - 1]) else fl[i - 1]
        dirn[i] = 1 if c[i] > fu[i - 1] else (-1 if c[i] < fl[i - 1] else dirn[i - 1])
    return pd.Series(dirn, index=d.index)


def adx(d, n=14):
    up = d.h.diff()
    dn = -d.l.diff()
    pdm = np.where((up > dn) & (up > 0), up, 0.0)
    ndm = np.where((dn > up) & (dn > 0), dn, 0.0)
    a = atr(d, n)
    pdi = 100 * rma(pd.Series(pdm, index=d.index), n) / a
    ndi = 100 * rma(pd.Series(ndm, index=d.index), n) / a
    dx = 100 * (pdi - ndi).abs() / (pdi + ndi).replace(0, np.nan)
    return pdi, ndi, rma(dx, n)


def _sh(b):
    return b.shift() if hasattr(b, "shift") else b


def xup(a, b):
    return (a > b) & (a.shift() <= _sh(b))


def xdn(a, b):
    return (a < b) & (a.shift() >= _sh(b))


def signals(d):
    """Nombre -> (máscara largo, máscara corto). Misma batería que el paper."""
    c, h, l, o, v = d.c, d.h, d.l, d.o, d.v
    S = {}
    for f, s in ((9, 21), (20, 50), (50, 200)):
        S[f"EMAcross {f}/{s}"] = (xup(ema(c, f), ema(c, s)), xdn(ema(c, f), ema(c, s)))
    e20, e50, e100 = ema(c, 20), ema(c, 50), ema(c, 100)
    S["EMAribbon pullback 20/50/100"] = (
        ((e20 > e50) & (e50 > e100)) & xup(c, e20),
        ((e20 < e50) & (e50 < e100)) & xdn(c, e20),
    )
    S["EMAribbon pullback 10/30/60"] = (
        ((ema(c, 10) > ema(c, 30)) & (ema(c, 30) > ema(c, 60))) & xup(c, ema(c, 10)),
        ((ema(c, 10) < ema(c, 30)) & (ema(c, 30) < ema(c, 60))) & xdn(c, ema(c, 10)),
    )
    for n, m in ((10, 2.0), (10, 3.0), (14, 4.0)):
        st = supertrend(d, n, m)
        S[f"Supertrend {n},{m}"] = ((st == 1) & (st.shift() == -1), (st == -1) & (st.shift() == 1))
    for n in (20, 55):
        S[f"Donchian {n}"] = (c > h.shift().rolling(n).max(), c < l.shift().rolling(n).min())
    S["Donchian 100"] = (c > h.shift().rolling(100).max(), c < l.shift().rolling(100).min())
    r14 = rsi(c, 14)
    for lo, hi in ((30, 70), (25, 75), (20, 80)):
        S[f"RSI MR {lo}/{hi}"] = (xup(r14, lo), xdn(r14, hi))
    r2 = rsi(c, 2)
    for lo, hi in ((10, 90), (5, 95)):
        S[f"RSI2 MR {lo}/{hi}"] = ((r2 < lo) & (r2.shift() >= lo), (r2 > hi) & (r2.shift() <= hi))
    for lo, hi in ((55, 45), (60, 40), (65, 35)):
        S[f"RSI mom {lo}/{hi}"] = (xup(r14, lo), xdn(r14, hi))
    for k in (2.0, 2.5, 3.0):
        m = c.rolling(20).mean()
        sd = c.rolling(20).std(ddof=0)
        ub, lb = m + k * sd, m - k * sd
        S[f"BB MR {k}"] = ((c.shift() < lb.shift()) & (c > lb), (c.shift() > ub.shift()) & (c < ub))
        vr = v / v.shift().rolling(20).mean()
        S[f"BB break {k}+vol"] = (xup(c, ub) & (vr > 1.5), xdn(c, lb) & (vr > 1.5))
    for f, s, g in ((12, 26, 9), (8, 21, 5), (19, 39, 9)):
        mc = ema(c, f) - ema(c, s)
        sg = ema(mc, g)
        S[f"MACD {f},{s},{g}"] = (xup(mc, sg), xdn(mc, sg))
        S[f"MACD {f},{s},{g} zero"] = (xup(mc, sg) & (mc < 0), xdn(mc, sg) & (mc > 0))
    pdi, ndi, ax = adx(d, 14)
    for th in (20, 25, 30):
        S[f"ADX DI cross >{th}"] = (xup(pdi, ndi) & (ax > th), xdn(pdi, ndi) & (ax > th))
    tp = (h + l + c) / 3
    for per, lab in (("D", "diario"), ("W-SUN", "semanal")):
        key = d.index.tz_convert(None).to_period(per)
        vw = (tp * v).groupby(key).cumsum() / v.groupby(key).cumsum()
        S[f"VWAP {lab} cruce"] = (xup(c, vw), xdn(c, vw))
    a14 = atr(d, 14)
    for k in (1.5, 2.0, 2.5):
        km = ema(c, 20)
        S[f"Keltner break {k}"] = (xup(c, km + k * a14), xdn(c, km - k * a14))
        S[f"Keltner MR {k}"] = (
            (c.shift() < (km - k * a14).shift()) & (c > km - k * a14),
            (c.shift() > (km + k * a14).shift()) & (c < km + k * a14),
        )
    tk = (h.rolling(9).max() + l.rolling(9).min()) / 2
    kj = (h.rolling(26).max() + l.rolling(26).min()) / 2
    sa = ((tk + kj) / 2).shift(26)
    sb = ((h.rolling(52).max() + l.rolling(52).min()) / 2).shift(26)
    top = np.maximum(sa, sb)
    bot = np.minimum(sa, sb)
    S["Ichimoku TK sobre nube"] = (xup(tk, kj) & (c > top), xdn(tk, kj) & (c < bot))
    S["Ichimoku ruptura nube"] = (xup(c, top), xdn(c, bot))
    vr = v / v.shift().rolling(20).mean()
    body = (c - o) / a14
    for k in (2.0, 3.0, 5.0):
        S[f"RelVol {k}x continuación"] = ((vr > k) & (body > 0.5), (vr > k) & (body < -0.5))
        S[f"RelVol {k}x fade"] = ((vr > k) & (body < -0.5), (vr > k) & (body > 0.5))
    fr = d.fr.where(d.fr != 0)
    frm = fr.rolling(90, min_periods=30).mean()
    frs = fr.rolling(90, min_periods=30).std()
    z = ((fr - frm) / frs).reindex(d.index)
    for k in (1.5, 2.0, 3.0):
        S[f"Funding extremo z{k} (contrario)"] = ((z < -k).fillna(False), (z > k).fillna(False))
    trend = c > ema(c, 200)
    return S, trend, a14
