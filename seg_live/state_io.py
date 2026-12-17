"""Estado del piloto: `sent` es un dict, y dos escritores no se pisan.

Una lista antigua (la que dejó el PR #30) se convierte en dict al cargar.
Al guardar se une con el estado que ya está en el padre del commit.
"""
import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

# La misma cadencia que CLAIM_TTL del motor: 15 minutos.
CLAIM_TTL_SECONDS = 15 * 60


def normalize_sent(sent):
    """Dict id -> registro. Una lista de ids antiguos entra como legado."""
    if isinstance(sent, dict):
        out = {}
        for key, value in sent.items():
            if isinstance(value, dict):
                out[str(key)] = dict(value)
            else:
                out[str(key)] = {"at": "", "kind": "legacy", "dry_run": False}
        return out
    if isinstance(sent, list):
        out = {}
        for item in sent:
            if isinstance(item, str) and item:
                out[item] = {"at": "", "kind": "legacy", "dry_run": False}
            elif isinstance(item, dict):
                key = item.get("key") or item.get("event_id")
                if key:
                    row = {k: v for k, v in item.items() if k not in ("key", "event_id")}
                    row.setdefault("kind", "legacy")
                    row.setdefault("dry_run", False)
                    row.setdefault("at", "")
                    out[str(key)] = row
        return out
    return {}


def migrate_state(state):
    """Rellena los campos nuevos sin borrar el R ya guardado."""
    if not isinstance(state, dict):
        state = {}
    state["sent"] = normalize_sent(state.get("sent"))
    state.setdefault("positions", [])
    state.setdefault("closed", [])
    state.setdefault("bars_done", [])
    state.setdefault("dry_archived", [])
    if "realized_usd" not in state or state.get("realized_usd") is None:
        total = 0.0
        for row in state.get("closed") or []:
            if isinstance(row, dict) and not row.get("dry_run"):
                total += float(row.get("pnl_usd") or 0)
        state["realized_usd"] = total
    else:
        state["realized_usd"] = float(state.get("realized_usd") or 0)
    peak = state.get("peak_usd")
    state["peak_usd"] = float(state["realized_usd"] if peak is None else peak)
    if state["peak_usd"] < state["realized_usd"]:
        state["peak_usd"] = state["realized_usd"]
    state.setdefault("kill_reason", "")
    state.setdefault("kill_at", "")
    state["warn_dd_sent"] = bool(state.get("warn_dd_sent"))
    state.setdefault("realized_r", 0.0)
    state.setdefault("baseline_r", 0.0)
    state.setdefault("dry_realized_r", 0.0)
    state["kill_latched"] = bool(state.get("kill_latched"))
    state.setdefault("kill_reset_token", "")
    if not isinstance(state.get("notices"), dict):
        state["notices"] = {}
    if not isinstance(state.get("claims"), dict):
        state["claims"] = {}
    if not isinstance(state.get("coin_gaps"), dict):
        state["coin_gaps"] = {}
    if not isinstance(state.get("coin_fail_notice"), dict):
        state["coin_fail_notice"] = {}
    if not isinstance(state.get("coin_fail_recovered"), dict):
        state["coin_fail_recovered"] = {}
    if not isinstance(state.get("delisted_notice"), dict):
        state["delisted_notice"] = {}
    if not isinstance(state.get("delisted_relist"), dict):
        state["delisted_relist"] = {}
    return state


def _parse_at(value):
    if not value:
        return None
    text = str(value).replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def pick_claim(remote, local, sent, now=None):
    """El remoto gana, salvo si caducó sin haberse posteado: entonces manda el más nuevo.

    Un claim con `posted` y sin `sent` no se sustituye. Si se sustituyera, la
    pasada siguiente volvería a enviar lo que la anterior ya posteó y no guardó.
    """
    if remote is None:
        return local
    if local is None:
        return remote
    sent = sent or {}
    eid = remote.get("event_id") or local.get("event_id")
    if eid and eid in sent:
        return remote
    # La marca se sube en un segundo push. El remoto aún no la tiene y está fresco:
    # si aquí ganara el remoto, el POST se olvidaría.
    if local.get("relay") and not remote.get("relay"):
        return local
    if local.get("posted") and not remote.get("posted"):
        return local
    # Un 400 sube el claim sin posted. Si el remoto sigue con posted, gana el local
    # cuando failed es de ese mismo evento y no es anterior al posted o al relay.
    if _local_failed_supersedes(local, remote):
        return local
    if remote.get("failed") and not remote.get("posted") and local and not local.get("failed"):
        return local
    if remote.get("posted"):
        return remote
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    remote_at = _parse_at(remote.get("at"))
    local_at = _parse_at(local.get("at"))
    expired = remote_at is not None and (now - remote_at) >= timedelta(seconds=CLAIM_TTL_SECONDS)
    if expired and not remote.get("posted") and not (eid and eid in sent):
        if local_at is not None and (remote_at is None or local_at >= remote_at):
            return local
    return remote


def _local_failed_supersedes(local, remote):
    if not local or not remote:
        return False
    if not local.get("failed") or local.get("posted"):
        return False
    eid = local.get("event_id")
    if not eid or eid != (remote.get("event_id") or eid):
        return False
    failed_at = _parse_at(local.get("failed"))
    if failed_at is None:
        return False
    for mark in (remote.get("posted"), remote.get("relay")):
        if not mark:
            continue
        at = _parse_at(mark)
        if at is not None and failed_at < at:
            return False
    return True


def merge_claim_maps(remote_map, local_map, sent, now=None):
    out = {}
    for key in set(remote_map or {}) | set(local_map or {}):
        chosen = pick_claim((remote_map or {}).get(key), (local_map or {}).get(key), sent, now)
        if chosen is not None:
            out[key] = chosen
    return out


# No se poda dentro de la ventana que el motor todavía recorre (48 h).
# Pasada esa ventana también se tira un hueco abierto: el motor avisa antes.
GAP_KEEP = timedelta(hours=48)


def _gap_record(value):
    """Lista antigua o el registro {open, done, gen}."""
    if isinstance(value, list):
        opened = [c for c in value if c]
        return {"open": opened, "done": [], "gen": "", "pending_alert": bool(opened)}
    if isinstance(value, dict):
        return {
            "open": [c for c in (value.get("open") or []) if c],
            "done": [c for c in (value.get("done") or []) if c],
            "gen": str(value.get("gen") or ""),
            "pending_alert": bool(value.get("pending_alert")),
        }
    return {"open": [], "done": [], "gen": "", "pending_alert": False}


def _gap_keep(hour, now, record=None):
    """También se poda un hueco abierto si ya pasó GAP_KEEP.

    El motor avisa de esas monedas antes de tirarlas. pending_alert no
    alarga el registro: si no quedan monedas abiertas, el flag se apaga.
    """
    text = str(hour).replace("Z", "+00:00")
    try:
        at = datetime.fromisoformat(text)
    except ValueError:
        return True
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return now - at.astimezone(timezone.utc) <= GAP_KEEP


def _merge_coin_gaps(remote, local, now=None, stale=None):
    """La pasada que tocó la hora manda. Una moneda en `done` no vuelve a `open`."""
    remote = remote if isinstance(remote, dict) else {}
    local = local if isinstance(local, dict) else {}
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    out = {}
    for hour in set(remote) | set(local):
        loc = _gap_record(local[hour]) if hour in local else None
        rem = _gap_record(remote[hour]) if hour in remote else None
        if loc and rem and loc["gen"] and loc["gen"] >= rem["gen"]:
            chosen = loc
        elif loc and rem and rem["gen"] and rem["gen"] > loc["gen"]:
            chosen = rem
        elif loc and rem:
            done = []
            for coin in list(rem["done"]) + list(loc["done"]):
                if coin not in done:
                    done.append(coin)
            opened = []
            for coin in list(rem["open"]) + list(loc["open"]):
                if coin not in done and coin not in opened:
                    opened.append(coin)
            chosen = {"open": opened, "done": done, "gen": loc["gen"] or rem["gen"]}
        else:
            chosen = loc or rem
        opened = [c for c in chosen["open"] if c not in chosen["done"]]
        chosen = {
            "open": opened,
            "done": list(chosen["done"]),
            "gen": chosen["gen"],
            "pending_alert": bool(opened),
        }
        if not _gap_keep(hour, now, chosen):
            if opened and stale is not None:
                stale.append({"hour": str(hour), "coins": list(opened)})
            continue
        if chosen["open"] or chosen["done"]:
            out[str(hour)] = chosen
    return out


def _clock(src, coin):
    if not isinstance(src, dict):
        return ""
    return str(src.get(coin) or "")


def _later_stamp(left, right):
    """El texto más nuevo. Vacío no cuenta."""
    if not left:
        return right
    if not right:
        return left
    at_left = _parse_at(left)
    at_right = _parse_at(right)
    if at_left is None or at_right is None:
        return left if left >= right else right
    return left if at_left >= at_right else right


def _merge_fail_clocks(remote_notice, local_notice, remote_recovered, local_recovered):
    """Por moneda gana el evento más nuevo: el aviso o la recuperación.

    Una recuperación local más nueva que el aviso remoto deja la moneda libre.
    Si no, el aviso viejo volvería en el merge y taparía el fallo siguiente.
    """
    coins = set()
    for src in (remote_notice, local_notice, remote_recovered, local_recovered):
        if isinstance(src, dict):
            coins.update(str(coin) for coin in src)
    notices = {}
    recovered = {}
    for coin in coins:
        note = _later_stamp(_clock(remote_notice, coin), _clock(local_notice, coin))
        heal = _later_stamp(_clock(remote_recovered, coin), _clock(local_recovered, coin))
        if note and (not heal or _later_stamp(note, heal) == note):
            notices[coin] = note
        elif heal:
            recovered[coin] = heal
    return notices, recovered


def merge_into(state, disk):
    """Trae al estado en memoria lo que otro proceso ya guardó, sin tirar lo local."""
    migrate_state(state)
    if not isinstance(disk, dict):
        return state
    for key, value in normalize_sent(disk.get("sent")).items():
        state["sent"].setdefault(key, value)
    done = list(state.get("bars_done") or [])
    for item in disk.get("bars_done") or []:
        if item not in done:
            done.append(item)
    state["bars_done"] = done[-240:]
    notices = dict(state.get("notices") or {})
    for key, value in (disk.get("notices") or {}).items():
        notices.setdefault(key, value)
    state["notices"] = notices
    state["claims"] = merge_claim_maps(
        disk.get("claims"), state.get("claims"), state.get("sent"),
    )
    stale = []
    state["coin_gaps"] = _merge_coin_gaps(
        disk.get("coin_gaps"), state.get("coin_gaps"), stale=stale,
    )
    if stale:
        bag = state.setdefault("_stale_gap_alerts", [])
        if not isinstance(bag, list):
            bag = []
            state["_stale_gap_alerts"] = bag
        seen = {item.get("hour") for item in bag if isinstance(item, dict)}
        for item in stale:
            if item["hour"] not in seen:
                bag.append(item)
                seen.add(item["hour"])
    notices_out, recovered_out = _merge_fail_clocks(
        disk.get("coin_fail_notice"), state.get("coin_fail_notice"),
        disk.get("coin_fail_recovered"), state.get("coin_fail_recovered"),
    )
    state["coin_fail_notice"] = notices_out
    state["coin_fail_recovered"] = recovered_out
    listed_out, relist_out = _merge_fail_clocks(
        disk.get("delisted_notice"), state.get("delisted_notice"),
        disk.get("delisted_relist"), state.get("delisted_relist"),
    )
    state["delisted_notice"] = listed_out
    state["delisted_relist"] = relist_out
    ids = {p.get("event_id") for p in state.get("positions") or []}
    for pos in disk.get("positions") or []:
        if not isinstance(pos, dict):
            continue
        eid = pos.get("event_id")
        if not eid or eid in ids or f"{eid}:exit" in state["sent"]:
            continue
        state["positions"].append(pos)
        ids.add(eid)
    return state


def merge_live(local, remote):
    """Unión para el commit. El dinero sale de los cierres unidos, no del que llegue último."""
    local = migrate_state(dict(local or {}))
    remote = migrate_state(dict(remote or {}))
    sent = normalize_sent(remote.get("sent"))
    sent.update(normalize_sent(local.get("sent")))
    bars = []
    for item in list(remote.get("bars_done") or []) + list(local.get("bars_done") or []):
        if item not in bars:
            bars.append(item)
    positions = {}
    for pos in list(remote.get("positions") or []) + list(local.get("positions") or []):
        if isinstance(pos, dict) and pos.get("event_id"):
            positions[pos["event_id"]] = pos
    kept = [pos for eid, pos in positions.items() if f"{eid}:exit" not in sent]
    closed = {}
    for row in list(remote.get("closed") or []) + list(local.get("closed") or []):
        if isinstance(row, dict) and row.get("event_id"):
            closed[row["event_id"]] = row
    out = dict(local)
    out["sent"] = sent
    out["bars_done"] = bars[-240:]
    notices = dict(remote.get("notices") or {})
    notices.update(local.get("notices") or {})
    out["notices"] = notices
    out["claims"] = merge_claim_maps(remote.get("claims"), local.get("claims"), sent)
    out["coin_gaps"] = _merge_coin_gaps(remote.get("coin_gaps"), local.get("coin_gaps"))
    notices_out, recovered_out = _merge_fail_clocks(
        remote.get("coin_fail_notice"), local.get("coin_fail_notice"),
        remote.get("coin_fail_recovered"), local.get("coin_fail_recovered"),
    )
    out["coin_fail_notice"] = notices_out
    out["coin_fail_recovered"] = recovered_out
    listed_out, relist_out = _merge_fail_clocks(
        remote.get("delisted_notice"), local.get("delisted_notice"),
        remote.get("delisted_relist"), local.get("delisted_relist"),
    )
    out["delisted_notice"] = listed_out
    out["delisted_relist"] = relist_out
    out.pop("_stale_gap_alerts", None)
    out["positions"] = kept
    out["closed"] = list(closed.values())[-500:]
    if closed:
        realized = dry_r = live_r = 0.0
        for row in closed.values():
            r = float(row.get("r") or 0)
            if row.get("dry_run"):
                dry_r += r
            else:
                live_r += r
                realized += float(row.get("pnl_usd") or 0)
        out["realized_usd"] = round(realized, 4)
        out["realized_r"] = round(live_r, 4)
        out["dry_realized_r"] = round(dry_r, 4)
    else:
        out["realized_usd"] = max(float(local.get("realized_usd") or 0), float(remote.get("realized_usd") or 0))
        out["realized_r"] = max(float(local.get("realized_r") or 0), float(remote.get("realized_r") or 0))
        out["dry_realized_r"] = max(float(local.get("dry_realized_r") or 0), float(remote.get("dry_realized_r") or 0))
    token_local = local.get("kill_reset_token") or ""
    token_remote = remote.get("kill_reset_token") or ""
    if token_local and token_local != token_remote:
        out["peak_usd"] = float(local.get("peak_usd") or 0)
        out["kill_latched"] = bool(local.get("kill_latched"))
        out["kill_reason"] = local.get("kill_reason") or ""
        out["kill_at"] = local.get("kill_at") or ""
        out["warn_dd_sent"] = bool(local.get("warn_dd_sent"))
        out["kill_reset_token"] = token_local
    else:
        out["peak_usd"] = max(
            float(local.get("peak_usd") or 0),
            float(remote.get("peak_usd") or 0),
            float(out["realized_usd"] or 0),
        )
        out["kill_latched"] = bool(local.get("kill_latched") or remote.get("kill_latched"))
        if remote.get("kill_latched") and not local.get("kill_latched"):
            out["kill_reason"] = remote.get("kill_reason") or ""
            out["kill_at"] = remote.get("kill_at") or ""
        out["warn_dd_sent"] = bool(local.get("warn_dd_sent") or remote.get("warn_dd_sent"))
        if float(out["realized_usd"] or 0) >= float(out["peak_usd"] or 0) - 1e-9:
            out["warn_dd_sent"] = False
    return out


def merge_guard(local, remote):
    """Une cierres e incidentes. Un fallo local más nuevo no se tapa con un cierre viejo."""
    local = dict(local or {})
    remote = dict(remote or {})
    closes = []
    seen = set()
    for row in list(remote.get("closes") or []) + list(local.get("closes") or []):
        if not isinstance(row, dict):
            continue
        key = (row.get("event_id"), row.get("coin"), row.get("side"), row.get("at"))
        if key in seen:
            continue
        seen.add(key)
        closes.append(row)
    incidents = {}
    for key, inc in (remote.get("incidents") or {}).items():
        if isinstance(inc, dict):
            incidents[key] = dict(inc)
    for key, inc in (local.get("incidents") or {}).items():
        if not isinstance(inc, dict):
            continue
        prev = incidents.get(key) or {}
        merged = dict(prev)
        merged.update(inc)
        alerts = []
        for kind in list(prev.get("alerts") or []) + list(inc.get("alerts") or []):
            if kind not in alerts:
                alerts.append(kind)
        merged["alerts"] = alerts
        local_fails = int(inc.get("close_fails") or 0)
        remote_fails = int(prev.get("close_fails") or 0)
        if local_fails > remote_fails and not inc.get("close_sent"):
            merged["close_sent"] = False
        else:
            merged["close_sent"] = bool(prev.get("close_sent") or inc.get("close_sent"))
        times = [t for t in (prev.get("next_close_at"), inc.get("next_close_at")) if t is not None]
        if times:
            merged["next_close_at"] = max(times)
        fails = max(local_fails, remote_fails)
        if fails:
            merged["close_fails"] = fails
        incidents[key] = merged
    out = dict(local)
    out["closes"] = closes[-500:]
    out["incidents"] = incidents
    return out


def _show(parent, git_path):
    shown = subprocess.run(
        ["git", "show", f"{parent}:{git_path}"],
        capture_output=True,
    )
    if shown.returncode != 0 or not shown.stdout:
        return None
    try:
        data = json.loads(shown.stdout.decode("utf-8"))
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def merge_state_file(path, parent, git_path):
    """Reescribe `path` unido al JSON del padre. Si el padre no tiene el fichero, solo migra."""
    file = Path(path)
    try:
        local = json.loads(file.read_text(encoding="utf-8")) if file.exists() else {}
    except json.JSONDecodeError:
        local = {}
    if not isinstance(local, dict):
        local = {}
    remote = _show(parent, git_path) or {}
    if git_path.endswith("seg_guard/state.json"):
        merged = merge_guard(local, remote)
    else:
        merged = merge_live(local, remote)
    text = json.dumps(merged, ensure_ascii=False, indent=1) + "\n"
    tmp = file.with_suffix(file.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(file)
    return merged
