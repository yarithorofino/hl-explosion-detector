"""Una pasada del piloto: mismas señales que el paper, topes de cartera y webhook.

El estado de la cuenta no filtra señales, salvo el tope de 6 posiciones, una posición
por moneda y el kill switch. Una repetición con el mismo estado no vuelve a enviar.
"""
import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from seg_live.book import BAR_HOURS, _walk, frame, levels_from_entry, manage_open, mask_for, pending_signal
from seg_live.maker import chase_fill
from seg_live.payloads import apply_pair, dumps, entry_payload, exit_payload
from seg_live.schedule import bar_key
from seg_live.sizing import isolated_leverage, size_position
from seg_live.spec import (
    CAPITAL_USD,
    KILL_DD_R,
    MAX_LEVERAGE,
    MAX_POSITIONS,
    MIN_NOTIONAL_USD,
    PILOT,
    RISK_PCT,
    SEGMENTS,
    all_coins,
    WARN_DD_R,
)
from seg_live.state_io import CLAIM_TTL_SECONDS, merge_into, migrate_state

FRESH = pd.Timedelta(minutes=55)
# Una vela de señal que cerró hace más de esto ya no se recupera.
RECOVER = pd.Timedelta(hours=2)
# Huecos más viejos que esto no se reexploran: evita reavisar toda la historia.
LOOKBACK_HOURS = 48
# Una entrada recuperada exige que quede al menos esta fracción del R:R de diseño
# (tpx/ksl del preset). X1 diseña 1:1; un suelo de 2 lo descartaría siempre.
RR_KEEP = 0.75
# Una reserva que no llegó a guardar el envío se puede tomar pasados estos minutos.
CLAIM_TTL = pd.Timedelta(seconds=CLAIM_TTL_SECONDS)
# Estos descartes se anotan en el registro y no disparan el webhook.
LOG_ONLY_REASONS = frozenset({"ocupada", "max_positions", "pausa", "kill"})
# Tres intentos de 40 s: las dos primeras velas de 1 minuto cubren la ventana.
FILL_BARS = 2


def empty_state():
    return {
        "version": 1,
        "positions": [],
        "sent": {},
        "closed": [],
        "realized_r": 0.0,
        "realized_usd": 0.0,
        "peak_usd": 0.0,
        "baseline_r": 0.0,
        "dry_realized_r": 0.0,
        "kill_latched": False,
        "kill_reason": "",
        "kill_at": "",
        "warn_dd_sent": False,
        "kill_reset_token": "",
        "dry_archived": [],
        "bars_done": [],
        "notices": {},
        "claims": {},
        "coin_gaps": {},
        "coin_fail_notice": {},
        "coin_fail_recovered": {},
        "delisted_notice": {},
        "delisted_relist": {},
    }


def _wall_now():
    """Reloj real. El `now` de la pasada es la vela, no la hora del POST."""
    return datetime.now(timezone.utc)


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


def _opt_float(cfg, key):
    if not cfg or key not in cfg or cfg[key] is None:
        return None
    return float(cfg[key])


def _cfg(cfg):
    cfg = cfg or {}
    capital = float(cfg.get("capital_usd", CAPITAL_USD))
    risk_pct = float(cfg.get("risk_pct", RISK_PCT))
    kill_dd = _opt_float(cfg, "kill_dd_r")
    warn_dd = _opt_float(cfg, "warn_dd_r")
    return {
        "capital_usd": capital,
        "risk_usd": float(cfg["risk_usd"]) if "risk_usd" in cfg else capital * risk_pct,
        "max_positions": int(cfg.get("max_positions", MAX_POSITIONS)),
        "max_leverage": float(cfg.get("max_leverage", MAX_LEVERAGE)),
        "kill_dd_r": KILL_DD_R if kill_dd is None else kill_dd,
        "warn_dd_r": WARN_DD_R if warn_dd is None else warn_dd,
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


def signal_close_time(sig):
    return _stamp(sig["signal_time"]) + pd.Timedelta(hours=BAR_HOURS[sig["tf"]])


def iter_close_hours(now, lookback=LOOKBACK_HOURS):
    """Cierres de 1h, del más antiguo al más reciente, dentro de la ventana."""
    end = _stamp(bar_key(now))
    start = end - pd.Timedelta(hours=lookback - 1)
    t = start
    while t <= end:
        yield t
        t += pd.Timedelta(hours=1)


def _sig_dict(sid, seg, tf, regla, filt, ex, coin, side, i, T, A, ksl, tpx):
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
        "event_id": f"seg_v1:{sid}:{coin}:{int(pd.Timestamp(T[i]).timestamp() * 1000)}",
    }


def signal_index(frames, start=None):
    """Indicadores una vez por serie. La clave es el cierre de la vela de señal.

    Una vela sale aquí solo si `pending_signal`, con el histórico cortado en
    esa vela, también la devolvería. El resultado tiene que coincidir.
    """
    from seg_live.spec import EXITS, START
    import numpy as np

    start = START if start is None else start
    out = {}
    for sid, seg, tf, regla, side, filt, ex in PILOT:
        ksl, tpx, _, _ = EXITS[ex]
        hours = BAR_HOURS[tf]
        for coin in SEGMENTS[seg]:
            d = (frames.get(coin) or {}).get(tf)
            if d is None or len(d) < 3:
                continue
            m, A = mask_for(d, regla, side, filt)
            O = d.o.to_numpy(dtype=float)
            H = d.h.to_numpy(dtype=float)
            L = d.l.to_numpy(dtype=float)
            C = d.c.to_numpy(dtype=float)
            T = d.index
            n = len(d)
            busy = -1
            for j in np.flatnonzero(m):
                if T[j] < start or j <= busy or not (A[j] > 0):
                    continue
                close_t = _stamp(T[j]) + pd.Timedelta(hours=hours)
                out.setdefault(close_t, []).append(
                    _sig_dict(sid, seg, tf, regla, filt, ex, coin, side, j, T, A, ksl, tpx)
                )
                if j + 1 >= n or not (O[j + 1] > 0):
                    continue
                x, _, k, _ = _walk(side, j, float(O[j + 1]), float(A[j]), ex, O, H, L, C)
                busy = n if x is None or k is None else k
    return out


def signals_on_close(frames, close_time, start=None, index=None):
    """Señales cuya vela cierra exactamente en `close_time` (1h, o 4h si toca)."""
    close_time = _stamp(close_time)
    if index is not None:
        return list(index.get(close_time, []))
    found = []
    for sid, seg, tf, regla, side, filt, ex in PILOT:
        hours = BAR_HOURS[tf]
        if int(close_time.hour) % int(hours) != 0:
            continue
        for coin in SEGMENTS[seg]:
            d = (frames.get(coin) or {}).get(tf)
            if d is None or len(d) < 3:
                continue
            closed = d[d.index < close_time]
            if len(closed) < 3:
                continue
            last = _stamp(closed.index[-1])
            if last + pd.Timedelta(hours=hours) != close_time:
                continue
            sig = pending_signal(sid, seg, tf, regla, side, filt, ex, coin, closed, start=start)
            if sig is None:
                continue
            if signal_close_time(sig) != close_time:
                continue
            found.append(sig)
    return found


def _market_price(coin, frames, marks):
    if marks and coin in marks and marks[coin] not in (None, ""):
        try:
            px = float(marks[coin])
        except (TypeError, ValueError):
            px = 0.0
        if px > 0:
            return px
    h1 = (frames.get(coin) or {}).get("1h")
    if h1 is not None and len(h1):
        px = float(h1.c.iloc[-1])
        if px > 0:
            return px
    return None


def _planned_entry(sig, frames, forming=None):
    """Apertura de la vela de 1h que empieza cuando cierra la señal.

    Es la misma entrada que el backtest. En 4h no vale el cierre de la vela
    de señal: la apertura está en la serie de 1h, en `close_t`.
    """
    close_t = signal_close_time(sig)
    if forming is not None:
        ts, px = forming
        if _stamp(ts) == close_t and float(px) > 0:
            return float(px)
    h1 = (frames.get(sig["coin"]) or {}).get("1h")
    if h1 is not None and len(h1):
        later = h1[h1.index >= close_t]
        if len(later) and float(later.o.iloc[0]) > 0:
            return float(later.o.iloc[0])
    frame_df = (frames.get(sig["coin"]) or {}).get(sig["tf"])
    if frame_df is None or not len(frame_df):
        return None
    later = frame_df[frame_df.index >= close_t]
    if len(later) and float(later.o.iloc[0]) > 0:
        return float(later.o.iloc[0])
    sig_t = _stamp(sig["signal_time"])
    if sig_t in frame_df.index:
        return float(frame_df.loc[sig_t].c)
    return float(frame_df.c.iloc[-1])


def late_block_reason(side, planned, atr, exit_rule, market):
    """None si la entrada recuperada sigue siendo válida al precio actual.

    El stop y el TP son los de la vela de señal. No se abre si el precio ya
    cruzó el stop, ni si cruzó el TP, ni si el R:R que queda (distancia al TP
    / distancia al stop) es menos de RR_KEEP veces el R:R de diseño (tpx/ksl).
    Un preset sin TP, como X3, solo mira el stop.
    """
    lv = levels_from_entry(side, planned, atr, exit_rule)
    stop, tp = lv["stop"], lv["tp"]
    if side == 1 and market <= stop:
        return "stop_cruzado"
    if side == -1 and market >= stop:
        return "stop_cruzado"
    if tp is None or lv["tpx"] <= 0 or lv["ksl"] <= 0:
        return None
    if side == 1 and market >= tp:
        return "rr"
    if side == -1 and market <= tp:
        return "rr"
    risk = abs(float(market) - float(stop))
    reward = (float(tp) - float(market)) * side
    design = lv["tpx"] / lv["ksl"]
    if risk <= 0 or design <= 0 or (reward / risk) < RR_KEEP * design:
        return "rr"
    return None


def _touched_stop_or_tp(sig, frames, entry):
    """True si alguna vela de 1h, desde el cierre de la señal, toca el stop o el TP."""
    h1 = (frames.get(sig["coin"]) or {}).get("1h")
    if h1 is None or not len(h1) or entry is None or entry <= 0:
        return False
    lv = levels_from_entry(sig["side"], entry, sig["atr"], sig["exit_rule"])
    start = signal_close_time(sig)
    side = int(sig["side"])
    for row in h1.itertuples():
        if _stamp(row.Index) < start:
            continue
        hi, lo = float(row.h), float(row.l)
        if side == 1:
            if lo <= lv["stop"]:
                return True
            if lv["tp"] is not None and hi >= lv["tp"]:
                return True
        else:
            if hi >= lv["stop"]:
                return True
            if lv["tp"] is not None and lo <= lv["tp"]:
                return True
    return False


def _paper_already_closed(sig, frames, entry):
    """True si, entrando a tiempo, la caminata ya habría cerrado antes de ahora.

    En 4h el stop y el TP se miran en las velas de 1h de ese intervalo: una mecha
    que el cierre de 4h no enseña sí puede haberlos tocado.
    """
    if sig.get("tf") == "4h":
        return _touched_stop_or_tp(sig, frames, entry)
    d = (frames.get(sig["coin"]) or {}).get(sig["tf"])
    if d is None or entry is None or entry <= 0:
        return False
    pos = {
        "signal_time": _iso(sig["signal_time"]),
        "entry": float(entry),
        "atr": sig["atr"],
        "side": sig["side"],
        "exit_rule": sig["exit_rule"],
        "tf": sig["tf"],
        "segment": sig["segment"],
        "strategy": sig["strategy"],
        "coin": sig["coin"],
        "order_type": "market",
    }
    try:
        result = manage_open(pos, d)
    except Exception:
        return False
    if not result:
        return False
    return not result.get("open")


def _claim_age(claim, now):
    try:
        at = _stamp((claim or {}).get("at"))
    except (TypeError, ValueError):
        return None
    return _stamp(now) - at


def _claim_fresh(claim, now):
    age = _claim_age(claim, now)
    return age is not None and age < CLAIM_TTL


def _prune(state, now=None):
    sent = state["sent"]
    if len(sent) > 4000:
        items = sorted(sent.items(), key=lambda kv: kv[1].get("at", ""))
        state["sent"] = dict(items[-3000:])
    state["closed"] = state.get("closed", [])[-500:]
    state["dry_archived"] = state.get("dry_archived", [])[-200:]
    notes = state.get("notices") or {}
    if len(notes) > 4000:
        items = sorted(notes.items(), key=lambda kv: (kv[1] or {}).get("at", ""))
        state["notices"] = dict(items[-3000:])
    now = _stamp(now) if now is not None else _stamp(pd.Timestamp.now(tz="UTC"))
    kept = {}
    for key, claim in (state.get("claims") or {}).items():
        age = _claim_age(claim, now)
        if age is None or age <= pd.Timedelta(hours=LOOKBACK_HOURS):
            kept[key] = claim
    state["claims"] = kept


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
    pnl = float(row["pnl_usd"])
    state["realized_r"] = float(state.get("realized_r") or 0) + r
    state["realized_usd"] = float(state.get("realized_usd") or 0) + pnl
    peak = float(state.get("peak_usd") or 0)
    if state["realized_usd"] > peak:
        state["peak_usd"] = state["realized_usd"]
        state["warn_dd_sent"] = False
    logs.append(
        f"salida {position['strategy']} {position['coin']} {result['exit_reason']} "
        f"R={r:.3f} acumulado={state['realized_r']:.3f} usd={state['realized_usd']:.2f}"
    )
    ensure_kill(state, cfg, logs, result.get("exit_time"))


def _mark(state, key, kind, dry, now):
    state["sent"][key] = {"at": _iso(now), "kind": kind, "dry_run": bool(dry)}


def drawdown_r(state, cfg):
    """R desde el máximo realizado. El denominador es el R base de la config, no el de cada operación."""
    risk = float(cfg["risk_usd"]) or 1.0
    realized = float(state.get("realized_usd") or 0)
    peak = float(state.get("peak_usd") or 0)
    return (realized - peak) / risk


def ensure_kill(state, cfg, logs, now=None):
    """Pestillo si el realizado cae kill_dd_r desde su máximo. Un aviso, una vez, en warn_dd_r."""
    realized = float(state.get("realized_usd") or 0)
    peak = float(state.get("peak_usd") or 0)
    if realized > peak:
        state["peak_usd"] = realized
        state["warn_dd_sent"] = False
        peak = realized
    dd = drawdown_r(state, cfg)
    usd = realized - peak
    warn = cfg.get("warn_dd_r")
    if warn is not None and dd <= float(warn) and not state.get("warn_dd_sent"):
        state["warn_dd_sent"] = True
        logs.append(
            f"aviso drawdown {dd:.1f}R ({usd:.2f} USDC) desde el máximo de {peak:.2f} USDC. "
            "Sin acción: las entradas siguen hasta el kill."
        )
    limit = cfg.get("kill_dd_r")
    if limit is not None and dd <= float(limit) and not state.get("kill_latched"):
        state["kill_latched"] = True
        state["kill_reason"] = "dd_pico"
        state["kill_at"] = _iso(now) if now is not None else ""
        logs.append(
            f"KILL SWITCH: drawdown {dd:.1f}R ({usd:.2f} USDC) desde el máximo "
            f"llegó a {float(limit):.0f}R. No se abren operaciones nuevas. "
            "Las abiertas siguen gestionándose. Para reanudar hay que cambiar SEG_KILL_RESET."
        )


def apply_kill_reset(state, token, logs):
    token = (token or "").strip()
    if not token or token == (state.get("kill_reset_token") or ""):
        return
    state["kill_reset_token"] = token
    state["baseline_r"] = float(state.get("realized_r") or 0)
    state["peak_usd"] = float(state.get("realized_usd") or 0)
    state["warn_dd_sent"] = False
    state["kill_reason"] = ""
    state["kill_at"] = ""
    was = bool(state.get("kill_latched"))
    state["kill_latched"] = False
    if was:
        logs.append(
            "Kill switch rearmado a mano. El máximo queda en el realizado actual."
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


def maker_limit(pos):
    """Precio del límite. Una post-only recuperada sale al precio de envío, no al cierre."""
    if pos.get("recovered") and pos.get("send_price"):
        return float(pos["send_price"])
    return float(pos["signal_close"])


def maker_start(pos):
    """Inicio de la ventana de 1 minuto. Una recuperada cuenta desde el envío real."""
    if pos.get("recovered") and pos.get("send_time"):
        return pos["send_time"]
    return pos.get("entry_time")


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
        filled, price = chase_fill(
            int(pos["side"]), maker_limit(pos), list(bars)[:FILL_BARS], float(pos["chase"]),
        )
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
    """Si otro proceso ya guardó esta vela, no se reenvía la entrada.

    `sent` se queda en dict. Una lista en disco se normaliza y se une, no se pisa.
    """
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
    merge_into(state, disk)


def slot_key(strategy, coin, signal_time):
    """Una entrada por estrategia, moneda y vela. No depende del formato del event_id."""
    return f"{strategy}|{coin}|{_iso(signal_time)}"


def _claim_path(base, slot):
    name = hashlib.sha256(slot.encode("utf-8")).hexdigest()
    return Path(base) / "claims" / name


def _run_id():
    return os.environ.get("GITHUB_RUN_ID") or f"local-{os.getpid()}"


def _write_state_atomic(base, state):
    """El push lee este fichero. Si el claim solo está en memoria, el remoto no lo ve."""
    path = Path(base) / "state.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name("state.json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def claim_entry(state, slot, eid, now, dry_run=False):
    """'ok' si la reserva es nuestra, 'taken' si otra pasada la tiene, 'failed' si no se pudo subir.

    Una reserva de más de CLAIM_TTL se puede tomar si no se llegó a postear.
    Si ya tiene `posted` y no está en `sent`, no se vuelve a reservar: el que llama
    decide si la registra como incierta o si hace un único relevo.
    """
    if eid in (state.get("sent") or {}):
        return "taken"
    now = _stamp(now)
    run_id = _run_id()
    existing = (state.get("claims") or {}).get(slot)
    failed_take = bool(
        existing
        and existing.get("event_id") == eid
        and existing.get("failed")
        and not existing.get("posted")
    )
    if existing and existing.get("event_id") == eid and existing.get("posted") and not failed_take:
        if existing.get("relay"):
            return "relayed"
        if dry_run:
            return "posted_dry"
        return "posted_open"
    if (
        not failed_take
        and existing
        and existing.get("event_id") == eid
        and existing.get("run") not in (None, run_id)
        and _claim_fresh(existing, now)
    ):
        return "taken"
    resume = bool(
        not failed_take
        and existing
        and existing.get("run") == run_id
        and existing.get("event_id") == eid
    )
    steal = bool(
        failed_take
        or (
            existing
            and existing.get("event_id") == eid
            and existing.get("run") not in (None, run_id)
            and not _claim_fresh(existing, now)
        )
    )
    base = (os.environ.get("SEG_LIVE_BASE") or "").strip()
    if base and not _take_file(base, slot, run_id, now, resume=resume, steal=steal):
        return "taken"
    state.setdefault("claims", {})[slot] = {"run": run_id, "event_id": eid, "at": _iso(now)}
    if os.environ.get("GITHUB_ACTIONS") == "true":
        if not base:
            return "failed"
        _write_state_atomic(base, state)
        outcome = _push_claim(base, slot, run_id)
        if outcome != "ok":
            release_claim(slot, run_id)
            if outcome == "taken":
                try:
                    disk = json.loads((Path(base) / "state.json").read_text(encoding="utf-8"))
                    remote = (disk.get("claims") or {}).get(slot)
                    if remote:
                        state["claims"][slot] = remote
                except (OSError, json.JSONDecodeError):
                    state["claims"].pop(slot, None)
                return "taken"
            state["claims"].pop(slot, None)
            return "failed"
    return "ok"


def mark_claim_flag(state, slot, flag):
    """Sube `posted` o `relay` con el mismo push que la reserva, antes del POST."""
    claim = (state.get("claims") or {}).get(slot)
    if not claim:
        return False
    claim[flag] = _iso(_wall_now())
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return True
    base = (os.environ.get("SEG_LIVE_BASE") or "").strip()
    if not base:
        claim.pop(flag, None)
        return False
    _write_state_atomic(base, state)
    outcome = _push_claim(base, slot, claim.get("run") or _run_id())
    if outcome != "ok":
        claim.pop(flag, None)
        _write_state_atomic(base, state)
        return False
    return True


def fail_claim(state, slot):
    """Un POST que no llegó (y no es incierto) no puede dejar `posted` en el remoto."""
    claim = (state.get("claims") or {}).get(slot)
    if not claim:
        return False
    claim.pop("posted", None)
    claim.pop("relay", None)
    claim["failed"] = _iso(_wall_now())
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return True
    base = (os.environ.get("SEG_LIVE_BASE") or "").strip()
    if not base:
        return False
    _write_state_atomic(base, state)
    return _push_claim(base, slot, claim.get("run") or _run_id()) == "ok"


def _take_file(base, slot, run_id, now, resume=False, steal=False):
    """True si el fichero local queda a nuestro nombre.

    Uno fresco no se pisa, ni siquiera si el id de la pasada coincide: dos
    procesos del mismo runner no deben mandar la misma entrada. `resume`
    solo sigue si este estado ya tenía la reserva.
    """
    path = _claim_path(base, slot)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and steal:
        try:
            path.unlink()
        except OSError:
            return False
    if path.exists():
        try:
            owner = path.read_text(encoding="utf-8")
        except OSError:
            owner = ""
        age = _stamp(now).timestamp() - path.stat().st_mtime
        fresh = age < CLAIM_TTL.total_seconds()
        if fresh:
            return bool(resume and owner == run_id)
        try:
            path.unlink()
        except OSError:
            return False
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return False
    try:
        os.write(fd, run_id.encode("utf-8"))
    finally:
        os.close(fd)
    return True


def release_claim(slot, run_id=None):
    base = (os.environ.get("SEG_LIVE_BASE") or "").strip()
    if not base:
        return
    path = _claim_path(base, slot)
    try:
        if run_id is not None and path.read_text(encoding="utf-8") != run_id:
            return
        path.unlink()
    except OSError:
        return


def _repo_root():
    root = (os.environ.get("SEG_LIVE_ROOT") or "").strip()
    if root:
        return Path(root)
    return Path(__file__).resolve().parent.parent


def _push_claim(base, slot, run_id):
    """Empuja el estado ya escrito en disco. 'ok', 'taken' o 'failed'.

    Dos intentos como máximo: el guardado normal puede reintentar más, pero
    esta reserva no debe encadenar seis esperas.
    """
    import subprocess
    root = _repo_root()
    script = root / "scripts" / "seg_live_save_state.sh"
    env = os.environ.copy()
    env["SEG_LIVE_PUSH_ATTEMPTS"] = "2"
    env["SEG_LIVE_PUSH_SLEEP"] = "1"
    env["SEG_LIVE_BASE"] = str(base)
    try:
        proc = subprocess.run(
            ["bash", str(script)], cwd=str(root), env=env, check=False,
        )
    except OSError:
        return "failed"
    path = Path(base) / "state.json"
    try:
        disk = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return "failed"
    owner = ((disk.get("claims") or {}).get(slot) or {}).get("run")
    if owner == run_id:
        return "ok" if proc.returncode == 0 else "failed"
    if owner:
        return "taken"
    if proc.returncode != 0:
        return "failed"
    return "failed"


def send_uncertain(exc):
    """Timeout o 5xx: el POST pudo ejecutarse. Un 4xx no."""
    msg = str(exc).strip()
    if msg.startswith("HTTP "):
        try:
            code = int(msg[5:].strip())
        except ValueError:
            return False
        return 500 <= code <= 599
    return msg in ("TimeoutError", "timeout") or "timed out" in msg.lower()


def _wallet_hit(wallet, open_coins, coin, side_name=None):
    """La posición si la wallet la tiene, False si se sabe que no, None si no hay lectura."""
    if wallet is not None:
        for pos in wallet:
            if pos.get("coin") != coin:
                continue
            if side_name is None or pos.get("side_name") == side_name:
                return pos
        return False
    if open_coins is not None:
        return True if coin in open_coins else False
    return None


def _confirm_entries(state, wallet, open_coins, logs, wallet_known):
    """La pasada siguiente: si la wallet no tiene la entrada, no cuenta R."""
    if not wallet_known and wallet is None and open_coins is None:
        return
    if wallet_known and wallet is None and open_coins is None:
        logs.append("sin lectura de la wallet; las entradas por confirmar siguen abiertas")
        return
    kept = []
    for pos in state.get("positions") or []:
        if pos.get("dry_run") or pos.get("fill_status") not in ("por_confirmar", "incierto"):
            kept.append(pos)
            continue
        hit = _wallet_hit(wallet, open_coins, pos["coin"], pos.get("side_name"))
        if hit:
            pos["fill_status"] = "confirmada"
            if isinstance(hit, dict) and hit.get("entry_px"):
                pos["fill_entry"] = hit["entry_px"]
            logs.append(f"entrada confirmada {pos['strategy']} {pos['coin']}")
            kept.append(pos)
        else:
            pos["fill_status"] = "no_abierta"
            logs.append(f"entrada no abierta {pos['strategy']} {pos['coin']}: no cuenta R")
    state["positions"] = kept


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
    wallet=None,
    wallet_known=False,
    marks=None,
    alerter=None,
    failed_coins=None,
    delisted=None,
):
    """Procesa salidas y, si caben, entradas. `sender` hace el POST; en ensayo no se llama.

    `frames[coin][tf]` son velas cerradas. `forming[coin]` es (apertura_ts, open) de la vela en curso.
    """
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    cfg = _cfg(config)
    state = state or empty_state()
    migrate_state(state)
    universe = set(all_coins())
    delisted_set = None if delisted is None else {str(c) for c in delisted if c}
    logs = []
    payloads = []
    fill_notes = []
    notices = []
    gap_rows = []
    sz = sz or {}

    apply_kill_reset(state, kill_reset, logs)
    ensure_kill(state, cfg, logs, now)
    _confirm_entries(state, wallet, open_coins, logs, wallet_known)
    archive_dry_positions(state, dry_run, logs)
    fill_notes.extend(classify_fills(state, minute_windows, logs, now))

    def deliver(kind, event_key, body, coin, slot=None):
        redacted = dumps(body)

        def remember(mark_kind, dry):
            _mark(state, event_key, mark_kind, dry, now)
            if slot and slot != event_key:
                _mark(state, slot, mark_kind, dry, now)

        if dry_run:
            logs.append(f"DRY_RUN {kind} {redacted}")
            remember(kind, True)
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
            if kind == "entry" and send_uncertain(exc):
                logs.append(f"envío incierto {safe}: se comprueba la wallet en la pasada siguiente")
                remember("entry_incierto", False)
                payloads.append({"dry_run": False, "kind": kind, "event_id": event_key, "body": body, "uncertain": True})
                return "uncertain"
            logs.append(f"fallo al enviar {kind}: {safe}")
            return False
        logs.append(f"enviado {kind} {redacted}")
        remember(kind, False)
        payloads.append({"dry_run": False, "kind": kind, "event_id": event_key, "body": body})
        return True

    still_open = []
    for pos in list(state["positions"]):
        d = (frames.get(pos["coin"]) or {}).get(pos["tf"])
        if d is None:
            logs.append(f"sin velas para gestionar {pos['strategy']} {pos['coin']}")
            still_open.append(pos)
            continue
        if pos.get("fill_status") in ("incierto", "por_confirmar"):
            still_open.append(pos)
            continue
        result = manage_open(pos, d, live_fees=not pos.get("dry_run"))
        if result is None or result.get("open"):
            if result and result.get("stop_actual") is not None:
                pos["stop_actual"] = result["stop_actual"]
            still_open.append(pos)
            continue
        exit_key = pos["event_id"] + ":exit"
        reason = result["exit_reason"]
        from seg_guard.decide import guard_already_closed
        already = guard_already_closed(guard_closes, pos)
        holds = None
        if not pos.get("dry_run"):
            holds = _wallet_hit(wallet, open_coins, pos["coin"], pos.get("side_name"))
        if holds:
            if already:
                logs.append(
                    f"el vigilante ya pidió el cierre {pos['strategy']} {pos['coin']}; "
                    "la wallet sigue, no se libera"
                )
            elif reason == "tiempo" and exit_key not in state["sent"]:
                code = _code(codes, pos["coin"], _kind(pos["side"], "exit"))
                if code or dry_run:
                    body = exit_payload(code or "DRY", size=pos["size"], amount_type=cfg["amount_type"])
                    apply_pair(body, pos["coin"], cfg)
                    deliver("exit", exit_key, body, pos["coin"])
                    logs.append(
                        f"salida por tiempo enviada {pos['strategy']} {pos['coin']}; "
                        "la wallet sigue, no se libera"
                    )
                else:
                    logs.append(
                        f"salida por tiempo {pos['strategy']} {pos['coin']} sin código; "
                        "la wallet sigue, no se libera"
                    )
            else:
                logs.append(
                    f"la wallet sigue con {pos['strategy']} {pos['coin']}; no se da por cerrada"
                )
            still_open.append(pos)
            continue
        if exit_key in state["sent"]:
            _book(state, pos, result, cfg, logs)
            continue
        flat = holds is False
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
    state.setdefault("notices", {})
    vela = bar_key(now)
    current_close = _stamp(vela)
    done_at_start = []
    for item in state.get("bars_done") or []:
        try:
            done_at_start.append(_stamp(item))
        except (TypeError, ValueError):
            continue
    anchor = min(done_at_start) if done_at_start else current_close
    sig_index = signal_index(frames, start=start)

    def _mark_hour(key):
        hechos = list(state.get("bars_done") or [])
        if key not in hechos:
            hechos.append(key)
        state["bars_done"] = hechos[-240:]

    def notice(kind, reason, sig=None, hour=None, delay_s=0, coins=None):
        if sig is not None:
            key = f"{kind}:{reason}:{sig['event_id']}"
            if key in state["notices"] or sig["event_id"] in state["sent"]:
                return
        else:
            key = f"aviso:{kind}:{hour}"
            if key in state["notices"]:
                return
        state["notices"][key] = {"at": _iso(now), "type": kind, "reason": reason}
        row = {
            "source": "seg_guard",
            "at": _iso(now),
            "type": kind,
            "reason": reason,
            "delay_s": int(delay_s),
            "dry_run": bool(dry_run),
        }
        if sig is not None:
            row.update({
                "strategy": sig["strategy"],
                "coin": sig["coin"],
                "side": sig["side_name"],
                "signal_time": _iso(sig["signal_time"]),
            })
            logs.append(
                f"{kind} {sig['strategy']} {sig['coin']} {sig['side_name']} "
                f"vela={row['signal_time']} motivo={reason} retraso={int(delay_s)}s"
            )
        else:
            row["hour"] = hour
            if coins:
                row["coins"] = list(coins)
            logs.append(f"{kind} hora={hour} motivo={reason}")
        notices.append(row)
        quiet = reason in LOG_ONLY_REASONS
        grouped = kind in ("hour_gap", "signal_missed") and reason not in ("envio", "sin_wallet", "sin_velas")
        if grouped:
            gap_rows.append(row)
            return
        if quiet or alerter is None:
            return
        try:
            alerter(dict(row))
        except Exception as exc:
            logs.append(f"aviso no enviado: {exc.__class__.__name__}")

    def _alert_hold(sig, reason, delay_s):
        """Avisa del fallo una vez, sin cerrar la señal: se reintenta dentro de las 2 h."""
        key = f"{reason}:{sig['event_id']}"
        label = "envío" if reason == "envio" else reason
        if key in state["notices"]:
            logs.append(f"reintento {sig['strategy']} {sig['coin']} sin repetir el aviso de {label}")
            return
        state["notices"][key] = {"at": _iso(now), "type": "signal_skipped", "reason": reason}
        row = {
            "source": "seg_guard",
            "at": _iso(now),
            "type": "signal_skipped",
            "reason": reason,
            "delay_s": int(delay_s),
            "dry_run": bool(dry_run),
            "strategy": sig["strategy"],
            "coin": sig["coin"],
            "side": sig["side_name"],
            "signal_time": _iso(sig["signal_time"]),
        }
        notices.append(row)
        logs.append(
            f"signal_skipped {sig['strategy']} {sig['coin']} {sig['side_name']} "
            f"vela={row['signal_time']} motivo={reason} retraso={int(delay_s)}s"
        )
        if alerter is not None:
            try:
                alerter(dict(row))
            except Exception as exc:
                logs.append(f"aviso no enviado: {exc.__class__.__name__}")

    hold_hour = {"retry": False}

    def consider(sig, *, late):
        if delisted_set is not None and sig["coin"] in delisted_set:
            return
        eid = sig["event_id"]
        label = f"{sig['strategy']} {sig['coin']}"
        slot = slot_key(sig["strategy"], sig["coin"], sig["signal_time"])
        delay_s = int((_stamp(now) - signal_close_time(sig)).total_seconds())
        if delay_s > int(RECOVER.total_seconds()):
            notice("signal_missed", "retraso", sig, delay_s=delay_s)
            return
        if (
            eid in state["sent"]
            or slot in state["sent"]
            or any(p["event_id"] == eid for p in state["positions"])
        ):
            logs.append(f"salto {label}: señal ya registrada")
            return
        if paused or killed:
            notice("signal_skipped", "pausa" if paused else "kill", sig, delay_s=delay_s)
            return
        if not dry_run and (wallet_known or open_coins is not None):
            if wallet_known and wallet is None and open_coins is None:
                _alert_hold(sig, "sin_wallet", delay_s)
                hold_hour["retry"] = True
                logs.append(f"salto {label}: no se pudo leer la wallet")
                return
            posted_claim = (state.get("claims") or {}).get(slot) or {}
            already_posted = (
                posted_claim.get("posted")
                and posted_claim.get("event_id") == eid
                and eid not in state["sent"]
            )
            if _wallet_hit(wallet, open_coins, sig["coin"]) and not already_posted:
                notice("signal_skipped", "wallet", sig, delay_s=delay_s)
                logs.append(f"salto {label}: la wallet ya tiene la moneda")
                return
        if sig["coin"] in occupied:
            notice("signal_skipped", "ocupada", sig, delay_s=delay_s)
            logs.append(f"salto {label}: ya hay una posición en la moneda")
            return
        if len(state["positions"]) >= cfg["max_positions"]:
            notice("signal_skipped", "max_positions", sig, delay_s=delay_s)
            logs.append(f"salto {label}: tope de {cfg['max_positions']} posiciones")
            return
        d = (frames.get(sig["coin"]) or {}).get(sig["tf"])
        if d is None or not len(d):
            notice("signal_skipped", "sin_velas", sig, delay_s=delay_s)
            logs.append(f"salto {label}: sin velas")
            return
        if late:
            planned = _planned_entry(sig, frames, (forming or {}).get(sig["coin"]))
            market = _market_price(sig["coin"], frames, marks)
            if planned is None or planned <= 0 or market is None:
                notice("signal_skipped", "entrada", sig, delay_s=delay_s)
                logs.append(f"salto {label}: entrada no válida")
                return
            if _paper_already_closed(sig, frames, planned):
                notice("signal_skipped", "ya_cerrada", sig, delay_s=delay_s)
                logs.append(f"salto {label}: la salida ya habría ocurrido")
                return
            why_late = late_block_reason(sig["side"], planned, sig["atr"], sig["exit_rule"], market)
            if why_late:
                notice("signal_skipped", why_late, sig, delay_s=delay_s)
                logs.append(f"salto {label}: {why_late}")
                return
            lv = levels_from_entry(sig["side"], planned, sig["atr"], sig["exit_rule"])
            send_px = market
            book_entry = planned
        else:
            entry, used_close = _reference_entry(sig, d, (forming or {}).get(sig["coin"]))
            if entry <= 0:
                notice("signal_skipped", "entrada", sig, delay_s=delay_s)
                logs.append(f"salto {label}: entrada no válida")
                return
            lv = levels_from_entry(sig["side"], entry, sig["atr"], sig["exit_rule"])
            send_px = entry
            book_entry = entry
            if used_close:
                logs.append(f"entrada por cierre de señal {label}: la API aún no traía la apertura")
        meta = sz.get(sig["coin"]) or {}
        stop_frac = abs(send_px - lv["stop"]) / send_px if send_px else 0
        lev = isolated_leverage(stop_frac, meta.get("maxLeverage"), cfg["max_leverage"])
        if lev is None:
            notice("signal_skipped", "apalancamiento", sig, delay_s=delay_s)
            logs.append(f"salto {label}: la liquidación quedaría antes del stop")
            return
        sized, why = size_position(
            send_px,
            lv["stop"],
            risk_usd=cfg["risk_usd"],
            capital_usd=cfg["capital_usd"],
            max_leverage=lev,
            sz_decimals=meta.get("szDecimals", 0),
            min_notional=cfg["min_notional_usd"],
            coin_max_leverage=lev,
        )
        if sized is None:
            reason = "nocional" if why and "nocional" in why else "tamano"
            notice("signal_skipped", reason, sig, delay_s=delay_s)
            logs.append(f"salto {label}: no se puede dimensionar ({why})")
            return
        if sized["capped"]:
            logs.append(
                f"tamaño recortado {label}: apalancamiento tope {sized['leverage_cap']:.0f}x, "
                f"riesgo {sized['risk_usd']:.2f} USDC"
            )
        execution = _execution(cfg, sig["strategy"])
        code = _code(codes, sig["coin"], _kind(sig["side"], "enter"))
        if not dry_run and not code:
            notice("signal_skipped", "sin_codigo", sig, delay_s=delay_s)
            logs.append(f"salto {label}: falta el código de acción en WT_ACTION_CODES")
            return
        body, notes_wh = entry_payload(
            code or "DRY",
            side=sig["side"],
            size=sized["size"],
            entry=send_px,
            stop=lv["stop"],
            tp=lv["tp"],
            atr=sig["atr"],
            exit_rule=sig["exit_rule"],
            execution=execution,
            amount_type=cfg["amount_type"],
            leverage=lev,
        )
        apply_pair(body, sig["coin"], cfg)
        for note in notes_wh:
            logs.append(f"aviso webhook {label}: {note}")
        reserved = claim_entry(state, slot, eid, now, dry_run=dry_run)
        existing = (state.get("claims") or {}).get(slot) or {}
        book_uncertain = False
        book_wallet = False
        if reserved == "taken":
            fresh = _claim_fresh(existing, now) if existing else True
            hold_hour["retry"] = True
            logs.append(f"salto {label}: señal ya reservada")
            if not fresh and eid not in state["sent"] and not existing.get("posted"):
                notice("signal_skipped", "reservada", sig, delay_s=delay_s)
            return
        if reserved in ("posted_dry", "relayed"):
            book_uncertain = True
        elif reserved == "posted_open":
            if execution.get("order_type") == "best_bid_ask_limit":
                book_uncertain = True
                logs.append(f"salto {label}: post-only ya posteada, queda incierta")
            elif wallet is None and open_coins is None:
                hold_hour["retry"] = True
                logs.append(f"salto {label}: ya se posteó y no se lee la wallet; no se reenvía")
                return
            elif _wallet_hit(wallet, open_coins, sig["coin"]):
                book_wallet = True
                logs.append(f"salto {label}: ya se posteó y la wallet tiene la moneda")
            elif not mark_claim_flag(state, slot, "relay"):
                _alert_hold(sig, "envio", delay_s)
                hold_hour["retry"] = True
                logs.append(f"salto {label}: no se pudo marcar el relevo")
                return
        elif reserved != "ok":
            _alert_hold(sig, "envio", delay_s)
            hold_hour["retry"] = True
            logs.append(f"salto {label}: no se pudo reservar")
            return
        elif not mark_claim_flag(state, slot, "posted"):
            _alert_hold(sig, "envio", delay_s)
            hold_hour["retry"] = True
            logs.append(f"salto {label}: no se pudo marcar el envío")
            return
        sent_at = _wall_now()
        if book_uncertain or book_wallet:
            sent_how = "incierto" if book_uncertain else "wallet"
            posted_at = existing.get("posted")
            if posted_at:
                sent_at = posted_at
            if book_uncertain:
                notice("signal_skipped", "incierto", sig, delay_s=delay_s)
                logs.append(f"salto {label}: envío ya posteado, queda incierto")
            _mark(state, eid, "entry_incierto" if book_uncertain else "entry", bool(dry_run), now)
            if slot != eid:
                _mark(state, slot, "entry_incierto" if book_uncertain else "entry", bool(dry_run), now)
        else:
            sent_how = deliver("entry", eid, body, sig["coin"], slot=slot)
            if not sent_how:
                fail_claim(state, slot)
                release_claim(slot, (state.get("claims") or {}).get(slot, {}).get("run"))
                _alert_hold(sig, "envio", delay_s)
                hold_hour["retry"] = True
                return
        close_t = signal_close_time(sig)
        sig_t = _stamp(sig["signal_time"])
        if sig_t in d.index:
            signal_px = float(d.loc[sig_t].c)
        else:
            signal_px = float(d.c.iloc[-1])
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
            "entry": book_entry,
            "stop": lv["stop"],
            "tp": lv["tp"],
            "atr": sig["atr"],
            "size": sized["size"],
            "risk_usd": sized["risk_usd"],
            "notional": sized["notional"],
            "leverage": lev,
            "order_type": execution["order_type"],
            "after_max_attempts": execution["after_max_attempts"],
            "chase": execution["max_chase_distance"],
            "signal_close": signal_px,
            "send_price": send_px,
            "send_time": _iso(sent_at),
            "recovered": bool(late),
            "dry_run": bool(dry_run),
            "fill_status": (
                "incierto" if book_uncertain or sent_how == "incierto" else
                "confirmada" if book_wallet else
                (
                    ("mercado" if execution["order_type"] == "market" else "pendiente")
                    if dry_run else
                    ("incierto" if sent_how == "uncertain" else "por_confirmar")
                )
            ),
        }
        state["positions"].append(pos)
        occupied.add(sig["coin"])
        modo = "mercado" if execution["order_type"] == "market" else "post-only"
        tp_txt = "—" if lv["tp"] is None else f"{lv['tp']:.8g}"
        origen = "recuperada" if late else "a tiempo"
        logs.append(
            f"entrada {label} {sig['side_name']} {modo} {origen} tamaño={sized['size']} "
            f"envio={send_px:.8g} entrada={book_entry:.8g} stop={lv['stop']:.8g} tp={tp_txt} "
            f"riesgo={sized['risk_usd']:.2f}"
        )

    failed = [
        c for c in (failed_coins or [])
        if c and c in universe and (delisted_set is None or c not in delisted_set)
    ]
    state.setdefault("coin_gaps", {})
    pass_gen = _iso(now)

    def _open_of(key):
        raw = (state.get("coin_gaps") or {}).get(key)
        if isinstance(raw, list):
            return list(raw)
        if isinstance(raw, dict):
            done = set(raw.get("done") or [])
            return [c for c in (raw.get("open") or []) if c not in done]
        return []

    def _rec(key):
        raw = (state.get("coin_gaps") or {}).get(key)
        if isinstance(raw, list):
            rec = {"open": list(raw), "done": [], "gen": ""}
        elif isinstance(raw, dict):
            rec = {
                "open": list(raw.get("open") or []),
                "done": list(raw.get("done") or []),
                "gen": str(raw.get("gen") or ""),
            }
        else:
            rec = {"open": [], "done": [], "gen": ""}
        rec["pending_alert"] = bool(raw.get("pending_alert")) if isinstance(raw, dict) else False
        rec["gen"] = pass_gen
        rec["open"] = [c for c in rec["open"] if c not in rec["done"]]
        rec["pending_alert"] = bool(rec["open"])
        state["coin_gaps"][key] = rec
        return rec

    def _mark_done(key, coins):
        if not coins:
            return
        rec = _rec(key)
        for coin in coins:
            if coin not in rec["done"]:
                rec["done"].append(coin)
            if coin in rec["open"]:
                rec["open"].remove(coin)
        if not rec["open"]:
            rec["pending_alert"] = False

    def _note_failed(key):
        if not failed:
            return
        rec = _rec(key)
        for coin in failed:
            if coin not in rec["done"] and coin not in rec["open"]:
                rec["open"].append(coin)
        rec["pending_alert"] = bool(rec["open"])

    fail_due = []

    def _fail_due(coin):
        last = (state.get("coin_fail_notice") or {}).get(coin)
        healed = (state.get("coin_fail_recovered") or {}).get(coin)
        if healed and (not last or str(healed) > str(last)):
            return True
        if not last:
            return True
        try:
            return _stamp(now) - _stamp(last) >= pd.Timedelta(hours=24)
        except (TypeError, ValueError):
            return True

    def _queue_fail(coins, hour, delay_s=0):
        for coin in coins:
            if coin in fail_due or not _fail_due(coin):
                continue
            fail_due.append(coin)
        if coins and fail_due and not getattr(_queue_fail, "hour", None):
            _queue_fail.hour = hour
            _queue_fail.delay = int(delay_s)

    def _emit_fail_group():
        if not fail_due:
            return
        notice(
            "signal_missed", "sin_velas", hour=getattr(_queue_fail, "hour", None) or vela,
            coins=list(fail_due), delay_s=getattr(_queue_fail, "delay", 0),
        )
        book = state.setdefault("coin_fail_notice", {})
        healed = state.setdefault("coin_fail_recovered", {})
        for coin in fail_due:
            book[coin] = _iso(now)
            healed.pop(coin, None)

    def _note_recovered(coins):
        book = state.setdefault("coin_fail_notice", {})
        healed = state.setdefault("coin_fail_recovered", {})
        for coin in coins:
            if coin not in book:
                continue
            logs.append(f"velas de {coin} recuperadas")
            book.pop(coin, None)
            healed[coin] = _iso(now)

    def _emit_stale_gaps():
        from seg_live.state_io import _gap_keep, _gap_record
        items = list(state.pop("_stale_gap_alerts", None) or [])
        seen = {item.get("hour") for item in items if isinstance(item, dict)}
        for hour, raw in list((state.get("coin_gaps") or {}).items()):
            rec = _gap_record(raw)
            if not rec["open"]:
                continue
            if _gap_keep(hour, _stamp(now), rec):
                continue
            if hour not in seen:
                items.append({"hour": str(hour), "coins": list(rec["open"])})
                seen.add(hour)
            state["coin_gaps"].pop(hour, None)
        for item in items:
            coins = [c for c in (item.get("coins") or []) if c]
            if not coins:
                continue
            hour = item.get("hour")
            try:
                delay = int((_stamp(now) - _stamp(hour)).total_seconds())
            except (TypeError, ValueError):
                delay = 0
            notice("signal_missed", "sin_velas", hour=hour, coins=coins, delay_s=delay)
            logs.append(
                f"hueco viejo hora={hour} monedas={','.join(coins)} motivo=sin_velas"
            )
            book = state.setdefault("coin_fail_notice", {})
            healed = state.setdefault("coin_fail_recovered", {})
            failing = set(failed)
            for coin in coins:
                if coin not in failing and frames.get(coin):
                    continue
                book[coin] = _iso(now)
                healed.pop(coin, None)

    def _retry_gaps(key, age, late_hour):
        """Vuelve a mirar solo las monedas abiertas. Las de `done` no se tocan."""
        rec = _rec(key)
        opened = [c for c in rec["open"] if c not in rec["done"]]
        still = [c for c in opened if c in failed or not (frames.get(c))]
        ready = [c for c in opened if c not in still]
        if age > RECOVER:
            if ready:
                batch = signals_on_close(frames, _stamp(key), start=start, index=sig_index)
                for sig in batch:
                    if sig["coin"] not in ready or sig["event_id"] in state["sent"]:
                        continue
                    notice(
                        "signal_missed", "retraso", sig,
                        delay_s=int((_stamp(now) - signal_close_time(sig)).total_seconds()),
                    )
                _mark_done(key, ready)
                rec = state["coin_gaps"][key]
            if still:
                _queue_fail(still, key, int(age.total_seconds()))
                logs.append(
                    f"signal_missed hora={key} motivo=sin_velas monedas={','.join(still)}"
                )
                for coin in still:
                    if coin not in rec["done"]:
                        rec["done"].append(coin)
            rec["open"] = []
            rec["pending_alert"] = False
            return
        if ready:
            if late_hour:
                batch = signals_on_close(frames, _stamp(key), start=start, index=sig_index)
            else:
                batch = collect_signals(frames, now, start=start)
            hold_hour["retry"] = False
            for sig in batch:
                if sig["coin"] not in ready:
                    continue
                consider(sig, late=late_hour)
                if hold_hour["retry"] and sig["coin"] not in still:
                    still.append(sig["coin"])
                    ready = [c for c in ready if c != sig["coin"]]
            _mark_done(key, ready)
        rec = state["coin_gaps"][key]
        rec["open"] = [c for c in still if c not in rec["done"]]
        rec["pending_alert"] = bool(rec["open"])

    def _retire(coin):
        if coin not in universe:
            return True
        return delisted_set is not None and coin in delisted_set

    def _drop_retired_gaps():
        """Una moneda delistada o que ya no está en el piloto no genera hueco ni sin_velas."""
        from seg_live.state_io import _gap_record
        gaps = state.get("coin_gaps") or {}
        for hour, raw in list(gaps.items()):
            rec = _gap_record(raw)
            rec["open"] = [c for c in rec["open"] if not _retire(c)]
            rec["done"] = [c for c in rec["done"] if not _retire(c)]
            rec["pending_alert"] = bool(rec["open"])
            if rec["open"] or rec["done"]:
                gaps[hour] = rec
            else:
                gaps.pop(hour, None)
        for key in ("coin_fail_notice", "coin_fail_recovered"):
            book = state.get(key)
            if not isinstance(book, dict):
                continue
            for coin in list(book):
                if _retire(coin):
                    book.pop(coin, None)
        bag = state.get("_stale_gap_alerts")
        if isinstance(bag, list):
            kept_bag = []
            for item in bag:
                if not isinstance(item, dict):
                    continue
                coins = [c for c in (item.get("coins") or []) if c and not _retire(c)]
                if not coins:
                    continue
                row = dict(item)
                row["coins"] = coins
                kept_bag.append(row)
            state["_stale_gap_alerts"] = kept_bag

    def _sync_delisted():
        """Un aviso por moneda. Si vuelve a listarse, el siguiente delistado avisa otra vez."""
        if delisted_set is None:
            return
        notice_book = state.setdefault("delisted_notice", {})
        relist_book = state.setdefault("delisted_relist", {})
        for coin in list(notice_book):
            if coin in delisted_set:
                continue
            relist_book[coin] = _iso(now)
            notice_book.pop(coin, None)
            logs.append(f"{coin} vuelve a estar listada")
        watched = set(delisted_set) & universe
        for pos in state.get("positions") or []:
            coin = pos.get("coin")
            if coin and coin in delisted_set:
                watched.add(coin)
        for coin in sorted(watched):
            last = notice_book.get(coin)
            healed = relist_book.get(coin)
            if last and (not healed or str(last) > str(healed)):
                continue
            positions = [p for p in (state.get("positions") or []) if p.get("coin") == coin]
            row = {
                "source": "seg_guard",
                "type": "coin_delisted",
                "coin": coin,
                "coins": [coin],
                "reason": "delisted",
                "dry_run": bool(dry_run),
                "at": _iso(now),
            }
            if positions:
                pos = positions[0]
                row["strategy"] = pos.get("strategy")
                row["side"] = pos.get("side_name")
                row["size"] = pos.get("size")
                row["priority"] = "high"
                row["positions"] = [
                    {
                        "strategy": p.get("strategy"),
                        "side": p.get("side_name"),
                        "size": p.get("size"),
                        "dry_run": bool(p.get("dry_run")),
                    }
                    for p in positions
                ]
                logs.append(
                    f"coin_delisted {coin} con posición {pos.get('strategy')} "
                    f"{pos.get('side_name')} tamaño={pos.get('size')}"
                )
            else:
                logs.append(f"coin_delisted {coin}")
            notices.append(row)
            if alerter is not None:
                try:
                    alerter(dict(row))
                except Exception as exc:
                    logs.append(f"aviso no enviado: {exc.__class__.__name__}")
            notice_book[coin] = _iso(now)
            relist_book.pop(coin, None)

    _drop_retired_gaps()
    _sync_delisted()
    _emit_stale_gaps()

    for close_t in iter_close_hours(now):
        key = _iso(close_t)
        age = _stamp(now) - close_t
        if close_t < anchor:
            _mark_hour(key)
            continue
        gaps = _open_of(key)
        if key in (state.get("bars_done") or []) and not gaps:
            if key == vela:
                logs.append(f"vela {vela} ya procesada; no se reenvían entradas")
            continue
        _merge_saved_claims(state)
        _drop_retired_gaps()
        _sync_delisted()
        _emit_stale_gaps()
        gaps = _open_of(key)
        if key in (state.get("bars_done") or []) and not gaps:
            if key == vela:
                logs.append(f"vela {vela} ya procesada; no se reenvían entradas")
            continue
        if key in (state.get("bars_done") or []) and gaps:
            late_hour = key != vela or age > FRESH
            _retry_gaps(key, age, late_hour)
            continue
        if age > RECOVER:
            sigs = signals_on_close(frames, close_t, start=start, index=sig_index)

            def _unsent(sig, reason):
                return (
                    f"{reason}:{sig['event_id']}" in state["notices"]
                    and sig["event_id"] not in state["sent"]
                )

            failed_envio = [sig for sig in sigs if _unsent(sig, "envio")]
            failed_wallet = [sig for sig in sigs if _unsent(sig, "sin_wallet")]
            stuck = failed_envio or failed_wallet
            if stuck:
                notice(
                    "signal_missed", "envio" if failed_envio else "sin_wallet", stuck[0],
                    delay_s=int((_stamp(now) - signal_close_time(stuck[0])).total_seconds()),
                )
            else:
                pending = [
                    sig for sig in sigs
                    if sig["event_id"] not in state["sent"]
                ]
                if pending or not sigs:
                    notice("hour_gap", "hueco", hour=key, delay_s=int(age.total_seconds()))
                for sig in pending:
                    notice(
                        "signal_missed", "retraso", sig,
                        delay_s=int((_stamp(now) - signal_close_time(sig)).total_seconds()),
                    )
            _mark_hour(key)
            continue
        hold_hour["retry"] = False
        late_hour = key != vela or age > FRESH
        if late_hour:
            batch = signals_on_close(frames, close_t, start=start, index=sig_index)
        else:
            batch = collect_signals(frames, now, start=start)
        done_now = set(_rec(key)["done"]) if key in (state.get("coin_gaps") or {}) else set()
        held = set()
        evaluated = []
        for sig in batch:
            if sig["coin"] in done_now or sig["coin"] in held:
                continue
            consider(sig, late=late_hour)
            if hold_hour["retry"]:
                held.add(sig["coin"])
            else:
                evaluated.append(sig["coin"])
        for coin in frames:
            if coin in failed or coin in held or coin in done_now:
                continue
            evaluated.append(coin)
        _mark_done(key, evaluated)
        _note_failed(key)
        if not hold_hour["retry"]:
            _mark_hour(key)

    _note_recovered([c for c in frames if c not in failed and c in (state.get("coin_fail_notice") or {})])
    _emit_fail_group()

    if gap_rows and alerter is not None:
        try:
            alerter({
                "source": "seg_guard",
                "type": "hour_gap",
                "reason": "hueco",
                "dry_run": bool(dry_run),
                "at": _iso(now),
                "count": len(gap_rows),
                "hours": [row.get("hour") for row in gap_rows if row.get("hour")],
                "signals": [
                    {
                        "strategy": row.get("strategy"),
                        "coin": row.get("coin"),
                        "side": row.get("side"),
                        "signal_time": row.get("signal_time"),
                        "reason": row.get("reason"),
                    }
                    for row in gap_rows if row.get("strategy")
                ],
            })
        except Exception as exc:
            logs.append(f"aviso no enviado: {exc.__class__.__name__}")

    if state.get("kill_latched"):
        logs.append("estado: KILL SWITCH ACTIVO")
    dd = drawdown_r(state, cfg)
    dd_usd = float(state.get("realized_usd") or 0) - float(state.get("peak_usd") or 0)
    logs.append(
        f"resumen abiertas={len(state['positions'])} R_vivo={float(state.get('realized_r') or 0):.3f} "
        f"dd_pico_R={dd:.2f} dd_pico_usd={dd_usd:.2f} "
        f"R_ensayo={float(state.get('dry_realized_r') or 0):.3f} "
        f"dry_run={'sí' if dry_run else 'no'} pausa={'sí' if paused else 'no'}"
    )
    _prune(state, now)
    return {"logs": logs, "payloads": payloads, "fills": fill_notes, "notices": notices, "state": state}


def parse_now(value=None):
    if value is None:
        return datetime.now(timezone.utc)
    t = pd.Timestamp(value)
    if t.tzinfo is None:
        t = t.tz_localize("UTC")
    return t.to_pydatetime()
