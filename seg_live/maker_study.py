"""Compara, por estrategia, mercado contra límite post-only en la ventana de 3 intentos.

No envía órdenes. Lee la caché de velas (SEG_CACHE, por defecto /tmp/seg_cache).
La decisión usa el cierre de la vela de señal como precio límite y los primeros
120 segundos de la vela de entrada (3 intentos × 40 s).
"""
import json
import os
from pathlib import Path

import pandas as pd

from seg_live.book import frame, simulate
from seg_live.maker import chase_fill, fallback_price
from seg_live.seg_lib import MAKER_FEE, SLIP, TAKER_FEE
from seg_live.spec import CHASE_FRACTION, EXITS, PILOT, SEGMENTS

CACHE = Path(os.environ.get("SEG_CACHE") or "/tmp/seg_cache")
CHASE = CHASE_FRACTION
# La API pública guarda ~5000 velas por intervalo: 1m unos 3,5 días, 5m unos 18, 15m unos 52.
# La ventana real del bot son 120 s. En 1m se miden exactamente. En 5m y 15m la primera vela
# es más ancha, así que el fill sale algo alto; por eso la decisión no se fía solo de ellas.
RESOLUTIONS = (
    ("1m", pd.Timedelta(minutes=2), 2, pd.Timedelta(minutes=8)),
    ("5m", pd.Timedelta(minutes=5), 1, pd.Timedelta(minutes=10)),
    ("15m", pd.Timedelta(minutes=15), 1, pd.Timedelta(minutes=15)),
)


def _net(side, entry, exit_px, atr, ksl, seg, reason, entry_fee):
    sd = ksl * atr
    if sd <= 0 or entry <= 0:
        return None
    exit_fee = MAKER_FEE if reason == "tp" else TAKER_FEE
    slip_e = SLIP[seg] if abs(entry_fee - TAKER_FEE) < 1e-12 else 0.0
    slip_x = 0.0 if reason == "tp" else SLIP[seg]
    gross = side * (exit_px / entry - 1.0)
    return (gross - entry_fee - exit_fee - slip_e - slip_x) / (sd / entry)


def _replay(side, entry, atr, ex, arrays, i, seg, entry_fee):
    from seg_live.book import _walk

    O, H, L, C = arrays
    ksl = EXITS[ex][0]
    x, reason, _k, _stop = _walk(side, i, float(entry), float(atr), ex, O, H, L, C)
    if x is None:
        return None
    return _net(side, float(entry), float(x), float(atr), ksl, seg, reason, entry_fee)


def _bars(minute, t0, delay, width, minimum):
    start = t0 + delay
    end = start + width
    sl = minute[(minute.index >= start) & (minute.index < end)]
    if len(sl) < minimum:
        return None
    return [(float(r.o), float(r.h), float(r.l), float(r.c)) for r in sl.itertuples()]


def _load_h1(coin):
    path = CACHE / f"{coin}_1h.parquet"
    if not path.exists():
        return None
    df = pd.read_parquet(path).sort_index()
    df = df[~df.index.duplicated(keep="last")]
    df["qv"] = df.v * df.c
    if "fr" not in df.columns:
        df["fr"] = 0.0
    return df


def _load_fine(coin, interval):
    path = CACHE / f"{coin}_{interval}.parquet"
    if not path.exists():
        return None
    df = pd.read_parquet(path).sort_index()
    return df[~df.index.duplicated(keep="last")]


def _fund(coin):
    path = CACHE / f"{coin}_fund.parquet"
    if not path.exists():
        return None
    df = pd.read_parquet(path)
    if "fr" in df.columns:
        return df["fr"]
    return df.iloc[:, 0]


def _summarize(rows):
    n = len(rows)
    if not n:
        return {"n": 0}
    fills = [r for r in rows if r["filled"]]
    misses = [r for r in rows if not r["filled"]]
    return {
        "n": n,
        "fill_rate": len(fills) / n,
        "r_filled": None if not fills else sum(r["maker"] for r in fills) / len(fills),
        "r_miss_if_market": None if not misses else sum(r["miss_market"] for r in misses) / len(misses),
        "ev_market": sum(r["market"] for r in rows) / n,
        "ev_maker_cancel": sum((r["maker"] if r["filled"] else 0.0) for r in rows) / n,
        "ev_maker_fallback": sum(r["fallback"] for r in rows) / n,
    }


def evaluate(chase=CHASE):
    """R neto por señal. Cada resolución usa solo las entradas que caen en sus velas finas."""
    out = {row[0]: {} for row in PILOT}
    for sid, seg, tf, regla, side, filt, ex in PILOT:
        prepared = []
        for coin in SEGMENTS[seg]:
            raw = _load_h1(coin)
            if raw is None or len(raw) < 400:
                continue
            fund = _fund(coin) if "Funding" in regla else None
            d = frame(raw, tf, fund)
            if len(d) < 80:
                continue
            trades = [t for t in simulate(sid, seg, tf, regla, side, filt, ex, coin, d, start=d.index[0]) if not t["open"]]
            if not trades:
                continue
            arrays = (
                d.o.to_numpy(float), d.h.to_numpy(float), d.l.to_numpy(float), d.c.to_numpy(float),
            )
            prepared.append((coin, d, arrays, trades))
        for interval, width, minimum, late in RESOLUTIONS:
            early, delayed = [], []
            for coin, d, arrays, trades in prepared:
                fine = _load_fine(coin, interval)
                if fine is None or not len(fine):
                    continue
                for tr in trades:
                    entry_t = tr["entry_time"]
                    if entry_t < fine.index[0] or entry_t + width > fine.index[-1] + width:
                        continue
                    i = tr["i"]
                    signal_px = float(d.c.iloc[i])
                    market = _replay(side, tr["entry"], tr["atr"], ex, arrays, i, seg, TAKER_FEE)
                    if market is None:
                        continue
                    for dest, delay in ((early, pd.Timedelta(0)), (delayed, late)):
                        bars = _bars(fine, entry_t, delay, width, minimum)
                        if bars is None:
                            continue
                        filled, px = chase_fill(side, signal_px, bars, chase)
                        if filled:
                            maker_r = _replay(side, px, tr["atr"], ex, arrays, i, seg, MAKER_FEE)
                            if maker_r is None:
                                continue
                            dest.append({
                                "market": market, "filled": True, "maker": maker_r,
                                "miss_market": None, "fallback": maker_r,
                            })
                        else:
                            fb_px = fallback_price(bars)
                            fb_r = None if fb_px is None else _replay(
                                side, fb_px, tr["atr"], ex, arrays, i, seg, TAKER_FEE,
                            )
                            if fb_r is None:
                                continue
                            dest.append({
                                "market": market, "filled": False, "maker": None,
                                "miss_market": market, "fallback": fb_r,
                            })
            out[sid][interval] = _summarize(early)
            out[sid][interval + "_tarde"] = _summarize(delayed)
    return out


def _scores(row):
    if not row or not row.get("n"):
        return None
    return {
        "market": row["ev_market"],
        "maker_cancel": row["ev_maker_cancel"],
        "maker_fallback": row["ev_maker_fallback"],
    }


def _winner(scores):
    return max(scores, key=scores.get)


def _pick_sample(block):
    """5m si hay al menos 8 cierres; si no, 15m. La de 1m solo cubre unos 3 días."""
    five = block.get("5m") or {}
    fifteen = block.get("15m") or {}
    if five.get("n", 0) >= 8:
        return "5m", five, block.get("5m_tarde") or {}
    if fifteen.get("n", 0) >= five.get("n", 0):
        return "15m", fifteen, block.get("15m_tarde") or {}
    return "5m", five, block.get("5m_tarde") or {}


def choose(stats):
    """El límite post-only solo gana si bate al mercado por al menos 0,03R.

    Una vela de 5m con fill del 100% no enseña la selección adversa: solo la comisión.
    En ese caso se juzga la vela siguiente (la orden real no sale en el segundo cero).
    Si aun así la ventaja es polvo de comisión, se queda en mercado.
    """
    decisions = {}
    for sid, block in stats.items():
        name, early, late = _pick_sample(block)
        use, tag = early, name
        if (early.get("fill_rate") or 0) >= 0.98 and late.get("n", 0) >= 8:
            use, tag = late, f"{name}, vela siguiente"
        scores = _scores(use)
        if not scores:
            decisions[sid] = _decision("market", "sin muestra en las velas finas; se deja en mercado", None)
            continue
        winner = _winner(scores)
        if winner != "market" and scores[winner] < scores["market"] + MAKER_MARGIN:
            winner = "market"
        label = {
            "market": "mercado",
            "maker_fallback": "post-only y si no llena, mercado",
            "maker_cancel": "post-only y si no llena, se cancela",
        }[winner]
        decisions[sid] = _decision(winner, _motivo(use, f"{label} ({tag})"), scores)
        if late.get("n"):
            decisions[sid]["tarde"] = _summarize_public(late)
        one = block.get("1m") or {}
        if one.get("n"):
            decisions[sid]["muestra_1m"] = _summarize_public(one)
    return decisions


def _summarize_public(row):
    if not row.get("n"):
        return {"n": 0}
    return {
        "n": row["n"],
        "fill_rate": round(row["fill_rate"], 3),
        "r_miss_if_market": None if row.get("r_miss_if_market") is None else round(row["r_miss_if_market"], 3),
        "ev_market": round(row["ev_market"], 3),
        "ev_maker_cancel": round(row["ev_maker_cancel"], 3),
        "ev_maker_fallback": round(row["ev_maker_fallback"], 3),
    }


def _decision(winner, motivo, scores):
    return {
        "order_type": "market" if winner == "market" else "best_bid_ask_limit",
        "post_only": True,
        "max_attempts": 3,
        "max_chase_distance": CHASE,
        "after_max_attempts": "market" if winner == "maker_fallback" else "cancel",
        "motivo": motivo,
        "scores": None if not scores else {k: round(v, 4) for k, v in scores.items()},
    }


def _fmt(row):
    fill = row.get("fill_rate")
    miss = row.get("r_miss_if_market")
    fill_s = "—" if fill is None else f"{fill * 100:.0f}%"
    miss_s = "—" if miss is None else f"{miss:+.2f}R"
    return (
        f"n={row.get('n', 0)} fill {fill_s} no-fill {miss_s} "
        f"EV mercado {row.get('ev_market', 0):+.3f}R "
        f"cancelar {row.get('ev_maker_cancel', 0):+.3f}R "
        f"fallback {row.get('ev_maker_fallback', 0):+.3f}R"
    )


# Por debajo de esto el supuesto maker solo cobra la diferencia de comisión y no compensa el sesgo.
MAKER_MARGIN = 0.03


def _motivo(row, label):
    return f"{label}. {_fmt(row)}."


def main():
    stats = evaluate()
    decisions = choose(stats)
    text = json.dumps({"stats": stats, "decisions": decisions}, ensure_ascii=False, indent=1)
    print(text)
    out = Path(os.environ.get("SEG_STUDY_OUT") or "/tmp/seg_study.json")
    out.write_text(text + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
