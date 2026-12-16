"""Una pasada del piloto: mismas señales que el paper, topes de cartera y webhook.

El estado de la cuenta no filtra señales, salvo el tope de 6 posiciones, una posición
por moneda y el kill switch. Una repetición con el mismo estado no vuelve a enviar.
"""
import json
import math
import os
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from seg_live.book import BAR_HOURS, frame, levels_from_entry, manage_open, pending_signal
from seg_live.maker import chase_fill
from seg_live.payloads import apply_pair, dumps, entry_payload, exit_payload
from seg_live.schedule import bar_key
from seg_live.sizing import size_position
from seg_live.spec import (
    CAPITAL_USD,
    KILL_R,
    MAX_LEVERAGE,
    MAX_POSITIONS,
    MIN_NOTIONAL_USD,
    PILOT,
    RISK_PCT,
    SEGMENTS,
)

FRESH = pd.Timedelta(minutes=55)
# Tres intentos de 40 s: las dos primeras velas de 1 minuto cubren la ventana.
FILL_BARS = 2


def empty_state():
    return {
        "version": 1,
        "positions": [],
        "sent": {},
        "closed": [],
        "realized_r": 0.0,
        "baseline_r": 0.0,
        "dry_realized_r": 0.0,
        "kill_latched": False,
        "kill_reset_token": "",
        "dry_archived": [],
    }


def _iso(ts):
    t = pd.Timestamp(ts)
    if t.tzinfo is None:
        t = t.tz_localize("UTC")
    else:
        t = t.tz_convert("UTC")
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def _stamp(ts):
    t = pd.Timestamp(ts)
    if t.tzinfo is None:
        t = t.tz_localize("UTC")
    return t.tz_convert("UTC")


def _cfg(cfg):
    cfg = cfg or {}
    capital = float(cfg.get("capital_usd", CAPITAL_USD))
    risk_pct = float(cfg.get("risk_pct", RISK_PCT))
    return {
        "capital_usd": capital,
        "risk_usd": float(cfg["risk_usd"]) if "risk_usd" in cfg else capital * risk_pct,
        "max_positions": int(cfg.get("max_positions", MAX_POSITIONS)),
        "max_leverage": float(cfg.get("max_leverage", MAX_LEVERAGE)),
        "kill_r": float(cfg.get("kill_r", KILL_R)),
        "min_notional_usd": float(cfg.get("min_notional_usd", MIN_NOTIONAL_USD)),
        "amount_type": cfg.get("amount_type", "base"),
        "include_pair": bool(cfg.get("include_pair", False)),
        "pair_field": cfg.get("pair_field") or "pair",
        "pair_codes": cfg.get("pair_codes") or {},
        "execution": cfg.get("execution") or {},
    }


def _execution(cfg, sid):
    base = {
        "order_type": "market",
        "post_only": True,
        "max_attempts": 3,
        "max_chase_distance": 0.0025,
        "after_max_attempts": "cancel",
    }
    raw = dict((cfg["execution"].get(sid) or {}))
    base.update({k: raw[k] for k in base if k in raw})
    if base["order_type"] not in ("market", "best_bid_ask_limit"):
        base["order_type"] = "market"
    if base["after_max_attempts"] not in ("market", "cancel"):
        base["after_max_attempts"] = "cancel"
    chase = float(base["max_chase_distance"])
    base["max_chase_distance"] = min(0.05, max(0.0001, chase))
    base["max_attempts"] = min(5, max(1, int(base["max_attempts"])))
    return base


def _kind(side, what):
    return f"{what}_{'long' if side == 1 else 'short'}"


def _code(codes, coin, kind):
    if not codes:
        return None
    block = codes.get(coin) or codes.get("*") or {}
    value = block.get(kind)
    return value or None


def _fresh(signal_time, tf, now):
    close = _stamp(signal_time) + pd.Timedelta(hours=BAR_HOURS[tf])
    age = _stamp(now) - close
    return pd.Timedelta(minutes=-2) <= age <= FRESH


def _prune(state):
    sent = state["sent"]
    if len(sent) > 4000:
        items = sorted(sent.items(), key=lambda kv: kv[1].get("at", ""))
        state["sent"] = dict(items[-3000:])
    state["closed"] = state.get("closed", [])[-500:]
    state["dry_archived"] = state.get("dry_archived", [])[-200:]


def _book(state, position, result, cfg, logs):
    r = float(result["r"])
    row = {
        "event_id": position["event_id"],
        "strategy": position["strategy"],
        "coin": position["coin"],
        "side": position["side_name"],
        "exit_reason": result["exit_reason"],
        "r": round(r, 4),
        "pnl_usd": round(r * float(position.get("risk_usd") or cfg["risk_usd"]), 4),
        "dry_run": bool(position.get("dry_run")),
        "exit_time": _iso(result["exit_time"]),
    }
    state.setdefault("closed", []).append(row)
    if position.get("dry_run"):
        state["dry_realized_r"] = float(state.get("dry_realized_r") or 0) + r
        logs.append(
            f"salida ensayo {position['strategy']} {position['coin']} {result['exit_reason']} R={r:.3f}"
        )
        return
    state["realized_r"] = float(state.get("realized_r") or 0) + r
    logs.append(
        f"salida {position['strategy']} {position['coin']} {result['exit_reason']} "
        f"R={r:.3f} acumulado={state['realized_r']:.3f}"
    )
    ensure_kill(state, cfg, logs)


def _mark(state, key, kind, dry, now):
    state["sent"][key] = {"at": _iso(now), "kind": kind, "dry_run": bool(dry)}


def ensure_kill(state, cfg, logs):
    """Si el R realizado ya está en el tope, el pestillo queda echado aunque esta pasada no cierre nada."""
    draw = float(state.get("realized_r") or 0) - float(state.get("baseline_r") or 0)
    if draw <= cfg["kill_r"] and not state.get("kill_latched"):
        state["kill_latched"] = True
        logs.append(
            f"KILL SWITCH: R realizado {draw:.2f} llegó a {cfg['kill_r']:.0f}R "
            f"({draw * cfg['risk_usd']:.2f} USDC desde el último rearme). "
            "No se abren operaciones nuevas. Las abiertas siguen gestionándose. "
            "Para reanudar hay que cambiar la variable SEG_KILL_RESET."
        )


def apply_kill_reset(state, token, logs):
    token = (token or "").strip()
    if not token or token == (state.get("kill_reset_token") or ""):
        return
    state["kill_reset_token"] = token
    state["baseline_r"] = float(state.get("realized_r") or 0)
    was = bool(state.get("kill_latched"))
    state["kill_latched"] = False
    if was:
        logs.append(
            "Kill switch rearmado a mano. El contador de -10R vuelve a empezar desde el R ya realizado."
        )
    else:
        logs.append("Token de rearme guardado. El kill switch no estaba activo.")


def archive_dry_positions(state, dry_run, logs):
    """Al pasar a vivo no se cierran en el exchange las posiciones que solo existieron en ensayo."""
    if dry_run:
        return
    kept = []
    for pos in state.get("positions") or []:
        if pos.get("dry_run"):
            state.setdefault("dry_archived", []).append(pos)
            logs.append(
                f"ensayo archivado {pos['strategy']} {pos['coin']}: no se manda cierre al pasar a vivo"
            )
        else:
            kept.append(pos)
    state["positions"] = kept


def classify_fills(state, windows, logs, now):
    """Estima fill o miss con velas de 1 minuto. Un miss con cancel libera el hueco."""
    if not windows:
        return []
    kept = []
    notes = []
    for pos in state.get("positions") or []:
        if pos.get("fill_status") != "pendiente":
            kept.append(pos)
            continue
        bars = windows.get(pos["event_id"])
        if not bars:
            kept.append(pos)
            logs.append(f"fill pendiente sin velas de 1m {pos['strategy']} {pos['coin']}")
            continue
        filled, price = chase_fill(int(pos["side"]), float(pos["signal_close"]), list(bars)[:FILL_BARS], float(pos["chase"]))
        note = {
            "event_id": pos["event_id"],
            "strategy": pos["strategy"],
            "coin": pos["coin"],
            "side": pos["side_name"],
            "order_type": pos["order_type"],
            "signal_close": pos["signal_close"],
            "planned_entry": pos["entry"],
            "estimado": True,
            "at": _iso(now),
        }
        if filled:
            pos["fill_status"] = "fill"
            pos["fill_price"] = price
            note.update(resultado="fill", fill_price=price, filled=True)
            logs.append(
                f"fill estimado {pos['strategy']} {pos['coin']} límite={price:.8g} (post-only)"
            )
            kept.append(pos)
        elif pos.get("after_max_attempts") == "market":
            pos["fill_status"] = "fallback"
            note.update(resultado="fallback", fill_price=None, filled=False)
            logs.append(
                f"sin fill de maker {pos['strategy']} {pos['coin']}: el fallback es mercado, la posición sigue"
            )
            kept.append(pos)
        else:
            pos["fill_status"] = "miss"
            note.update(resultado="miss", fill_price=None, filled=False)
            logs.append(
                f"miss {pos['strategy']} {pos['coin']}: el límite no se llenó y la orden se cancela. "
                "No cuenta R y libera el hueco."
            )
        notes.append(note)
    state["positions"] = kept
    return notes


def _reference_entry(sig, frame_df, forming):
    close_t = _stamp(sig["signal_time"]) + pd.Timedelta(hours=BAR_HOURS[sig["tf"]])
    last_close = float(frame_df.c.iloc[-1])
    if forming is not None:
        ts, px = forming
        if _stamp(ts) == close_t and px > 0:
            return float(px), False
    return last_close, True


def collect_signals(frames, now, start=None):
    found = []
    for sid, seg, tf, regla, side, filt, ex in PILOT:
        for coin in SEGMENTS[seg]:
            d = (frames.get(coin) or {}).get(tf)
            if d is None or not len(d):
                continue
            sig = pending_signal(sid, seg, tf, regla, side, filt, ex, coin, d, start=start)
            if sig is None:
                continue
            if not _fresh(sig["signal_time"], tf, now):
                continue
            found.append(sig)
    return found


def _merge_saved_claims(state):
    """Si otro proceso ya guardó esta vela, no se reenvía la entrada."""
    base = (os.environ.get("SEG_LIVE_BASE") or "").strip()
    if not base:
        return
    path = Path(base) / "state.json"
    if not path.exists():
        return
    try:
        disk = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    if not isinstance(disk, dict):
        return
    sent = list(state.get("sent") or [])
    for item in disk.get("sent") or []:
        if item not in sent:
            sent.append(item)
    state["sent"] = sent[-4000:]
    done = list(state.get("bars_done") or [])
    for item in disk.get("bars_done") or []:
        if item not in done:
            done.append(item)
    state["bars_done"] = done[-240:]


def run_once(
    *,
    frames,
    forming,
    now,
    state,
    config=None,
    codes=None,
    sz=None,
    dry_run=True,
    paused=False,
    kill_reset="",
    minute_windows=None,
    sender=None,
    start=None,
    guard_closes=None,
    open_coins=None,
):
    """Procesa salidas y, si caben, entradas. `sender` hace el POST; en ensayo no se llama.

    `frames[coin][tf]` son velas cerradas. `forming[coin]` es (apertura_ts, open) de la vela en curso.
    """
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    cfg = _cfg(config)
    state = state or empty_state()
    state.setdefault("positions", [])
    state.setdefault("sent", {})
    state.setdefault("closed", [])
    logs = []
    payloads = []
    fill_notes = []
    sz = sz or {}

    apply_kill_reset(state, kill_reset, logs)
    ensure_kill(state, cfg, logs)
    archive_dry_positions(state, dry_run, logs)
    fill_notes.extend(classify_fills(state, minute_windows, logs, now))

    def deliver(kind, event_key, body, coin):
        redacted = dumps(body)
        if dry_run:
            logs.append(f"DRY_RUN {kind} {redacted}")
            _mark(state, event_key, kind, True, now)
            payloads.append({"dry_run": True, "kind": kind, "event_id": event_key, "body": body})
            return True
        if sender is None:
            logs.append(f"sin webhook, no se envía {kind} {event_key.split(':')[1] if ':' in event_key else ''}")
            return False
        try:
            sender(body, coin)
        except Exception as exc:
            msg = str(exc)
            safe = msg if msg.startswith("HTTP ") and len(msg) <= 12 else exc.__class__.__name__
            logs.append(f"fallo al enviar {kind}: {safe}")
            return False
        logs.append(f"enviado {kind} {redacted}")
        _mark(state, event_key, kind, False, now)
        payloads.append({"dry_run": False, "kind": kind, "event_id": event_key, "body": body})
        return True

    still_open = []
    for pos in list(state["positions"]):
        d = (frames.get(pos["coin"]) or {}).get(pos["tf"])
        if d is None:
            logs.append(f"sin velas para gestionar {pos['strategy']} {pos['coin']}")
            still_open.append(pos)
            continue
        result = manage_open(pos, d)
        if result is None or result.get("open"):
            if result and result.get("stop_actual") is not None:
                pos["stop_actual"] = result["stop_actual"]
            still_open.append(pos)
            continue
        exit_key = pos["event_id"] + ":exit"
        reason = result["exit_reason"]
        if exit_key in state["sent"]:
            _book(state, pos, result, cfg, logs)
            continue
        from seg_guard.decide import guard_already_closed
        already = guard_already_closed(guard_closes, pos)
        flat = (
            not pos.get("dry_run")
            and open_coins is not None
            and pos["coin"] not in open_coins
        )
        if already or flat:
            why = "el vigilante ya pidió el cierre" if already else "la wallet ya no tiene la posición"
            logs.append(f"{why} {pos['strategy']} {pos['coin']}; no se reenvía")
            _mark(state, exit_key, "exit_vigilante", pos.get("dry_run"), now)
            _book(state, pos, result, cfg, logs)
            continue
        if reason == "tiempo":
            code = _code(codes, pos["coin"], _kind(pos["side"], "exit"))
            if not dry_run and not code:
                logs.append(
                    f"salida por tiempo {pos['strategy']} {pos['coin']} sin código de acción; se reintenta"
                )
                still_open.append(pos)
                continue
            body = exit_payload(
                code or "DRY",
                size=pos["size"],
                amount_type=cfg["amount_type"],
            )
            apply_pair(body, pos["coin"], cfg)
            if not deliver("exit", exit_key, body, pos["coin"]):
                still_open.append(pos)
                continue
        else:
            logs.append(
                f"cierre inferido {pos['strategy']} {pos['coin']} por {reason} "
                "en la vela; el stop o el TP lo ejecuta el bot, no se manda otro cierre"
            )
            _mark(state, exit_key, "exit_inferido", pos.get("dry_run"), now)
        fill_notes.append({
            "event_id": pos["event_id"],
            "strategy": pos["strategy"],
            "coin": pos["coin"],
            "resultado": "cierre",
            "exit_reason": reason,
            "r": round(float(result["r"]), 4),
            "fill_status": pos.get("fill_status"),
            "estimado": True,
            "at": _iso(now),
            "dry_run": bool(pos.get("dry_run")),
        })
        _book(state, pos, result, cfg, logs)
    state["positions"] = still_open

    if paused:
        logs.append("pausa manual: no se abren entradas; las salidas sí se gestionan")
    killed = bool(state.get("kill_latched"))
    if killed:
        logs.append("kill switch activo: no se abren entradas")

    occupied = {p["coin"] for p in state["positions"]}
    _merge_saved_claims(state)
    vela = bar_key(now)
    ya = vela in (state.get("bars_done") or [])
    if ya:
        logs.append(f"vela {vela} ya procesada; no se reenvían entradas")
    signals = [] if (paused or killed or ya) else collect_signals(frames, now, start=start)
    for sig in signals:
        eid = sig["event_id"]
        label = f"{sig['strategy']} {sig['coin']}"
        if eid in state["sent"] or any(p["event_id"] == eid for p in state["positions"]):
            logs.append(f"salto {label}: señal ya registrada")
            continue
        if sig["coin"] in occupied:
            logs.append(f"salto {label}: ya hay una posición en la moneda")
            continue
        if len(state["positions"]) >= cfg["max_positions"]:
            logs.append(f"salto {label}: tope de {cfg['max_positions']} posiciones")
            continue
        d = frames[sig["coin"]][sig["tf"]]
        entry, used_close = _reference_entry(sig, d, (forming or {}).get(sig["coin"]))
        if entry <= 0:
            logs.append(f"salto {label}: entrada no válida")
            continue
        lv = levels_from_entry(sig["side"], entry, sig["atr"], sig["exit_rule"])
        meta = sz.get(sig["coin"]) or {}
        sized, why = size_position(
            lv["entry"],
            lv["stop"],
            risk_usd=cfg["risk_usd"],
            capital_usd=cfg["capital_usd"],
            max_leverage=cfg["max_leverage"],
            sz_decimals=meta.get("szDecimals", 0),
            min_notional=cfg["min_notional_usd"],
            coin_max_leverage=meta.get("maxLeverage"),
        )
        if sized is None:
            logs.append(f"salto {label}: no se puede dimensionar ({why})")
            continue
        if sized["capped"]:
            logs.append(
                f"tamaño recortado {label}: apalancamiento tope {sized['leverage_cap']:.0f}x, "
                f"riesgo {sized['risk_usd']:.2f} USDC"
            )
        if used_close:
            logs.append(f"entrada por cierre de señal {label}: la API aún no traía la apertura")
        execution = _execution(cfg, sig["strategy"])
        code = _code(codes, sig["coin"], _kind(sig["side"], "enter"))
        if not dry_run and not code:
            logs.append(f"salto {label}: falta el código de acción en WT_ACTION_CODES")
            continue
        lev = int(math.floor(sized["leverage_cap"]))
        lev = min(125, max(1, lev))
        body, notes = entry_payload(
            code or "DRY",
            side=sig["side"],
            size=sized["size"],
            entry=lv["entry"],
            stop=lv["stop"],
            tp=lv["tp"],
            atr=sig["atr"],
            exit_rule=sig["exit_rule"],
            execution=execution,
            amount_type=cfg["amount_type"],
            leverage=lev,
        )
        apply_pair(body, sig["coin"], cfg)
        for note in notes:
            logs.append(f"aviso webhook {label}: {note}")
        if not deliver("entry", eid, body, sig["coin"]):
            continue
        close_t = _stamp(sig["signal_time"]) + pd.Timedelta(hours=BAR_HOURS[sig["tf"]])
        pos = {
            "event_id": eid,
            "strategy": sig["strategy"],
            "segment": sig["segment"],
            "tf": sig["tf"],
            "exit_rule": sig["exit_rule"],
            "coin": sig["coin"],
            "side": sig["side"],
            "side_name": sig["side_name"],
            "signal_time": _iso(sig["signal_time"]),
            "entry_time": _iso(close_t),
            "entry": lv["entry"],
            "stop": lv["stop"],
            "tp": lv["tp"],
            "atr": sig["atr"],
            "size": sized["size"],
            "risk_usd": sized["risk_usd"],
            "notional": sized["notional"],
            "leverage": sized["leverage"],
            "order_type": execution["order_type"],
            "after_max_attempts": execution["after_max_attempts"],
            "chase": execution["max_chase_distance"],
            "signal_close": float(d.c.iloc[-1]),
            "dry_run": bool(dry_run),
            "fill_status": "mercado" if execution["order_type"] == "market" else "pendiente",
        }
        state["positions"].append(pos)
        occupied.add(sig["coin"])
        modo = "mercado" if execution["order_type"] == "market" else "post-only"
        tp_txt = "—" if lv["tp"] is None else f"{lv['tp']:.8g}"
        logs.append(
            f"entrada {label} {sig['side_name']} {modo} tamaño={sized['size']} "
            f"entrada={lv['entry']:.8g} stop={lv['stop']:.8g} tp={tp_txt} "
            f"riesgo={sized['risk_usd']:.2f}"
        )

    if not ya:
        hechos = list(state.get("bars_done") or [])
        if vela not in hechos:
            hechos.append(vela)
        state["bars_done"] = hechos[-240:]
    if state.get("kill_latched"):
        logs.append("estado: KILL SWITCH ACTIVO")
    draw = float(state.get("realized_r") or 0) - float(state.get("baseline_r") or 0)
    logs.append(
        f"resumen abiertas={len(state['positions'])} R_vivo={float(state.get('realized_r') or 0):.3f} "
        f"R_desde_rearme={draw:.3f} R_ensayo={float(state.get('dry_realized_r') or 0):.3f} "
        f"dry_run={'sí' if dry_run else 'no'} pausa={'sí' if paused else 'no'}"
    )
    _prune(state)
    return {"logs": logs, "payloads": payloads, "fills": fill_notes, "state": state}


def parse_now(value=None):
    if value is None:
        return datetime.now(timezone.utc)
    t = pd.Timestamp(value)
    if t.tzinfo is None:
        t = t.tz_localize("UTC")
    return t.to_pydatetime()
