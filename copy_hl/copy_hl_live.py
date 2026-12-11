#!/usr/bin/env python3
"""copy_hl LIVE (solo papel). Listener persistente sobre el websocket oficial de Hyperliquid.

- Canal `trades` de las memes (cada trade trae users=[comprador, vendedor]): detecta en segundos cuándo opera
  una wallet del pool, sin el límite de 10 usuarios de las suscripciones por usuario.
- Al detectar actividad: clearinghouseState (peso 2) de esa wallet -> diff de posiciones meme -> eventos.
- Canal `allMids`: precios en tiempo real para SL/TP/tiempo del libro filtrado.
- Reconciliación: cada 60 s clearinghouseState de todo el pool; cada 5 min userFillsByTime (dedupe por hash).
Libros:
  copy_hl_filtrado: consenso k>=2 (misma moneda y dirección a la vez), SL 1,5 ATR(14,1h), TP1 2R (50 %, SL a BE),
                    TP2 3R, salida si el consenso baja de 2, salida por tiempo 72 h, sin cortos si +100 % en 48 h,
                    2,5 USDC/R, confianza 5 (+2 si k>=3, +1 finalista, +1 si k>=4).
  copy_hl_espejo:   espejo exacto de 9 wallets (abre/cierra/flip como la wallet), 100 USDC nocional fijo.
Nunca envía órdenes ni usa claves. Webhook opcional (Bearer COPYHL_WEBHOOK_TOKEN; no se imprime nunca).
"""
import asyncio, json, os, sys, time, threading, hashlib, math, urllib.request, urllib.error, traceback
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
import websockets

SRC = os.path.dirname(os.path.abspath(__file__))
API = "https://api.hyperliquid.xyz/info"
WS = "wss://api.hyperliquid.xyz/ws"
MAD = ZoneInfo("Europe/Madrid")
# Names that close the public socket (unknown or delisted). Never subscribe to them.
SKIP_COINS = {"GRIFAAIN", "SLERF"}
MEMES = ["DOGE","kPEPE","kSHIB","kBONK","kFLOKI","kLUNC","kNEIRO","WIF","POPCAT","MEME","BOME","TURBO","BRETT",
         "MOODENG","GOAT","PNUT","PENGU","FARTCOIN","SPX","TRUMP","MELANIA","PUMP","PEOPLE","MEW","NEIROETH",
         "CHILLGUY","HMSTR","NOT","GRIFFAIN","AIXBT","PURR","USELESS","CASHCAT","ANIME","DOOD","MYRO","SLERF"]
MEMESET = set(MEMES)
RISK_USD = 2.5; ESPEJO_NOTIONAL = 100.0
FEE = 0.00045; SLIP = 0.0005
SL_ATR = 1.5; TP1_R = 2.0; TP2_R = 3.0; MAX_HOLD_MS = 72 * 3600_000; PUMP_MAX = 1.0
K = 2
DEFAULT_MAX_SEC = 345 * 60

def bind_paths():
    """State files follow COPY_HL_BASE (detector-state checkout). Code stays next to this file."""
    global D, STATE_F, OUTBOX, HEART, BOOKS_JSONL, CFG
    D = os.environ.get("COPY_HL_BASE", SRC)
    os.makedirs(D, exist_ok=True)
    STATE_F = os.path.join(D, "state.json")
    OUTBOX = os.path.join(D, "events.jsonl")
    HEART = os.path.join(D, "heartbeat.json")
    BOOKS_JSONL = os.environ.get("COPY_HL_BOOKS_JSONL", os.path.join(D, "paper_books.jsonl"))
    cfg_path = os.path.join(D, "config.json")
    if not os.path.exists(cfg_path):
        cfg_path = os.path.join(SRC, "config.json")
    with open(cfg_path, encoding="utf-8") as f:
        CFG = json.load(f)

bind_paths()

def now_ms(): return int(time.time() * 1000)
def iso(ms): return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
def mad(ms): return datetime.fromtimestamp(ms / 1000, MAD).strftime("%d/%m %H:%M:%S")
def short(a): return a[:6] + "…" + a[-4:]
def log(*a): print(datetime.now(MAD).strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)

# ---------------- API REST con limitador de peso ----------------
_rl = threading.Lock(); _last = [0.0]
def hl(body, weight=2, tries=5):
    gap = weight / 15.0  # <=900 peso/min, deja margen al resto de procesos de la caja
    for i in range(tries):
        with _rl:
            slot = max(_last[0] + gap, time.time()); _last[0] = slot
        if slot > time.time(): time.sleep(slot - time.time())
        try:
            r = urllib.request.Request(API, json.dumps(body).encode(), {"Content-Type": "application/json"})
            return json.load(urllib.request.urlopen(r, timeout=20))
        except urllib.error.HTTPError as e:
            time.sleep(3 * (i + 1) * (3 if e.code == 429 else 1))
        except Exception:
            time.sleep(2 * (i + 1))
    raise RuntimeError(f"HL {body.get('type')} falló")

def positions(addr):
    s = hl({"type": "clearinghouseState", "user": addr}, 2)
    out = {}
    for p in s.get("assetPositions", []):
        p = p["position"]
        if p["coin"] in MEMESET and float(p["szi"]) != 0: out[p["coin"]] = float(p["szi"])
    return out

def candles_1h(coin, hours=60):
    t = now_ms()
    c = hl({"type": "candleSnapshot", "req": {"coin": coin, "interval": "1h", "startTime": t - hours * 3600_000, "endTime": t}}, 20)
    return [(int(x["t"]), float(x["o"]), float(x["h"]), float(x["l"]), float(x["c"])) for x in c]

def atr14(c):
    if len(c) < 16: return None
    trs = [max(c[i][2] - c[i][3], abs(c[i][2] - c[i - 1][4]), abs(c[i][3] - c[i - 1][4])) for i in range(1, len(c))]
    a = sum(trs[:14]) / 14
    for x in trs[14:]: a = (a * 13 + x) / 14
    return a

# ---------------- estado ----------------
LOCK = threading.RLock()
def load_state():
    if os.path.exists(STATE_F):
        return json.load(open(STATE_F))
    return {"version": 1, "snap": {}, "seen_wallet": {}, "filtrado": {}, "espejo": {}, "closed": [],
            "fill_hashes": [], "fills_cursor": {}, "dropped": []}
ST = load_state()
def save_state():
    with LOCK:
        ST["fill_hashes"] = ST["fill_hashes"][-20000:]
        ST["closed"] = ST["closed"][-500:]
        tmp = STATE_F + ".tmp"; json.dump(ST, open(tmp, "w")); os.replace(tmp, STATE_F)
MIDS = {}
HB = {"started": now_ms(), "last_ws_msg": 0, "last_mids": 0, "last_reconcile": 0, "last_fills_check": 0,
      "ws_trades_pool": 0, "events": 0, "ws_reconnects": 0}

def pool():
    dropped = set(x["wallet"] for x in ST["dropped"])
    dp = os.path.join(D, "dropped.json")  # escrito por refresh_pool.py (semanal)
    if os.path.exists(dp):
        try: dropped |= {x["wallet"] for x in json.load(open(dp))}
        except Exception: pass
    return [a for a in CFG["filtrado_pool"] if a not in dropped], [a for a in CFG["espejo_wallets"] if a not in dropped]

# ---------------- eventos ----------------
def _webhook_on():
    token = os.environ.get("COPYHL_WEBHOOK_TOKEN") or ""
    url = os.environ.get("COPY_HL_WEBHOOK_URL") or ""
    return bool(token and url)

def post(ev):
    token = os.environ.get("COPYHL_WEBHOOK_TOKEN") or ""
    url = os.environ.get("COPY_HL_WEBHOOK_URL") or ""
    if not token or not url:
        return "outbox_only"
    body = json.dumps({"events": [ev]}, ensure_ascii=False).encode()
    hdr = {"Content-Type": "application/json", "Authorization": "Bearer " + token}
    try:
        req = urllib.request.Request(url, body, hdr, method="POST")
        with urllib.request.urlopen(req, timeout=20) as r: return f"http_{r.status}"
    except urllib.error.HTTPError as e: return f"http_{e.code}"
    except Exception as e: return "error_" + type(e).__name__

def _ensure_parent(path):
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)

def emit(ev):
    ev.update(paper=True, source="copy_hl_live", solo_papel="Solo papel (simulación). No es una recomendación de dinero real.")
    with LOCK:
        ids = ST.setdefault("event_ids", [])
        if ev["event_id"] in ids: return
        ids.append(ev["event_id"]); ST["event_ids"] = ids[-5000:]
    st = post(ev)
    rec = {"received_at": iso(now_ms()), "received_at_madrid": datetime.now(MAD).isoformat(timespec="milliseconds"),
           "source": "copy_hl_live", "post_status": st, "payload": ev}
    _ensure_parent(OUTBOX); _ensure_parent(BOOKS_JSONL)
    with open(OUTBOX, "a") as f: f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    with open(BOOKS_JSONL, "a") as f: f.write(json.dumps({k: rec[k] for k in ("received_at", "received_at_madrid", "source", "payload")}, ensure_ascii=False) + "\n")
    HB["events"] += 1
    log("EVENTO", ev["type"], ev.get("coin"), ev.get("side"), ev.get("exit_reason") or "", st)

def maybe_gap():
    """One copy_hl_engine_gap if the previous heartbeat is older than 30 minutes."""
    if not os.path.exists(HEART):
        return None
    try:
        with open(HEART, encoding="utf-8") as f:
            hb = json.load(f)
    except Exception:
        return None
    ts = hb.get("now") or hb.get("started")
    if not ts:
        return None
    age_ms = now_ms() - int(ts)
    if age_ms <= 30 * 60 * 1000:
        return None
    eid = f"copy_hl_engine_gap:{int(ts)}"
    with LOCK:
        if eid in ST.get("event_ids", []):
            return None
    ev = {"type": "copy_hl_engine_gap", "event_id": eid, "gap_sec": int(age_ms / 1000),
          "gap_min": round(age_ms / 60000, 1), "heartbeat_ts": int(ts), "coin": None, "side": None}
    emit(ev)
    save_state()
    return ev

def px_entry(mid, side): return mid * (1 + SLIP * side)
def px_exit(mid, side): return mid * (1 - SLIP * side)

# ---------------- libro espejo ----------------
def espejo_open(w, coin, side, sig_t, why):
    mid = MIDS.get(coin)
    if not mid: log("espejo sin precio", coin); return
    e = px_entry(mid, side); t = now_ms()
    key = f"{w}|{coin}"
    pos = dict(wallet=w, coin=coin, side=side, entry=e, entry_t=t, signal_t=sig_t, size=ESPEJO_NOTIONAL / e)
    ST["espejo"][key] = pos
    emit({"type": "copy_hl_espejo_fill", "book": "copy_hl_espejo", "coin": coin, "side": "long" if side > 0 else "short",
          "side_label": "largo" if side > 0 else "corto", "wallet": short(w), "entry": e, "sl": None, "tp1": None, "tp2": None,
          "rr": None, "confidence": 3, "notional_usd": ESPEJO_NOTIONAL,
          "reason": f"Espejo de {short(w)}: {why}. Sin SL/TP; sale cuando sale la wallet.",
          "signal_time": iso(sig_t), "entry_time": iso(t), "lag_s": round((t - sig_t) / 1000, 1),
          "event_id": f"copy_hl_espejo_fill:{w}:{coin}:{sig_t}"})

def espejo_close(w, coin, sig_t, reason):
    key = f"{w}|{coin}"; pos = ST["espejo"].pop(key, None)
    if not pos: return
    mid = MIDS.get(coin) or pos["entry"]
    x = px_exit(mid, pos["side"]); t = now_ms()
    gross = pos["side"] * (x - pos["entry"]) * pos["size"]
    fees = FEE * (pos["entry"] + x) * pos["size"]
    net = gross - fees
    ST["closed"].append(dict(book="espejo", **pos, exit=x, exit_t=t, net=net, reason=reason))
    emit({"type": "copy_hl_espejo_exit", "book": "copy_hl_espejo", "coin": coin, "side": "long" if pos["side"] > 0 else "short",
          "side_label": "largo" if pos["side"] > 0 else "corto", "wallet": short(w), "entry": pos["entry"], "exit": x,
          "exit_reason": reason, "pnl_usd": round(net, 4), "pnl_pct": round(100 * net / ESPEJO_NOTIONAL, 3),
          "sl": None, "tp1": None, "tp2": None, "rr": None, "confidence": 3,
          "reason": f"La wallet {short(w)} {'cerró' if reason == 'wallet_cerro' else 'dio la vuelta' if reason == 'wallet_flip' else reason}.",
          "signal_time": iso(sig_t), "entry_time": iso(pos["entry_t"]), "exit_time": iso(t), "lag_s": round((t - sig_t) / 1000, 1),
          "event_id": f"copy_hl_espejo_exit:{w}:{coin}:{pos['signal_t']}"})

# ---------------- libro filtrado ----------------
def holders(coin, side):
    fp, _ = pool()
    return sorted(w for w in fp if (ST["snap"].get(w, {}).get(coin, 0) * side) > 0)

def conf(k, hs):
    c = 5 + (2 if k >= 3 else 0) + (1 if k >= 4 else 0) + (1 if set(hs) & set(CFG["finalists"]) else 0)
    return min(c, 9)

def filtrado_try_open(coin, side, sig_t, hs):
    if coin in ST["filtrado"]: return
    mid = MIDS.get(coin)
    if not mid: return
    try:
        c = candles_1h(coin, 60)
    except Exception as e:
        log("velas", coin, e); return
    a = atr14(c)
    if not a: log("filtrado sin ATR", coin); return
    up48 = None
    if len(c) >= 49: up48 = c[-1][4] / c[-49][4] - 1
    if side < 0 and up48 is not None and up48 > PUMP_MAX:
        log("filtrado bloqueado: corto contra pump", coin, round(up48 * 100, 1)); return
    e = px_entry(mid, side); R = SL_ATR * a
    sl = e - side * R; tp1 = e + side * TP1_R * R; tp2 = e + side * TP2_R * R
    size = RISK_USD / R; t = now_ms(); k = len(hs); cf = conf(k, hs)
    ST["filtrado"][coin] = dict(coin=coin, side=side, entry=e, entry_t=t, signal_t=sig_t, sl=sl, sl0=sl, tp1=tp1, tp2=tp2,
                                R=R, size=size, k=k, holders=hs, conf=cf, tp1_done=False, realized=0.0, atr=a, up48=up48)
    emit({"type": "copy_hl_filtrado_fill", "book": "copy_hl_filtrado", "coin": coin, "side": "long" if side > 0 else "short",
          "side_label": "largo" if side > 0 else "corto", "entry": e, "sl": sl, "tp1": tp1, "tp2": tp2, "rr": TP1_R, "rr_tp2": TP2_R,
          "confidence": cf, "k": k, "holders": [short(h) for h in hs], "atr_1h": a, "up48_pct": None if up48 is None else round(100 * up48, 1),
          "risk_usd": RISK_USD, "size_coins": size,
          "reason": f"Consenso: {k} wallets del pool {'largas' if side > 0 else 'cortas'} a la vez en {coin}"
                    + (" (refuerzo k≥3)" if k >= 3 else "") + ". SL 1,5 ATR, TP1 2R (50 %), TP2 3R, máx 72 h.",
          "signal_time": iso(sig_t), "entry_time": iso(t), "lag_s": round((t - sig_t) / 1000, 1),
          "event_id": f"copy_hl_filtrado_fill:{coin}:{sig_t}"})

def filtrado_close(coin, px, reason, frac=1.0):
    p = ST["filtrado"].get(coin)
    if not p: return
    side = p["side"]; t = now_ms()
    part = frac if not p["tp1_done"] or frac == 1.0 else 1.0
    qty_frac = (0.5 if p["tp1_done"] else 1.0) if frac == 1.0 else frac
    r_part = qty_frac * (side * (px - p["entry"]) / p["R"]) - qty_frac * FEE * (p["entry"] + px) * p["size"] / RISK_USD
    p["realized"] += r_part
    if frac < 1.0:
        p["tp1_done"] = True; p["sl"] = p["entry"]  # SL a break-even
        log("filtrado TP1 parcial", coin, round(r_part, 2)); return
    ST["filtrado"].pop(coin)
    r = p["realized"]; net = r * RISK_USD
    ST["closed"].append(dict(book="filtrado", **p, exit=px, exit_t=t, r=r, net=net, reason=reason))
    txt = {"sl": "Stop loss", "tp2": "TP2 alcanzado", "be": "Stop en break-even tras TP1", "consenso": "El consenso bajó de 2 wallets",
           "tiempo": "Salida por tiempo (72 h)"}.get(reason, reason)
    emit({"type": "copy_hl_filtrado_exit", "book": "copy_hl_filtrado", "coin": coin, "side": "long" if side > 0 else "short",
          "side_label": "largo" if side > 0 else "corto", "entry": p["entry"], "exit": px, "sl": p["sl0"], "tp1": p["tp1"], "tp2": p["tp2"],
          "rr": TP1_R, "confidence": p["conf"], "tp1_hit": p["tp1_done"], "exit_reason": reason, "r": round(r, 3), "pnl_usd": round(net, 4),
          "reason": txt, "signal_time": iso(p["signal_t"]), "entry_time": iso(p["entry_t"]), "exit_time": iso(t),
          "event_id": f"copy_hl_filtrado_exit:{coin}:{p['signal_t']}"})

def check_levels():
    for coin in list(ST["filtrado"]):
        p = ST["filtrado"][coin]; m = MIDS.get(coin)
        if not m: continue
        s = p["side"]
        if (m - p["sl"]) * s <= 0:
            filtrado_close(coin, p["sl"] * (1 - SLIP * s), "be" if p["tp1_done"] else "sl")
        elif not p["tp1_done"] and (m - p["tp1"]) * s >= 0:
            filtrado_close(coin, p["tp1"], "tp1", frac=0.5)
        elif (m - p["tp2"]) * s >= 0:
            filtrado_close(coin, p["tp2"], "tp2")
        elif now_ms() - p["entry_t"] > MAX_HOLD_MS:
            filtrado_close(coin, px_exit(m, s), "tiempo")

# ---------------- diff de posiciones ----------------
def apply_snapshot(w, new, sig_t, source):
    with LOCK:
        first = w not in ST["seen_wallet"]
        old = ST["snap"].get(w, {})
        ST["snap"][w] = new
        if first:
            ST["seen_wallet"][w] = now_ms()  # posiciones heredadas: no se copian
            return
        _, ep = pool()
        changed = set()
        for coin in set(old) | set(new):
            o, n = old.get(coin, 0.0), new.get(coin, 0.0)
            so, sn = (o > 0) - (o < 0), (n > 0) - (n < 0)
            if so == sn: continue
            changed.add(coin)
            if w in ep:
                if so != 0: espejo_close(w, coin, sig_t, "wallet_flip" if sn != 0 else "wallet_cerro")
                if sn != 0: espejo_open(w, coin, sn, sig_t, ("abrió " if so == 0 else "dio la vuelta a ") + ("largo" if sn > 0 else "corto") + f" en {coin} ({source})")
        for coin in changed:
            for side in (1, -1):
                hs = holders(coin, side)
                prev = [x for x in ST.get("cons", {}).get(f"{coin}|{side}", [])]
                ST.setdefault("cons", {})[f"{coin}|{side}"] = hs
                if len(hs) >= K and len(prev) < K:
                    filtrado_try_open(coin, side, sig_t, hs)
                p = ST["filtrado"].get(coin)
                if p and p["side"] == side and len(hs) < K:
                    m = MIDS.get(coin)
                    if m: filtrado_close(coin, px_exit(m, side), "consenso")
        save_state()

DIRTY = {}
def worker():
    while True:
        try:
            items = []
            with LOCK:
                for w, t in list(DIRTY.items()):
                    items.append((w, t)); DIRTY.pop(w)
            for w, t in items:
                try: apply_snapshot(w, positions(w), t, "ws")
                except Exception as e: log("worker", short(w), e); DIRTY.setdefault(w, t)
            with LOCK:
                check_levels()
            time.sleep(0.5)
        except Exception:
            log("worker error", traceback.format_exc()[-300:]); time.sleep(2)

def reconcile_loop():
    while True:
        try:
            fp, ep = pool()
            for w in sorted(set(fp) | set(ep)):
                apply_snapshot(w, positions(w), now_ms(), "reconcile")
            HB["last_reconcile"] = now_ms()
            if not MIDS or now_ms() - HB["last_mids"] > 30000:
                m = hl({"type": "allMids"}, 2); MIDS.update({k: float(v) for k, v in m.items() if k in MEMESET})
        except Exception as e:
            log("reconcile", e)
        time.sleep(60)

def fills_check_loop():
    """Red de seguridad: fills nuevos por userFillsByTime (dedupe por hash+tid). Si hay fills de memes que el WS no marcó,
    fuerza un snapshot de esa wallet."""
    while True:
        time.sleep(300)
        try:
            fp, ep = pool(); missed = 0
            for w in sorted(set(fp) | set(ep)):
                since = ST["fills_cursor"].get(w, now_ms() - 600_000)
                fs = hl({"type": "userFillsByTime", "user": w, "startTime": since, "aggregateByTime": False}, 21)
                hs = set(ST["fill_hashes"]); new_meme = False
                for f in fs or []:
                    key = f"{f['hash']}:{f['tid']}"
                    if key in hs: continue
                    ST["fill_hashes"].append(key)
                    if f["coin"] in MEMESET: new_meme = True
                    ST["fills_cursor"][w] = max(ST["fills_cursor"].get(w, 0), int(f["time"]) + 1)
                ST["fills_cursor"].setdefault(w, since)
                if new_meme:
                    missed += 1
                    with LOCK: DIRTY.setdefault(w, now_ms())
            HB["last_fills_check"] = now_ms(); HB["fills_check_wallets_with_new"] = missed
            save_state()
        except Exception as e:
            log("fills_check", e)

def weekly_refresh_loop():
    """Lunes 06:00-06:59 Madrid: ejecuta refresh_pool.py una vez por semana ISO; cierra espejos de wallets retiradas."""
    import subprocess
    while True:
        try:
            n = datetime.now(MAD); wk = n.strftime("%G-W%V")
            if n.weekday() == 0 and n.hour == 6 and ST.get("last_refresh_week") != wk:
                r = subprocess.run([sys.executable, os.path.join(SRC, "refresh_pool.py")], capture_output=True, text=True, timeout=3600)
                log("refresco semanal:", (r.stdout or r.stderr)[-300:])
                with LOCK:
                    ST["last_refresh_week"] = wk
                    fp, ep = pool()
                    for key in list(ST["espejo"]):
                        w, coin = key.split("|")
                        if w not in ep: espejo_close(w, coin, now_ms(), "wallet_retirada")
                    save_state()
        except Exception as e:
            log("refresh", e)
        time.sleep(300)

def heartbeat_loop():
    while True:
        try:
            hb = dict(HB, now=now_ms(), now_madrid=datetime.now(MAD).isoformat(timespec="seconds"),
                      open_filtrado=list(ST["filtrado"]), open_espejo=list(ST["espejo"]), pid=os.getpid())
            tmp = HEART + ".tmp"; json.dump(hb, open(tmp, "w")); os.replace(tmp, HEART)
        except Exception as e:
            log("heartbeat", e)
        time.sleep(10)

def _max_seconds():
    raw = (os.environ.get("COPY_HL_MAX_SECONDS") or "").strip()
    try:
        n = int(raw) if raw else DEFAULT_MAX_SEC
    except ValueError:
        n = DEFAULT_MAX_SEC
    return DEFAULT_MAX_SEC if n <= 0 else n

def _shutdown_after(seconds):
    time.sleep(seconds)
    log("parada programada tras", seconds, "s; guardando estado")
    try:
        save_state()
        hb = dict(HB, now=now_ms(), now_madrid=datetime.now(MAD).isoformat(timespec="seconds"),
                  open_filtrado=list(ST["filtrado"]), open_espejo=list(ST["espejo"]), pid=os.getpid())
        tmp = HEART + ".tmp"; json.dump(hb, open(tmp, "w")); os.replace(tmp, HEART)
    except Exception:
        log("parada", traceback.format_exc()[-200:])
    os._exit(0)

async def ws_main():
    fp, ep = pool(); watch = set(fp) | set(ep)
    meta = hl({"type": "meta"}, 20)
    listed = {u["name"] for u in meta["universe"] if not u.get("isDelisted")}
    coins = [c for c in MEMES if c in listed and c not in SKIP_COINS]
    log("WS memes suscritas:", len(coins), "wallets vigiladas:", len(watch))
    while True:
        try:
            async with websockets.connect(WS, ping_interval=20, max_size=None) as ws:
                await ws.send(json.dumps({"method": "subscribe", "subscription": {"type": "allMids"}}))
                for c in coins:
                    await ws.send(json.dumps({"method": "subscribe", "subscription": {"type": "trades", "coin": c}}))
                while True:
                    msg = json.loads(await asyncio.wait_for(ws.recv(), 90))
                    HB["last_ws_msg"] = now_ms()
                    ch = msg.get("channel")
                    if ch == "allMids":
                        mids = msg["data"].get("mids", {})
                        MIDS.update({k: float(v) for k, v in mids.items() if k in MEMESET}); HB["last_mids"] = now_ms()
                    elif ch == "trades":
                        for t in msg["data"]:
                            for u in t.get("users") or []:
                                u = u.lower()
                                if u in watch:
                                    HB["ws_trades_pool"] += 1
                                    with LOCK: DIRTY.setdefault(u, int(t["time"]))
        except Exception as e:
            HB["ws_reconnects"] += 1
            log("WS reconecta:", type(e).__name__, str(e)[:100]); await asyncio.sleep(3)

# Fills opened at 06:37 UTC on 11 Dec 2026 from positions the wallets already held.
BUG_EVENT_IDS = frozenset({
    "copy_hl_espejo_fill:0xb5ce8de93be2e138fb56ad4ecd88129a0cfb1a14:CASHCAT:1796971033165",
    "copy_hl_filtrado_fill:CASHCAT:1796971033165",
    "copy_hl_espejo_fill:0xfbd145a517a057dfaf3b3cd60d92e352d7a640fd:DOGE:1796971036667",
    "copy_hl_espejo_fill:0xfbd145a517a057dfaf3b3cd60d92e352d7a640fd:PUMP:1796971036667",
    "copy_hl_espejo_fill:0xfbd145a517a057dfaf3b3cd60d92e352d7a640fd:TRUMP:1796971036667",
    "copy_hl_espejo_fill:0xfbd145a517a057dfaf3b3cd60d92e352d7a640fd:FARTCOIN:1796971036667",
    "copy_hl_espejo_fill:0xfbd145a517a057dfaf3b3cd60d92e352d7a640fd:kPEPE:1796971036667",
})
VOID_EVENT_ID = "copy_hl_void:inherited-startup-2026-12-11"
VOID_REASON = "inherited at startup (bug)"
BUG_LOG_IDS = BUG_EVENT_IDS | {eid.replace("_fill:", "_exit:", 1) for eid in BUG_EVENT_IDS}

def _sign(sz):
    sz = float(sz or 0)
    return (sz > 0) - (sz < 0)

def _heartbeat_ts():
    if not os.path.exists(HEART):
        return None
    try:
        with open(HEART, encoding="utf-8") as f:
            hb = json.load(f)
    except Exception:
        return None
    ts = hb.get("now") or hb.get("started")
    return int(ts) if ts else None

def _coins_filled_after(wallet, since_ms):
    """Meme coins with a fill strictly after the last saved heartbeat. Older fills stay baseline."""
    fs = hl({"type": "userFillsByTime", "user": wallet, "startTime": int(since_ms), "aggregateByTime": False}, 21)
    coins = set()
    seen = set(ST.get("fill_hashes") or [])
    for f in fs or []:
        key = f"{f.get('hash')}:{f.get('tid')}"
        try:
            ts = int(f.get("time") or 0)
        except (TypeError, ValueError):
            ts = 0
        if key not in seen and f.get("hash"):
            ST.setdefault("fill_hashes", []).append(key)
            seen.add(key)
        if ts:
            ST.setdefault("fills_cursor", {})[wallet] = max(ST["fills_cursor"].get(wallet, 0), ts + 1)
        if f.get("coin") in MEMESET and ts > int(since_ms):
            coins.add(f["coin"])
    return coins

def _mark_log_voided(path, event_ids):
    if not path or not os.path.exists(path):
        return 0
    lines = []
    n = 0
    with open(path, encoding="utf-8") as f:
        raw = f.read().splitlines()
    for ln in raw:
        if not ln.strip():
            continue
        try:
            rec = json.loads(ln)
        except json.JSONDecodeError:
            lines.append(ln)
            continue
        payload = rec.get("payload") if isinstance(rec, dict) else None
        eid = payload.get("event_id") if isinstance(payload, dict) else rec.get("event_id") if isinstance(rec, dict) else None
        if eid in event_ids:
            if isinstance(payload, dict):
                payload["voided"] = True
                payload["void_reason"] = VOID_REASON
                for k in ("pnl_usd", "pnl_pct", "r", "net"):
                    if k in payload:
                        payload[k] = None
                rec["payload"] = payload
            rec["voided"] = True
            rec["void_reason"] = VOID_REASON
            lines.append(json.dumps(rec, ensure_ascii=False))
            n += 1
        else:
            lines.append(ln)
    if n:
        _ensure_parent(path)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        os.replace(tmp, path)
    return n

def void_inherited_startup_bug():
    """Drop the seven startup fills. No exit alert and no P&L."""
    with LOCK:
        if VOID_EVENT_ID in ST.get("event_ids", []):
            return None
        known = BUG_EVENT_IDS & set(ST.get("event_ids") or [])
        removed = []
        for key in list((ST.get("espejo") or {})):
            pos = ST["espejo"][key]
            eid = f"copy_hl_espejo_fill:{pos.get('wallet')}:{pos.get('coin')}:{pos.get('signal_t')}"
            if eid not in BUG_EVENT_IDS:
                continue
            ST["espejo"].pop(key, None)
            removed.append({"book": "copy_hl_espejo", "wallet": pos.get("wallet"), "coin": pos.get("coin"),
                            "side": "long" if pos.get("side", 0) > 0 else "short", "event_id": eid})
        pos = (ST.get("filtrado") or {}).get("CASHCAT")
        fid = f"copy_hl_filtrado_fill:CASHCAT:{pos.get('signal_t')}" if pos else None
        if pos and fid in BUG_EVENT_IDS:
            ST["filtrado"].pop("CASHCAT", None)
            removed.append({"book": "copy_hl_filtrado", "wallet": None, "coin": "CASHCAT",
                            "side": "long" if pos.get("side", 0) > 0 else "short", "event_id": fid,
                            "holders": pos.get("holders")})
        if not known and not removed:
            return None
        sigs = {1796971033165, 1796971036667}
        coins = {"CASHCAT", "DOGE", "PUMP", "TRUMP", "FARTCOIN", "kPEPE"}
        ST["closed"] = [c for c in (ST.get("closed") or [])
                        if not (c.get("signal_t") in sigs and c.get("coin") in coins)]
        _mark_log_voided(OUTBOX, BUG_LOG_IDS)
        _mark_log_voided(BOOKS_JSONL, BUG_LOG_IDS)
        ev = {"type": "copy_hl_void", "event_id": VOID_EVENT_ID, "reason": VOID_REASON,
              "positions": removed or [{"event_id": eid} for eid in sorted(known)]}
        emit(ev)
        save_state()
        return ev

def startup_baseline():
    """Positions held at startup are inherited. A handoff gap counts only with a fill after the last heartbeat."""
    hb = _heartbeat_ts()
    fp, ep = pool()
    wallets = sorted(set(fp) | set(ep))
    live = {}
    for w in wallets:
        try:
            live[w] = positions(w)
        except Exception as e:
            log("baseline", short(w), e)
    confirmed = {}
    for w, new in live.items():
        saved = (ST.setdefault("snap", {})).get(w, {})
        changed = set()
        for coin in set(saved) | set(new):
            so, sn = _sign(saved.get(coin, 0.0)), _sign(new.get(coin, 0.0))
            if so != sn:
                changed.add(coin)
        hit = set()
        if changed and hb is not None:
            try:
                hit = changed & _coins_filled_after(w, hb)
            except Exception as e:
                log("baseline fills", short(w), e)
                hit = set()
        base = {c: float(sz) for c, sz in new.items()}
        if hit:
            for coin in hit:
                if coin in saved:
                    base[coin] = float(saved[coin])
                else:
                    base.pop(coin, None)
            confirmed[w] = new
        ST.setdefault("snap", {})[w] = base
        ST.setdefault("seen_wallet", {}).setdefault(w, now_ms())
    ST["cons"] = {}
    for coin in MEMES:
        for side in (1, -1):
            ST["cons"][f"{coin}|{side}"] = holders(coin, side)
    save_state()
    for w, new in confirmed.items():
        apply_snapshot(w, new, now_ms(), "gap")

def main():
    os.makedirs(D, exist_ok=True)
    maybe_gap()
    log("copy_hl_live arranca (solo papel). Webhook:",
        "configurado (webhook configured)" if _webhook_on() else "no configurado (solo outbox + paper_books.jsonl)")
    threading.Thread(target=_shutdown_after, args=(_max_seconds(),), daemon=True).start()
    m = hl({"type": "allMids"}, 2); MIDS.update({k: float(v) for k, v in m.items() if k in MEMESET})
    void_inherited_startup_bug()
    startup_baseline()
    for fn in (worker, reconcile_loop, fills_check_loop, heartbeat_loop, weekly_refresh_loop):
        threading.Thread(target=fn, daemon=True).start()
    asyncio.run(ws_main())

if __name__ == "__main__":
    main()
