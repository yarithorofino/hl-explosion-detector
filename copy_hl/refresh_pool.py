#!/usr/bin/env python3
"""Refresco semanal del pool copy_hl (solo papel). Para cada wallet: trips meme cerrados de los últimos 30 días
(userFillsByTime), copia con lag de 60 s valorada con velas de 1m/5m/15m (precio propio desplazado), costes 0,19 % ida
y vuelta, nocional 20 %. Retira la wallet si PF<1 (con >=5 trips) o DD>25 %. Escribe dropped.json y pool_changes.csv."""
import json, os, sys, time, bisect, csv
from datetime import datetime
from zoneinfo import ZoneInfo
SRC = os.path.dirname(os.path.abspath(__file__))
# Mutable pool files live with the engine state. The box layout used ../scripts.
D = os.environ.get("COPY_HL_BASE", SRC)
sys.path.insert(0, SRC)
from trips import build_trips
import copy_hl_live as L
MAD = ZoneInfo("Europe/Madrid")
COST = 2 * (0.00045 + 0.0005); LAG = 60e3; NF = 0.20
def fills30(w, since):
    out = {}; t = since
    for _ in range(6):
        pg = L.hl({"type": "userFillsByTime", "user": w, "startTime": t, "aggregateByTime": False}, 120)
        if not pg: break
        for f in pg: out[f"{f['hash']}:{f['tid']}"] = f
        nt = max(int(f["time"]) for f in pg)
        if len(pg) < 2000 or nt <= t: break
        t = nt
    return sorted(out.values(), key=lambda x: x["time"])
CAN = {}
def candle_px(coin, t):
    if coin not in CAN:
        now = L.now_ms(); rows = []
        for iv, span in (("15m", 900e3), ("5m", 300e3), ("1m", 60e3)):
            c = L.hl({"type": "candleSnapshot", "req": {"coin": coin, "interval": iv, "startTime": int(now - 5000 * span), "endTime": now}}, 103)
            rows.append((span, [(int(x["t"]), int(x["T"]), float(x["o"]), float(x["c"])) for x in c]))
        CAN[coin] = rows
    best = None
    for span, rows in CAN[coin]:
        ts = [r[0] for r in rows]; i = bisect.bisect_right(ts, t) - 1
        if i >= 0 and rows[i][0] <= t <= rows[i][1] + 1:
            r = rows[i]; best = r[2] + (r[3] - r[2]) * (t - r[0]) / max(1, r[1] - r[0])
    return best
def lagged(coin, t, own):
    a, b = candle_px(coin, t), candle_px(coin, t + LAG)
    return own * b / a if a and b else None
def main():
    cfg = json.load(open(os.path.join(D, "config.json")))
    dp = os.path.join(D, "dropped.json")
    dropped = json.load(open(dp)) if os.path.exists(dp) else []
    gone = {x["wallet"] for x in dropped}
    now = L.now_ms(); since = now - 30 * 864e5
    rows = []
    for w in sorted(set(cfg["filtrado_pool"]) | set(cfg["espejo_wallets"])):
        if w in gone: continue
        tr = [t for t in build_trips(fills30(w, int(since)), L.MEMESET) if t["max_notional"] >= 10 and t["t0"] >= since]
        rets = []
        for t in sorted(tr, key=lambda x: x["t1"]):
            e = lagged(t["coin"], t["t0"], t["p_first"]); x = lagged(t["coin"], t["t1"], t["p_last"])
            if e and x: rets.append(t["dir"] * (x / e - 1) - COST)
        g = sum(r for r in rets if r > 0); l = -sum(r for r in rets if r < 0)
        pf = g / l if l > 0 else (99.0 if g > 0 else None)
        eq = pk = 1.0; dd = 0.0
        for r in rets: eq += NF * r; pk = max(pk, eq); dd = max(dd, (pk - eq) / pk)
        drop = (len(rets) >= 5 and pf is not None and pf < 1) or dd > 0.25
        why = ("PF30d<1" if (len(rets) >= 5 and pf is not None and pf < 1) else "") + (" DD30d>25%" if dd > 0.25 else "")
        rows.append(dict(at=datetime.now(MAD).isoformat(timespec="seconds"), wallet=w, n=len(rets), pf=pf, dd=round(dd, 4), drop=drop, why=why.strip()))
        if drop: dropped.append({"wallet": w, "at": rows[-1]["at"], "reason": why.strip()})
    json.dump(dropped, open(dp, "w"), indent=1)
    new = not os.path.exists(os.path.join(D, "pool_changes.csv"))
    with open(os.path.join(D, "pool_changes.csv"), "a", newline="") as f:
        wr = csv.DictWriter(f, fieldnames=list(rows[0].keys()) if rows else ["at"])
        if new: wr.writeheader()
        for r in rows: wr.writerow(r)
    print(json.dumps({"evaluadas": len(rows), "retiradas": [r["wallet"][:6] + "…" + r["wallet"][-4:] for r in rows if r["drop"]]}, ensure_ascii=False))
if __name__ == "__main__":
    main()
