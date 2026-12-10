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
Nunca envía órdenes ni usa claves. El webhook es un POST Bearer; si falta el token solo se anota.

PAPER ONLY. The only market endpoints are the public info API and the public websocket.
"""
import asyncio, json, os, sys, time, threading, math, urllib.request, urllib.error, traceback
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
import websockets

SRC = os.path.dirname(os.path.abspath(__file__))
API = "https://api.hyperliquid.xyz/info"
WS = "wss://api.hyperliquid.xyz/ws"
MAD = ZoneInfo("Europe/Madrid")
INFO_HOST = "api.hyperliquid.xyz"

# Universe seeded by state.seed.json (cons keys) plus GRIFFAIN, which appears in snaps.
MEME_COINS = (
    "AIXBT", "ANIME", "BOME", "BRETT", "CASHCAT", "CHILLGUY", "DOGE", "DOOD", "FARTCOIN", "GOAT",
    "GRIFAAIN", "GRIFFAIN", "HMSTR", "MELANIA", "MEME", "MEW", "MOODENG", "MYRO", "NEIROETH", "NOT",
    "PENGU", "PEOPLE", "PNUT", "POPCAT", "PUMP", "PURR", "SLERF", "SPX", "TRUMP", "TURBO", "USELESS",
    "WIF", "kBONK", "kFLOKI", "kLUNC", "kNEIRO", "kPEPE", "kSHIB",
)
MEMESET = frozenset(MEME_COINS)

RISK_USD = 2.5
ESPEJO_NOTIONAL = 100.0
TAKER = 0.00045
MAKER = 0.0005
SL_ATR = 1.5
TP1_R = 2.0
TP2_R = 3.0
MAX_HOLD_MS = 72 * 3600 * 1000
PUMP_48H = 1.0  # +100%
K_OPEN = 2
DUST = 1e-9
DEFAULT_MAX_SEC = 345 * 60
GAP_SEC = 30 * 60
SENT_CAP = 4000
HASH_CAP = 5000
JSONL_CAP = 4000

_rest_lock = threading.Lock()
_rest_next = 0.0


def base_dir():
    return os.environ.get("COPY_HL_BASE", SRC)


def now_ms():
    return int(time.time() * 1000)


def madrid_iso(ms=None):
    dt = datetime.fromtimestamp((ms if ms is not None else now_ms()) / 1000, MAD)
    return dt.isoformat(timespec="seconds")


def sign_of(sz):
    if sz > DUST:
        return 1
    if sz < -DUST:
        return -1
    return 0


def _lock_path():
    os.makedirs(base_dir(), exist_ok=True)
    return os.path.join(base_dir(), ".lock")


def atomic_write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def append_jsonl(path, obj, cap=JSONL_CAP):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    line = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    lines = []
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            lines = [ln for ln in f.read().splitlines() if ln.strip()]
    lines.append(line)
    if len(lines) > cap:
        lines = lines[-cap:]
    atomic_write(path, "\n".join(lines) + "\n")


def hl(body, timeout=60):
    """POST the public info endpoint. `timeout` is seconds (refresh_pool passes 120 and 103)."""
    global _rest_next
    if isinstance(body, dict) and body.get("type") not in {
        "clearinghouseState", "userFillsByTime", "candleSnapshot", "allMids", "meta",
    }:
        raise RuntimeError("solo se permite la info API pública")
    data = json.dumps(body).encode()
    delay = 1.5
    last_err = None
    for attempt in range(5):
        with _rest_lock:
            wait = _rest_next - time.time()
            if wait > 0:
                time.sleep(wait)
            _rest_next = time.time() + 0.12
        req = urllib.request.Request(
            API, data=data, headers={"Content-Type": "application/json"}, method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code == 429:
                time.sleep(delay)
                delay = min(delay * 2, 20)
                continue
            time.sleep(min(delay, 5))
        except Exception as e:
            last_err = e
            time.sleep(min(delay, 5))
            delay = min(delay * 2, 20)
    print(f"HL info falló ({type(last_err).__name__})", flush=True)
    return None


def load_json(path, default):
    if not os.path.exists(path):
        return default
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def empty_state():
    return {
        "version": 1,
        "snap": {},
        "seen_wallet": {},
        "filtrado": {},
        "espejo": {},
        "closed": [],
        "fill_hashes": [],
        "fills_cursor": {},
        "dropped": [],
        "cons": {f"{c}|{s}": [] for c in MEME_COINS for s in (1, -1)},
        "sent": [],
        "gap_for": None,
        "week_refresh": None,
        "last_close": {},
    }


def load_state():
    path = os.path.join(base_dir(), "state.json")
    st = load_json(path, None)
    if not isinstance(st, dict):
        st = empty_state()
    base = empty_state()
    for k, v in base.items():
        st.setdefault(k, v)
    if not isinstance(st.get("snap"), dict):
        st["snap"] = {}
    if not isinstance(st.get("cons"), dict):
        st["cons"] = {}
    for c in MEME_COINS:
        st["cons"].setdefault(f"{c}|1", [])
        st["cons"].setdefault(f"{c}|-1", [])
    st["sent"] = list(st.get("sent") or [])
    st["fill_hashes"] = list(st.get("fill_hashes") or [])
    return st


def save_state(st):
    path = os.path.join(base_dir(), "state.json")
    st["fill_hashes"] = st["fill_hashes"][-HASH_CAP:]
    st["sent"] = st["sent"][-SENT_CAP:]
    st["closed"] = (st.get("closed") or [])[-400:]
    atomic_write(path, json.dumps(st, ensure_ascii=False, separators=(",", ":")))


def load_config():
    path = os.path.join(base_dir(), "config.json")
    if not os.path.exists(path):
        src = os.path.join(SRC, "config.json")
        with open(src, encoding="utf-8") as f:
            atomic_write(path, f.read())
    cfg = load_json(path, {})
    return cfg


def dropped_wallets(st):
    out = set()
    raw = st.get("dropped") or []
    if not raw:
        path = os.path.join(base_dir(), "dropped.json")
        if os.path.exists(path):
            raw = load_json(path, [])
            st["dropped"] = raw
    for item in raw:
        if isinstance(item, dict) and item.get("wallet"):
            out.add(item["wallet"].lower())
        elif isinstance(item, str):
            out.add(item.lower())
    return out


def pool_wallets(cfg, st):
    gone = dropped_wallets(st)
    fil = [w.lower() for w in cfg.get("filtrado_pool") or [] if w.lower() not in gone]
    esp = [w.lower() for w in cfg.get("espejo_wallets") or [] if w.lower() not in gone]
    fins = {w.lower() for w in cfg.get("finalists") or []}
    return fil, esp, fins


def positions_from_state(payload):
    """coin -> signed size. Only meme coins."""
    out = {}
    if not isinstance(payload, dict):
        return out
    for ap in payload.get("assetPositions") or []:
        pos = ap.get("position") or {}
        coin = pos.get("coin")
        if coin not in MEMESET:
            continue
        try:
            sz = float(pos.get("szi") or 0)
        except (TypeError, ValueError):
            continue
        if sign_of(sz) == 0:
            continue
        out[coin] = sz
    return out


def fetch_positions(wallet):
    body = hl({"type": "clearinghouseState", "user": wallet}, 30)
    return positions_from_state(body) if body else None


def cons_key(coin, side):
    return f"{coin}|{side}"


def recompute_cons(st, fil_wallets):
    """Return new cons map from snaps. Does not mutate."""
    cons = {f"{c}|{s}": [] for c in MEME_COINS for s in (1, -1)}
    fil = set(fil_wallets)
    for w, coins in (st.get("snap") or {}).items():
        if w not in fil or not isinstance(coins, dict):
            continue
        for coin, sz in coins.items():
            side = sign_of(float(sz))
            if side == 0 or coin not in MEMESET:
                continue
            cons[cons_key(coin, side)].append(w)
    for k in cons:
        cons[k] = sorted(set(cons[k]))
    return cons


def confidence(k, wallets, finals):
    score = 5
    if k >= 3:
        score += 2
    if k >= 4:
        score += 1
    if any(w in finals for w in wallets):
        score += 1
    return score


def atr14(candles):
    """Wilder ATR(14) from 1h candles: list of dicts with h, l, c."""
    if not candles or len(candles) < 15:
        return None
    rows = candles[-15:]
    prev = float(rows[0]["c"])
    trs = []
    for row in rows[1:]:
        h, l, c = float(row["h"]), float(row["l"]), float(row["c"])
        trs.append(max(h - l, abs(h - prev), abs(l - prev)))
        prev = c
    if len(trs) < 14:
        return None
    return sum(trs[-14:]) / 14.0


def candle_cache_get(cache, coin, now):
    hit = cache.get(coin)
    if hit and now - hit[0] < 10 * 60 * 1000:
        return hit[1]
    end = now
    start = end - 80 * 3600 * 1000
    raw = hl({"type": "candleSnapshot", "req": {
        "coin": coin, "interval": "1h", "startTime": start, "endTime": end,
    }}, 60)
    rows = raw if isinstance(raw, list) else []
    cache[coin] = (now, rows)
    return rows


def pumped_48h(rows):
    if not rows or len(rows) < 49:
        return False
    try:
        old = float(rows[-49]["c"])
        new = float(rows[-1]["c"])
    except (KeyError, TypeError, ValueError):
        return False
    if old <= 0:
        return False
    return (new / old - 1) >= PUMP_48H


def mid_price(mids, coin):
    raw = (mids or {}).get(coin)
    try:
        px = float(raw)
    except (TypeError, ValueError):
        return None
    if px <= 0 or math.isnan(px):
        return None
    return px


def levels(entry, side, atr):
    dist = SL_ATR * atr
    if dist <= 0 or entry <= 0:
        return None
    if side == 1:
        sl = entry - dist
        risk = entry - sl
        tp1 = entry + TP1_R * risk
        tp2 = entry + TP2_R * risk
    else:
        sl = entry + dist
        risk = sl - entry
        tp1 = entry - TP1_R * risk
        tp2 = entry - TP2_R * risk
    if sl <= 0 or tp1 <= 0 or tp2 <= 0:
        return None
    notional = RISK_USD * entry / risk
    return {"sl": sl, "tp1": tp1, "tp2": tp2, "notional": notional, "atr": atr}


def already_sent(st, event_id):
    return event_id in (st.get("sent") or [])


def remember(st, event_id):
    st.setdefault("sent", []).append(event_id)


def post_webhook(ev):
    token = os.environ.get("COPYHL_WEBHOOK_TOKEN") or ""
    url = os.environ.get("COPY_HL_WEBHOOK_URL") or ""
    summary = f"evento {ev.get('type')} {ev.get('coin', '')} {ev.get('event_id', '')}"
    if not token or not url:
        print(f"webhook sin token, solo log: {summary}", flush=True)
        return "logged"
    body = json.dumps({"events": [ev]}).encode()
    req = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + token},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            print(f"webhook {resp.status} {summary}", flush=True)
            return "posted"
    except urllib.error.HTTPError as e:
        print(f"webhook HTTP {e.code} {summary}", flush=True)
        return "post_failed"
    except Exception:
        print(f"webhook error {summary}", flush=True)
        return "post_failed"


def emit(st, ev):
    ev = dict(ev)
    ev.setdefault("ts", now_ms())
    ev.setdefault("at_madrid", madrid_iso(ev["ts"]))
    ev.setdefault("source", "copy_hl")
    eid = ev.get("event_id")
    if not eid:
        eid = hashlib.sha256(json.dumps(ev, sort_keys=True, default=str).encode()).hexdigest()[:24]
        ev["event_id"] = eid
    if already_sent(st, eid):
        return False
    remember(st, eid)
    root = base_dir()
    append_jsonl(os.path.join(root, "outbox", "events.jsonl"), ev)
    append_jsonl(os.path.join(root, "events", "events.jsonl"), ev)
    append_jsonl(os.path.join(root, "paper_books.jsonl"), ev)
    post_webhook(ev)
    return True


def write_heartbeat(st):
    payload = {
        "ts": now_ms(),
        "at_madrid": madrid_iso(),
        "open_filtrado": len(st.get("filtrado") or {}),
        "open_espejo": len(st.get("espejo") or {}),
    }
    atomic_write(os.path.join(base_dir(), "heartbeat.json"), json.dumps(payload))
    return payload


def maybe_gap(st):
    path = os.path.join(base_dir(), "heartbeat.json")
    hb = load_json(path, None)
    if not isinstance(hb, dict) or not hb.get("ts"):
        return None
    age_ms = now_ms() - int(hb["ts"])
    if age_ms <= GAP_SEC * 1000:
        return None
    if st.get("gap_for") == hb["ts"]:
        return None
    gap_sec = int(age_ms / 1000)
    ev = {
        "type": "copy_hl_engine_gap",
        "event_id": f"gap|{hb['ts']}",
        "gap_sec": gap_sec,
        "gap_min": round(gap_sec / 60, 1),
        "heartbeat_ts": hb["ts"],
        "heartbeat_at": hb.get("at_madrid"),
    }
    emit(st, ev)
    st["gap_for"] = hb["ts"]
    return ev


def apply_wallet_positions(st, wallet, positions, mids, finals, fil_wallets, esp_wallets, candles):
    """Update one wallet snap and emit espejo open/close/flip for sign changes."""
    old = dict((st.get("snap") or {}).get(wallet) or {})
    positions = dict(positions)
    st.setdefault("seen_wallet", {})[wallet] = now_ms()
    if wallet in esp_wallets:
        coins = set(old) | set(positions)
        for coin in list(coins):
            if coin not in MEMESET:
                continue
            old_s = sign_of(float(old.get(coin) or 0))
            new_s = sign_of(float(positions.get(coin) or 0))
            if old_s == new_s:
                continue
            px = mid_price(mids, coin)
            key = f"{wallet}|{coin}"
            if new_s != 0 and not px:
                # Keep the previous size so the next pass still sees the transition.
                if coin in old:
                    positions[coin] = old[coin]
                else:
                    positions.pop(coin, None)
                print(f"espejo espera precio {coin}", flush=True)
                continue
            if old_s != 0 and key in (st.get("espejo") or {}):
                close_espejo(st, key, "flip" if new_s != 0 else "flat", px)
            if new_s != 0:
                open_espejo(st, wallet, coin, old_s, new_s, px, positions.get(coin))
    st.setdefault("snap", {})[wallet] = positions


def _last_close(st, key):
    return int((st.get("last_close") or {}).get(key) or 0)


def _mark_close(st, key, ts):
    st.setdefault("last_close", {})[key] = int(ts)


def open_espejo(st, wallet, coin, old_side, side, px, sz):
    if not px:
        print(f"espejo sin precio {coin}", flush=True)
        return False
    key = f"{wallet}|{coin}"
    # Id is stable across a retry (last_close is only saved with the state)
    # and changes after a real close, so the next open is a new alert.
    eid = f"espejo|{wallet}|{coin}|{old_side}->{side}|{_last_close(st, key)}"
    book = st.setdefault("espejo", {})
    if key in book and book[key].get("side") == side:
        return
    book[key] = {
        "wallet": wallet, "coin": coin, "side": side, "entry": px,
        "notional": ESPEJO_NOTIONAL, "opened_at": now_ms(),
    }
    emit(st, {
        "type": "copy_hl_espejo_open",
        "event_id": eid,
        "book": "copy_hl_espejo",
        "wallet": wallet,
        "coin": coin,
        "side": "long" if side == 1 else "short",
        "entry": px,
        "notional": ESPEJO_NOTIONAL,
        "wallet_sz": sz,
    })
    return True


def close_espejo(st, key, reason, px):
    pos = (st.get("espejo") or {}).pop(key, None)
    if not pos:
        return
    side = pos["side"]
    entry = pos["entry"]
    pnl = None
    if px and entry:
        pnl = (px / entry - 1) * (1 if side == 1 else -1) * pos.get("notional", ESPEJO_NOTIONAL)
    eid = f"espejo|{pos['wallet']}|{pos['coin']}|{side}->0|{reason}|{pos.get('opened_at')}"
    _mark_close(st, f"{pos['wallet']}|{pos['coin']}", pos.get("opened_at") or now_ms())
    emit(st, {
        "type": "copy_hl_espejo_close",
        "event_id": eid,
        "book": "copy_hl_espejo",
        "wallet": pos["wallet"],
        "coin": pos["coin"],
        "side": "long" if side == 1 else "short",
        "reason": reason,
        "entry": entry,
        "exit": px,
        "notional": pos.get("notional", ESPEJO_NOTIONAL),
        "pnl_usd": None if pnl is None else round(pnl, 4),
    })
    st.setdefault("closed", []).append({"book": "espejo", "coin": pos["coin"], "reason": reason, "ts": now_ms()})


def sync_filtrado(st, cons_new, mids, finals, candles):
    cons_old = st.get("cons") or {}
    for coin in MEME_COINS:
        for side in (1, -1):
            key = cons_key(coin, side)
            old_w = list(cons_old.get(key) or [])
            new_w = list(cons_new.get(key) or [])
            old_k, new_k = len(old_w), len(new_w)
            pos = (st.get("filtrado") or {}).get(coin)
            if pos and pos.get("side") == side and new_k < K_OPEN:
                close_filtrado(st, coin, "consensus", mid_price(mids, coin))
                pos = None
            held = ((st.get("filtrado") or {}).get(coin) or {}).get("side")
            if old_k < K_OPEN <= new_k and held != side:
                other = (st.get("filtrado") or {}).get(coin)
                if other and other.get("side") != side:
                    close_filtrado(st, coin, "flip", mid_price(mids, coin))
                opened = try_open_filtrado(st, coin, side, new_w, mids, finals, candles)
                if not opened:
                    # Keep the previous wallet list so the crossing is retried when price/ATR exists.
                    cons_new[key] = old_w
    st["cons"] = cons_new


def try_open_filtrado(st, coin, side, wallets, mids, finals, candles):
    if (st.get("filtrado") or {}).get(coin):
        return False
    rows = candle_cache_get(candles, coin, now_ms())
    if side == -1 and pumped_48h(rows):
        print(f"filtrado corto vetado +100% 48h {coin}", flush=True)
        return True
    atr = atr14(rows)
    px = mid_price(mids, coin)
    if not px or not atr:
        print(f"filtrado sin ATR o precio {coin}", flush=True)
        return False
    lv = levels(px, side, atr)
    if not lv:
        return False
    k = len(wallets)
    conf = confidence(k, wallets, finals)
    eid = f"filtrado|{coin}|{side}|open|{_last_close(st, 'filtrado|' + coin)}|{'|'.join(wallets)}"
    st.setdefault("filtrado", {})[coin] = {
        "coin": coin, "side": side, "entry": px, "sl": lv["sl"], "tp1": lv["tp1"], "tp2": lv["tp2"],
        "atr": lv["atr"], "notional": lv["notional"], "qty_left": 1.0, "be": False,
        "opened_at": now_ms(), "k": k, "confidence": conf, "wallets": wallets,
    }
    emit(st, {
        "type": "copy_hl_filtrado_open",
        "event_id": eid,
        "book": "copy_hl_filtrado",
        "coin": coin,
        "side": "long" if side == 1 else "short",
        "entry": round(px, 8),
        "sl": round(lv["sl"], 8),
        "tp1": round(lv["tp1"], 8),
        "tp2": round(lv["tp2"], 8),
        "rr": TP1_R,
        "rr_tp2": TP2_R,
        "atr": lv["atr"],
        "notional": round(lv["notional"], 4),
        "risk_usd": RISK_USD,
        "k": k,
        "confidence": conf,
        "wallets": wallets,
    })
    return True


def close_filtrado(st, coin, reason, px, qty_frac=1.0):
    pos = (st.get("filtrado") or {}).get(coin)
    if not pos:
        return
    frac = min(1.0, max(0.0, qty_frac)) * pos.get("qty_left", 1.0)
    if frac <= 0:
        return
    side = pos["side"]
    entry = pos["entry"]
    notional = pos.get("notional", 0) * frac
    pnl = None
    if px and entry:
        pnl = (px / entry - 1) * (1 if side == 1 else -1) * notional
    kind = reason
    eid = f"filtrado|{coin}|{side}|{kind}|{pos.get('opened_at')}|{round(frac, 2)}"
    emit(st, {
        "type": "copy_hl_filtrado_close" if reason != "tp1" else "copy_hl_filtrado_tp1",
        "event_id": eid,
        "book": "copy_hl_filtrado",
        "coin": coin,
        "side": "long" if side == 1 else "short",
        "reason": reason,
        "entry": entry,
        "exit": px,
        "frac": round(frac, 4),
        "notional": round(notional, 4),
        "pnl_usd": None if pnl is None else round(pnl, 4),
        "k": pos.get("k"),
        "confidence": pos.get("confidence"),
    })
    pos["qty_left"] = pos.get("qty_left", 1.0) - frac
    if reason == "tp1":
        pos["be"] = True
        pos["sl"] = pos["entry"]
        pos["qty_left"] = max(0.0, pos["qty_left"])
        return
    st.get("filtrado", {}).pop(coin, None)
    _mark_close(st, "filtrado|" + coin, pos.get("opened_at") or now_ms())
    st.setdefault("closed", []).append({"book": "filtrado", "coin": coin, "reason": reason, "ts": now_ms()})


def mark_hits(st, mids):
    for coin, pos in list((st.get("filtrado") or {}).items()):
        px = mid_price(mids, coin)
        if not px:
            continue
        side = pos["side"]
        sl, tp1, tp2 = pos["sl"], pos["tp1"], pos["tp2"]
        if side == 1:
            hit_sl, hit_tp1, hit_tp2 = px <= sl, px >= tp1, px >= tp2
        else:
            hit_sl, hit_tp1, hit_tp2 = px >= sl, px <= tp1, px <= tp2
        if hit_sl:
            close_filtrado(st, coin, "sl", px)
            continue
        if hit_tp2:
            close_filtrado(st, coin, "tp2", px)
            continue
        if hit_tp1 and not pos.get("be"):
            close_filtrado(st, coin, "tp1", px, qty_frac=0.5)
        if now_ms() - int(pos.get("opened_at") or now_ms()) >= MAX_HOLD_MS:
            close_filtrado(st, coin, "time", px)


def note_fills(st, wallet, fills):
    seen = set(st.get("fill_hashes") or [])
    newest = st.get("fills_cursor", {}).get(wallet)
    for f in fills or []:
        hid = f"{f.get('hash')}:{f.get('tid')}"
        if hid in seen or not f.get("hash"):
            continue
        seen.add(hid)
        st.setdefault("fill_hashes", []).append(hid)
        try:
            ts = int(f.get("time") or 0)
        except (TypeError, ValueError):
            ts = 0
        if ts and (newest is None or ts > newest):
            newest = ts
        st.setdefault("seen_wallet", {})[wallet] = max(st["seen_wallet"].get(wallet, 0), ts or now_ms())
    if newest:
        st.setdefault("fills_cursor", {})[wallet] = newest


def fetch_fills(wallet, since):
    return hl({
        "type": "userFillsByTime", "user": wallet, "startTime": int(since), "aggregateByTime": False,
    }, 120)


class Engine:
    def __init__(self):
        os.makedirs(base_dir(), exist_ok=True)
        self.cfg = load_config()
        self.st = load_state()
        self.mids = {}
        self.candles = {}
        self.dirty = set()
        self.tradable = []
        self.lock = asyncio.Lock()
        self.stop = asyncio.Event()
        started = time.time()
        raw_max = os.environ.get("COPY_HL_MAX_SECONDS") or ""
        try:
            max_sec = int(raw_max) if str(raw_max).strip() else DEFAULT_MAX_SEC
        except ValueError:
            max_sec = DEFAULT_MAX_SEC
        if max_sec <= 0:
            max_sec = DEFAULT_MAX_SEC
        self.deadline = started + max_sec

    def wallets(self):
        return pool_wallets(self.cfg, self.st)

    def timed_out(self):
        return time.time() >= self.deadline

    async def refresh_wallet(self, wallet):
        positions = await asyncio.to_thread(fetch_positions, wallet)
        if positions is None:
            return
        async with self.lock:
            fil, esp, fins = self.wallets()
            apply_wallet_positions(self.st, wallet, positions, self.mids, fins, fil, esp, self.candles)
            cons = recompute_cons(self.st, fil)
            sync_filtrado(self.st, cons, self.mids, fins, self.candles)
            mark_hits(self.st, self.mids)

    async def reconcile(self):
        fil, esp, _fins = self.wallets()
        targets = list(dict.fromkeys(self.dirty or fil))
        self.dirty.clear()
        if not targets:
            targets = fil
        for w in targets:
            if self.stop.is_set() or self.timed_out():
                return
            await self.refresh_wallet(w)

    async def fills_pass(self):
        fil, esp, _fins = self.wallets()
        for w in dict.fromkeys(list(fil) + list(esp)):
            if self.stop.is_set() or self.timed_out():
                return
            cursor = int((self.st.get("fills_cursor") or {}).get(w) or (now_ms() - 6 * 3600 * 1000))
            since = max(0, cursor - 10 * 60 * 1000)
            fills = await asyncio.to_thread(fetch_fills, w, since)
            if not isinstance(fills, list):
                continue
            async with self.lock:
                before = len(self.st.get("fill_hashes") or [])
                note_fills(self.st, w, fills)
                if len(self.st.get("fill_hashes") or []) != before:
                    self.dirty.add(w)

    async def on_trades(self, data):
        fil, esp, _fins = self.wallets()
        watch = set(fil) | set(esp)
        dirty = set()
        for t in data or []:
            if (t.get("coin") not in MEMESET):
                continue
            for u in t.get("users") or []:
                ul = str(u).lower()
                if ul in watch:
                    dirty.add(ul)
                    async with self.lock:
                        self.st.setdefault("seen_wallet", {})[ul] = int(t.get("time") or now_ms())
        for w in dirty:
            self.dirty.add(w)
            await self.refresh_wallet(w)

    async def on_mids(self, data):
        raw = {}
        if isinstance(data, dict):
            raw = data.get("mids") if isinstance(data.get("mids"), dict) else data
        async with self.lock:
            for coin, px in (raw or {}).items():
                if coin in MEMESET:
                    self.mids[coin] = px
            mark_hits(self.st, self.mids)

    async def tradable_coins(self):
        if self.tradable:
            return self.tradable
        meta = await asyncio.to_thread(hl, {"type": "meta"}, 30)
        names = set()
        if isinstance(meta, dict):
            names = {a.get("name") for a in meta.get("universe") or [] if a.get("name")}
        if not names:
            print("meta no disponible; no se suscribe todavía", flush=True)
            return []
        # A name that is not listed closes the whole socket (1006). GRIFAAIN/SLERF are examples.
        self.tradable = [c for c in MEME_COINS if c in names]
        skipped = [c for c in MEME_COINS if c not in names]
        if skipped:
            print("memes no listadas, sin suscripción: " + ",".join(skipped), flush=True)
        return self.tradable

    async def ws_loop(self):
        while not self.stop.is_set() and not self.timed_out():
            coins = await self.tradable_coins()
            if not coins:
                await asyncio.sleep(5)
                continue
            try:
                async with websockets.connect(WS, ping_interval=20, max_size=8_000_000) as ws:
                    for coin in coins:
                        await ws.send(json.dumps({"method": "subscribe", "subscription": {"type": "trades", "coin": coin}}))
                    await ws.send(json.dumps({"method": "subscribe", "subscription": {"type": "allMids"}}))
                    print(f"WS suscrito {len(coins)} memes + allMids", flush=True)
                    while not self.stop.is_set() and not self.timed_out():
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=25)
                        except asyncio.TimeoutError:
                            continue
                        try:
                            msg = json.loads(raw)
                        except json.JSONDecodeError:
                            continue
                        ch = msg.get("channel")
                        if ch == "trades":
                            await self.on_trades(msg.get("data") or [])
                        elif ch == "allMids":
                            await self.on_mids(msg.get("data") or {})
            except Exception as e:
                print(f"WS reconexión ({type(e).__name__})", flush=True)
                await asyncio.sleep(3)

    async def reconcile_loop(self):
        while not self.stop.is_set() and not self.timed_out():
            try:
                await self.reconcile()
                async with self.lock:
                    save_state(self.st)
            except Exception:
                traceback.print_exc()
            await asyncio.sleep(60)

    async def fills_loop(self):
        await asyncio.sleep(15)
        while not self.stop.is_set() and not self.timed_out():
            try:
                await self.fills_pass()
                if self.dirty:
                    await self.reconcile()
                async with self.lock:
                    save_state(self.st)
            except Exception:
                traceback.print_exc()
            await asyncio.sleep(300)

    async def heartbeat_loop(self):
        while not self.stop.is_set() and not self.timed_out():
            async with self.lock:
                write_heartbeat(self.st)
                save_state(self.st)
            await asyncio.sleep(60)

    async def weekly_loop(self):
        while not self.stop.is_set() and not self.timed_out():
            now = datetime.now(MAD)
            week = now.strftime("%G-W%V")
            if now.weekday() == 0 and now.hour == 6 and self.st.get("week_refresh") != week:
                print("refresco semanal del pool", flush=True)
                import subprocess

                def _run_refresh():
                    return subprocess.run(
                        [sys.executable, os.path.join(SRC, "refresh_pool.py")],
                        cwd=SRC, text=True, timeout=3600, capture_output=True,
                        env={**os.environ, "COPY_HL_BASE": base_dir()},
                    )

                proc = await asyncio.to_thread(_run_refresh)
                tail = (proc.stdout or "")[-400:]
                print(f"refresh rc={proc.returncode} {tail}", flush=True)
                async with self.lock:
                    self.cfg = load_config()
                    path = os.path.join(base_dir(), "dropped.json")
                    if os.path.exists(path):
                        self.st["dropped"] = load_json(path, [])
                    self.st["week_refresh"] = week
                    save_state(self.st)
            await asyncio.sleep(30)

    async def run(self):
        async with self.lock:
            gap = maybe_gap(self.st)
            if gap:
                print(f"hueco del motor {gap['gap_min']} min", flush=True)
            write_heartbeat(self.st)
            save_state(self.st)
        tasks = [
            asyncio.create_task(self.ws_loop()),
            asyncio.create_task(self.reconcile_loop()),
            asyncio.create_task(self.fills_loop()),
            asyncio.create_task(self.heartbeat_loop()),
            asyncio.create_task(self.weekly_loop()),
        ]
        try:
            while not self.timed_out():
                await asyncio.sleep(1)
        finally:
            self.stop.set()
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            async with self.lock:
                write_heartbeat(self.st)
                save_state(self.st)
            print("motor parado, estado guardado", flush=True)


def main():
    try:
        asyncio.run(Engine().run())
    except KeyboardInterrupt:
        print("interrupción, saliendo", flush=True)


if __name__ == "__main__":
    main()
