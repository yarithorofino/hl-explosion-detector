"""Una pasada del vigilante, sin red. El reloj entra como segundos (epoch)."""
from seg_guard.levels import (
    API_DOWN_SECONDS,
    BREACH_SECONDS,
    ORPHAN_GRACE_SECONDS,
    STILL_OPEN_SECONDS,
    breached,
    effective_stop,
    initial_stop,
    near_liquidation,
    trail_fractions,
    update_extreme,
)


def empty_memory():
    return {
        "extremes": {},
        "breach_since": {},
        "incidents": {},
        "orphan_since": {},
        "api_down_since": None,
        "api_down_alerted": False,
        "closes": [],
    }


def incident_key(coin, side_name, entry_px):
    return f"{coin}:{side_name}:{float(entry_px):.8g}"


def _match(pilot, coin, side_name):
    """Prefiere la posición viva. Una de ensayo sirve si no hay otra."""
    same = [p for p in pilot or [] if p.get("coin") == coin and p.get("side_name") == side_name]
    live = [p for p in same if not p.get("dry_run")]
    return (live or same or [None])[0]


def _incident(memory, key):
    inc = memory["incidents"].get(key)
    if inc is None:
        inc = {"alerts": [], "close_sent": False}
        memory["incidents"][key] = inc
    inc.setdefault("alerts", [])
    return inc


def close_backoff(fails):
    """30 s, 60 s, 120 s… y se queda en 5 minutos."""
    step = 30 * (2 ** max(0, int(fails) - 1))
    return min(300, step)


def _alert(actions, inc, kind, **fields):
    if kind in inc["alerts"]:
        return
    inc["alerts"].append(kind)
    actions.append({"kind": "alert", "type": kind, **fields})


def step(now, wallet, pilot, memory, marks, *, api_ok=True):
    """Devuelve acciones `close` o `alert`. Actualiza `memory`.

    `wallet` es una lista de dicts coin, side (1/-1), side_name, size, entry_px, liquidation_px.
    `pilot` es la lista `positions` de seg_live.
    """
    memory = memory or empty_memory()
    for key in ("extremes", "breach_since", "incidents", "orphan_since", "closes"):
        memory.setdefault(key, {} if key != "closes" else [])
    actions = []
    if not api_ok:
        if memory.get("api_down_since") is None:
            memory["api_down_since"] = now
        elif now - memory["api_down_since"] >= API_DOWN_SECONDS and not memory.get("api_down_alerted"):
            memory["api_down_alerted"] = True
            actions.append({
                "kind": "alert",
                "type": "guard_down",
                "coin": None,
                "side": None,
                "size": None,
                "entryPx": None,
                "sl": None,
                "mark": None,
                "liquidationPx": None,
            })
        return actions
    memory["api_down_since"] = None
    memory["api_down_alerted"] = False

    seen = set()
    for pos in wallet or []:
        coin = pos["coin"]
        side = int(pos["side"])
        side_name = pos.get("side_name") or ("long" if side == 1 else "short")
        entry_px = float(pos["entry_px"])
        size = float(pos["size"])
        liq = pos.get("liquidation_px")
        mark = (marks or {}).get(coin)
        key = incident_key(coin, side_name, entry_px)
        seen.add(key)
        book = _match(pilot, coin, side_name)
        if book is None:
            since = memory["orphan_since"].get(key)
            if since is None:
                memory["orphan_since"][key] = now
            elif now - since >= ORPHAN_GRACE_SECONDS:
                _alert(
                    actions, _incident(memory, key), "orphan_position",
                    coin=coin, side=side_name, size=size, entryPx=entry_px,
                    sl=None, mark=mark, liquidationPx=liq,
                )
            continue
        memory["orphan_since"].pop(key, None)
        if mark is None:
            continue
        memory["extremes"][key] = update_extreme(side, entry_px, memory["extremes"].get(key, entry_px), mark)
        initial, _frac = initial_stop(side, book["entry"], book["stop"], entry_px)
        fractions = None
        if book.get("exit_rule") and book.get("atr"):
            fractions = trail_fractions(side, book["entry"], book["atr"], book["exit_rule"])
        stop, _origin = effective_stop(side, entry_px, initial, fractions, memory["extremes"][key])
        inc = _incident(memory, key)
        inc["event_id"] = book.get("event_id")
        inc["coin"] = coin
        inc["side"] = side_name
        if near_liquidation(mark, liq):
            _alert(
                actions, inc, "near_liquidation",
                coin=coin, side=side_name, size=size, entryPx=entry_px,
                sl=stop, mark=mark, liquidationPx=liq, event_id=book.get("event_id"),
            )
        if not breached(side, mark, stop):
            memory["breach_since"].pop(key, None)
            continue
        started = memory["breach_since"].get(key)
        if started is None:
            memory["breach_since"][key] = now
            continue
        if not inc.get("close_sent") and now - started >= BREACH_SECONDS:
            nxt = inc.get("next_close_at")
            if nxt is not None and now < float(nxt):
                continue
            inc["close_sent"] = True
            inc["close_at"] = now
            memory["closes"].append({
                "event_id": book.get("event_id"),
                "coin": coin,
                "side": side_name,
                "at": now,
            })
            memory["closes"] = memory["closes"][-500:]
            actions.append({
                "kind": "close",
                "coin": coin,
                "side": side_name,
                "side_sign": side,
                "size": size,
                "entryPx": entry_px,
                "sl": stop,
                "mark": mark,
                "liquidationPx": liq,
                "event_id": book.get("event_id"),
            })
        elif inc.get("close_sent") and now - inc.get("close_at", now) >= STILL_OPEN_SECONDS:
            _alert(
                actions, inc, "sl_close_failed",
                coin=coin, side=side_name, size=size, entryPx=entry_px,
                sl=stop, mark=mark, liquidationPx=liq, event_id=book.get("event_id"),
            )
    # Huérfanas que ya no están: se olvida el reloj, no el aviso ya dado.
    for key in list(memory["orphan_since"]):
        if key not in seen:
            memory["orphan_since"].pop(key, None)
    for key in list(memory["breach_since"]):
        if key not in seen:
            memory["breach_since"].pop(key, None)
    return actions


def guard_already_closed(closes, position):
    """True si el vigilante ya pidió el cierre de esta operación del piloto."""
    eid = position.get("event_id")
    if not eid:
        return False
    return any(row.get("event_id") == eid for row in closes or [])
