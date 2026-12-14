"""Señales y salidas del paper seg_v1, para las 8 estrategias del piloto.

La caminata es la de paper_seg.simulate: una posición por estrategia y moneda,
stop antes que el objetivo, y la salida por tiempo en el cierre de la vela límite.
"""
import numpy as np
import pandas as pd

from seg_live.seg_lib import COST, signals
from seg_live.spec import EXITS, START

BAR_HOURS = {"1h": 1, "4h": 4}


def frame(raw, tf, fund=None):
    """Arma el marco 1h o 4h. La 4h incompleta se descarta, como en el paper."""
    d = raw.copy()
    d["fr"] = 0.0
    if fund is not None and len(fund):
        idx = d.index.intersection(fund.index)
        d.loc[idx, "fr"] = fund.loc[idx].to_numpy()
    if tf == "4h":
        d = d.resample("4h").agg(
            {"o": "first", "h": "max", "l": "min", "c": "last", "v": "sum", "qv": "sum", "fr": "sum"}
        ).dropna(subset=["c"])
        if len(d) and (d.index[-1] + pd.Timedelta(hours=4)) > raw.index[-1] + pd.Timedelta(hours=1):
            d = d.iloc[:-1]
    return d


def mask_for(d, regla, side, filt):
    S, trend, atr = signals(d)
    lo, sh = S[regla]
    m = (lo if side == 1 else sh).fillna(False).to_numpy(dtype=bool)
    if filt == "EMA200":
        tr = trend.fillna(False).to_numpy(dtype=bool)
        m = m & (tr if side == 1 else ~tr)
    return m, atr.to_numpy(dtype=float)


def _walk(side, i, e, atr_i, ex, O, H, L, C):
    """Devuelve (precio_salida, motivo, índice) o (None, None, None) si sigue abierta."""
    ksl, tpx, trl, maxb = EXITS[ex]
    sd = ksl * atr_i
    stop = e - side * sd
    tp = e + side * tpx * atr_i if tpx > 0 else None
    ext = e
    k = i + 1
    n = len(C)
    while k < n:
        if side == 1:
            if L[k] <= stop:
                x = min(O[k], stop) if k > i + 1 else stop
                return float(x), ("sl" if ext == e else "trail"), k, float(stop)
            if tp is not None and H[k] >= tp:
                x = max(O[k], tp) if k > i + 1 else tp
                return float(x), "tp", k, float(stop)
            if trl > 0:
                ext = max(ext, H[k])
                stop = max(stop, ext - trl * atr_i)
        else:
            if H[k] >= stop:
                x = max(O[k], stop) if k > i + 1 else stop
                return float(x), ("sl" if ext == e else "trail"), k, float(stop)
            if tp is not None and L[k] <= tp:
                x = min(O[k], tp) if k > i + 1 else tp
                return float(x), "tp", k, float(stop)
            if trl > 0:
                ext = min(ext, L[k])
                stop = min(stop, ext + trl * atr_i)
        if k - (i + 1) >= maxb - 1:
            return float(C[k]), "tiempo", k, float(stop)
        k += 1
    return None, None, None, float(stop)


def r_multiple(side, entry, exit_px, atr_i, ksl, seg, cost=None):
    """R del paper: dos lados de coste del segmento, sin funding."""
    sd = ksl * atr_i
    c = COST[seg] if cost is None else cost
    return (side * (exit_px / entry - 1) - 2 * c) / (sd / entry)


def simulate(sid, seg, tf, regla, side, filt, ex, coin, d, start=None):
    """Eventos de entrada y salida. No emite la entrada pendiente de la última vela."""
    start = START if start is None else start
    m, A = mask_for(d, regla, side, filt)
    ksl, tpx, trl, maxb = EXITS[ex]
    O = d.o.to_numpy(dtype=float)
    H = d.h.to_numpy(dtype=float)
    L = d.l.to_numpy(dtype=float)
    C = d.c.to_numpy(dtype=float)
    T = d.index
    trades = []
    busy = -1
    n = len(d)
    for i in np.flatnonzero(m):
        if T[i] < start or i <= busy or i + 1 >= n:
            continue
        if not (A[i] > 0) or not (O[i + 1] > 0):
            continue
        e = float(O[i + 1])
        sd = ksl * float(A[i])
        stop0 = e - side * sd
        tp = e + side * tpx * float(A[i]) if tpx > 0 else None
        x, reason, k, stop_now = _walk(side, i, e, float(A[i]), ex, O, H, L, C)
        bar = pd.Timedelta(hours=BAR_HOURS[tf])
        rec = {
            "strategy": sid,
            "segment": seg,
            "tf": tf,
            "rule": regla,
            "filter": filt,
            "exit_rule": ex,
            "coin": coin,
            "side": side,
            "side_name": "long" if side == 1 else "short",
            "i": int(i),
            "signal_time": T[i],
            "entry_time": T[i + 1],
            "entry": e,
            "atr": float(A[i]),
            "stop": float(stop0),
            "tp": None if tp is None else float(tp),
            "event_id": f"seg_v1:{sid}:{coin}:{int(T[i].timestamp() * 1000)}",
        }
        if x is None:
            rec.update(exit=None, exit_reason=None, exit_time=None, r=None, stop_actual=stop_now, open=True)
            trades.append(rec)
            break
        exit_t = T[k] + bar if reason == "tiempo" else T[k]
        rec.update(
            exit=float(x),
            exit_reason=reason,
            exit_time=exit_t,
            exit_index=int(k),
            r=float(r_multiple(side, e, float(x), float(A[i]), ksl, seg)),
            stop_actual=stop_now,
            open=False,
        )
        trades.append(rec)
        busy = k
    return trades


def pending_signal(sid, seg, tf, regla, side, filt, ex, coin, d, start=None):
    """Señal de la última vela cerrada, si el paper entraría en la apertura siguiente.

    El paper no la escribe hasta tener esa vela cerrada. En vivo la vela de entrada
    acaba de abrir: este es el momento de mandar la orden, con el mismo stop y TP.
    """
    start = START if start is None else start
    if len(d) < 3:
        return None
    m, A = mask_for(d, regla, side, filt)
    ksl, tpx, _, _ = EXITS[ex]
    T = d.index
    i = len(d) - 1
    if not m[i] or not (A[i] > 0) or T[i] < start:
        return None
    # ¿Una operación anterior del paper seguiría ocupando esta moneda?
    # Se camina solo hasta la vela de señal: la entrada siguiente aún no está en `d`.
    O = d.o.to_numpy(dtype=float)
    H = d.h.to_numpy(dtype=float)
    L = d.l.to_numpy(dtype=float)
    C = d.c.to_numpy(dtype=float)
    busy = -1
    for j in np.flatnonzero(m):
        if j >= i:
            break
        if T[j] < start or j <= busy or j + 1 >= len(d):
            continue
        if not (A[j] > 0) or not (O[j + 1] > 0):
            continue
        x, _, k, _ = _walk(side, j, float(O[j + 1]), float(A[j]), ex, O, H, L, C)
        if x is None or k >= i:
            return None
        busy = k
    if i <= busy:
        return None
    return {
        "strategy": sid,
        "segment": seg,
        "tf": tf,
        "rule": regla,
        "filter": filt,
        "exit_rule": ex,
        "coin": coin,
        "side": side,
        "side_name": "long" if side == 1 else "short",
        "i": int(i),
        "signal_time": T[i],
        "atr": float(A[i]),
        "ksl": ksl,
        "tpx": tpx,
        "event_id": f"seg_v1:{sid}:{coin}:{int(T[i].timestamp() * 1000)}",
    }


def levels_from_entry(side, entry, atr_i, ex):
    ksl, tpx, trl, maxb = EXITS[ex]
    sd = ksl * atr_i
    stop = entry - side * sd
    tp = entry + side * tpx * atr_i if tpx > 0 else None
    return {
        "entry": float(entry),
        "stop": float(stop),
        "tp": None if tp is None else float(tp),
        "sd": float(sd),
        "ksl": ksl,
        "tpx": tpx,
        "trl": trl,
        "max_bars": maxb,
    }


def manage_open(position, d):
    """Aplica la caminata del paper a una posición nuestra. `d` son velas ya cerradas."""
    times = d.index
    sig = pd.Timestamp(position["signal_time"])
    if sig.tzinfo is None:
        sig = sig.tz_localize("UTC")
    if sig not in times:
        # La vela de señal tiene que estar. Si el histórico viene corto, no se inventa la salida.
        return None
    i = int(times.get_loc(sig))
    if isinstance(i, slice):
        return None
    O = d.o.to_numpy(dtype=float)
    H = d.h.to_numpy(dtype=float)
    L = d.l.to_numpy(dtype=float)
    C = d.c.to_numpy(dtype=float)
    entry = float(position["entry"])
    atr_i = float(position["atr"])
    side = int(position["side"])
    x, reason, k, stop_now = _walk(side, i, entry, atr_i, position["exit_rule"], O, H, L, C)
    if x is None:
        return {"open": True, "stop_actual": stop_now}
    bar = pd.Timedelta(hours=BAR_HOURS[position["tf"]])
    exit_t = times[k] + bar if reason == "tiempo" else times[k]
    ksl = EXITS[position["exit_rule"]][0]
    return {
        "open": False,
        "exit": float(x),
        "exit_reason": reason,
        "exit_time": exit_t,
        "exit_index": int(k),
        "stop_actual": stop_now,
        "r": float(r_multiple(side, entry, float(x), atr_i, ksl, position["segment"])),
    }
