"""Reconstrucción de round trips (posición 0 -> ... -> 0) por moneda a partir de userFills.
Maneja cierres parciales, aumentos y 'flips' (el fill se parte en cierre + apertura del trip nuevo).
Si el historial empieza con posición abierta o se pierde continuidad, ese trip se descarta."""
def _new(c, d, t, px, q, fee, maker):
    return dict(coin=c, dir=d, t0=t, eq=q, ev=q * px, xq=0.0, xv=0.0, pnl=0.0, fees=fee, nfills=1,
                maker=int(maker), max_notional=q * px, t_last_add=t, p_first=px)
def build_trips(fills, coins=None, with_open=False):
    by = {}
    for f in fills:
        if coins is not None and f["coin"] not in coins: continue
        by.setdefault(f["coin"], []).append(f)
    trips = []
    for c, fs in by.items():
        # dentro del mismo ms el tid no da el orden de ejecución: encadenamos por startPosition
        fs.sort(key=lambda x: (x["time"], float(x["startPosition"]) * (1 if x["side"] == "B" else -1)))
        cur = None; pos = None
        for f in fs:
            sp = float(f["startPosition"]); sz = float(f["sz"]); px = float(f["px"]); t = f["time"]
            s = 1 if f["side"] == "B" else -1
            fee = float(f["fee"]); cp = float(f["closedPnl"]); mk = not f.get("crossed", True)
            if pos is not None and abs(sp - pos) > 1e-6 * max(1.0, abs(sp)):
                cur = None  # discontinuidad
            newpos = sp + s * sz
            if abs(sp) < 1e-12:
                cur = _new(c, s, t, px, sz, fee, mk) if sz > 0 else None
            elif cur is not None:
                cur["nfills"] += 1; cur["maker"] += mk
                if s == cur["dir"]:  # aumenta
                    cur["eq"] += sz; cur["ev"] += sz * px; cur["fees"] += fee; cur["t_last_add"] = t
                    cur["max_notional"] = max(cur["max_notional"], abs(newpos) * px)
                else:
                    qc = min(sz, abs(sp)); qo = sz - qc
                    cur["xq"] += qc; cur["xv"] += qc * px; cur["pnl"] += cp
                    cur["fees"] += fee * (qc / sz)
                    if qc >= abs(sp) - 1e-12:  # cerrado
                        cur.update(t1=t, entry_px=cur["ev"] / cur["eq"], exit_px=cur["xv"] / cur["xq"], p_last=px)
                        cur["net"] = cur["pnl"] - cur["fees"]
                        trips.append(cur); cur = None
                        if qo > 1e-12:
                            cur = _new(c, s, t, px, qo, fee * (qo / sz), mk)
            pos = newpos
        if with_open and cur is not None:
            cur.update(t1=None, entry_px=cur["ev"] / cur["eq"], exit_px=None, open_qty=cur["eq"] - cur["xq"], net=cur["pnl"] - cur["fees"])
            trips.append(cur)
    trips.sort(key=lambda t: t["t0"])
    return trips
