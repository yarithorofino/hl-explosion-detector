"""Bucle del vigilante. Cada ciclo lee la wallet, cruza el estado del piloto y decide.

En ensayo no hay POST a WunderTrading. La alerta de rutina sí sale, marcada dry_run.
"""
import json
import os
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from seg_guard.decide import empty_memory, incident_key, step
from seg_guard.hl_public import read_account
from seg_guard.levels import DEFAULT_WALLET, POLL_SECONDS, STATE_REFRESH_SECONDS
from seg_live.http import blocked, error_body, json_request
from seg_live.pace import public_api_error
from seg_live.payloads import apply_pair, dumps, exit_payload, pair_checklist
from seg_live.urls import webhook_url

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "seg_live" / "config.json"


def _pair_cfg():
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"include_pair": True, "pair_codes": {}}
    if not isinstance(data, dict):
        return {"include_pair": True, "pair_codes": {}}
    return data
BASE = Path(os.environ.get("SEG_GUARD_BASE") or (ROOT / "seg_guard_state"))
PILOT_FILE = Path(os.environ.get("SEG_LIVE_STATE") or (ROOT / "seg_live_state" / "state.json"))


def dry_run_enabled():
    raw = os.environ.get("SEG_DRY_RUN")
    if raw is None or not str(raw).strip():
        return True
    return str(raw).strip().lower() not in ("false", "0", "no", "off")


def wallet_address():
    return (os.environ.get("SEG_WALLET") or DEFAULT_WALLET).strip()


def _iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_memory():
    path = BASE / "state.json"
    if not path.exists():
        return empty_memory()
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        return empty_memory()
    base = empty_memory()
    base.update({k: data.get(k, base[k]) for k in base})
    return base


def save_memory(memory):
    BASE.mkdir(parents=True, exist_ok=True)
    text = json.dumps(memory, ensure_ascii=False, indent=1) + "\n"
    _assert_clean(text)
    (BASE / "state.json").write_text(text, encoding="utf-8")


def append_event(row):
    BASE.mkdir(parents=True, exist_ok=True)
    path = BASE / "events.jsonl"
    prev = path.read_text(encoding="utf-8") if path.exists() else ""
    line = json.dumps(row, ensure_ascii=False)
    _assert_clean(line)
    merged = (prev + line + "\n").splitlines()
    path.write_text("\n".join(merged[-2000:]) + "\n", encoding="utf-8")


def _secret_parts():
    parts = []
    for name in ("WT_WEBHOOK_URL", "WT_WEBHOOK_URLS", "WT_ACTION_CODES", "COPYHL_WEBHOOK_TOKEN", "COPY_HL_WEBHOOK_URL"):
        raw = os.environ.get(name) or ""
        if len(raw) >= 8:
            parts.append(raw)
        if name == "WT_ACTION_CODES" and raw.strip():
            try:
                blob = json.loads(raw)
            except json.JSONDecodeError:
                continue
            stack = [blob]
            while stack:
                cur = stack.pop()
                if isinstance(cur, dict):
                    stack.extend(cur.values())
                elif isinstance(cur, list):
                    stack.extend(cur)
                elif isinstance(cur, str) and len(cur) >= 8:
                    parts.append(cur)
    return parts


def _assert_clean(text):
    for part in _secret_parts():
        if part and part in text:
            raise RuntimeError("el estado del vigilante contiene un secreto; no se guarda")


def load_pilot():
    if not PILOT_FILE.exists():
        return []
    try:
        data = json.loads(PILOT_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    positions = data.get("positions") if isinstance(data, dict) else None
    return positions if isinstance(positions, list) else []


def refresh_pilot_from_git():
    """Trae seg_live/state.json de detector-state. Si no está, deja la copia local."""
    import fcntl
    import subprocess
    lock = open("/tmp/hl-detector-state.lock", "a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        subprocess.run(
            ["git", "fetch", "--no-tags", "--depth=1", "origin",
             "+refs/heads/detector-state:refs/remotes/origin/detector-state"],
            cwd=ROOT, check=False, capture_output=True, timeout=60,
        )
        shown = subprocess.run(
            ["git", "show", "origin/detector-state:seg_live/state.json"],
            cwd=ROOT, check=False, capture_output=True, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()
    if shown.returncode != 0 or not shown.stdout:
        return
    PILOT_FILE.parent.mkdir(parents=True, exist_ok=True)
    PILOT_FILE.write_bytes(shown.stdout)


def load_codes():
    raw = os.environ.get("WT_ACTION_CODES") or ""
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        print("WT_ACTION_CODES no es JSON; no se puede cerrar en vivo.")
        return {}
    return data if isinstance(data, dict) else {}


def _code(codes, coin, side_name):
    block = (codes or {}).get(coin) or (codes or {}).get("*") or {}
    return block.get(f"exit_{side_name}") or None


def post_wt(coin, body):
    url = webhook_url(coin)
    if not url:
        raise RuntimeError("HTTP 0")
    data = json.dumps(body).encode()
    req = json_request(url, data)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            code = getattr(resp, "status", 200)
            if blocked(code, raw):
                raise RuntimeError("HTTP 403")
            if code >= 300:
                raise RuntimeError(f"HTTP {code}")
    except urllib.error.HTTPError as exc:
        raw = error_body(exc)
        if blocked(exc.code, raw):
            raise RuntimeError("HTTP 403") from None
        raise RuntimeError(f"HTTP {exc.code}") from None
    except RuntimeError:
        raise
    except Exception as exc:
        raise RuntimeError(exc.__class__.__name__) from None


def post_alert(event):
    token = (os.environ.get("COPYHL_WEBHOOK_TOKEN") or "").strip()
    url = (os.environ.get("COPY_HL_WEBHOOK_URL") or "").strip()
    if not token or not url:
        return "sin_alerta"
    payload = dict(event)
    payload["events"] = [dict(event)]
    data = json.dumps(payload, ensure_ascii=False).encode()
    req = json_request(url, data, {"Authorization": "Bearer " + token})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            code = getattr(resp, "status", 200)
            if blocked(code, raw):
                return "bloqueo_403"
            return f"http_{code}"
    except urllib.error.HTTPError as exc:
        raw = error_body(exc)
        if blocked(exc.code, raw):
            return "bloqueo_403"
        return f"http_{exc.code}"
    except Exception as exc:
        return "error_" + exc.__class__.__name__


def _mark_alert(memory, key, kind):
    inc = memory["incidents"].setdefault(key, {"alerts": [], "close_sent": False})
    alerts = inc.setdefault("alerts", [])
    if kind not in alerts:
        alerts.append(kind)


def handle(actions, memory, *, dry_run, codes, now):
    """Ejecuta cierres y alertas. Un cierre fallido no se repite."""
    dirty = False
    for action in actions:
        if action["kind"] == "close":
            key = incident_key(action["coin"], action["side"], action["entryPx"])
            code = _code(codes, action["coin"], action["side"])
            body = exit_payload(code or "DRY", size=action["size"], amount_type="base")
            apply_pair(body, action["coin"], _pair_cfg())
            redacted = dumps(body)
            if dry_run:
                print(f"DRY_RUN cierre {action['coin']} {action['side']} tamaño={action['size']} {redacted}")
                status = "dry_run"
                alert_type = "sl_close_sent"
            elif not code:
                print(f"cierre no enviado {action['coin']} {action['side']}: falta el código de salida")
                status = "sin_codigo"
                alert_type = "sl_close_failed"
            else:
                try:
                    post_wt(action["coin"], body)
                    print(f"cierre enviado {action['coin']} {action['side']} tamaño={action['size']} {redacted}")
                    status = "enviado"
                    alert_type = "sl_close_sent"
                except Exception as exc:
                    msg = str(exc)
                    safe = msg if msg.startswith("HTTP ") and len(msg) <= 12 else exc.__class__.__name__
                    print(f"cierre fallido {action['coin']} {action['side']}: {safe}")
                    status = "fallido"
                    alert_type = "sl_close_failed"
            inc = memory["incidents"].setdefault(key, {"alerts": [], "close_sent": False})
            already_alerted = alert_type in (inc.get("alerts") or [])
            _mark_alert(memory, key, alert_type)
            if status == "fallido":
                from seg_guard.decide import close_backoff
                inc["close_sent"] = False
                fails = int(inc.get("close_fails") or 0) + 1
                inc["close_fails"] = fails
                inc["next_close_at"] = now + close_backoff(fails)
                eid = action.get("event_id")
                memory["closes"] = [
                    row for row in (memory.get("closes") or [])
                    if row.get("event_id") != eid
                ]
            event = _event(alert_type, action, dry_run, now)
            append_event({"at": event["at"], "type": alert_type, "coin": action["coin"], "status": status, "dry_run": dry_run})
            if already_alerted:
                print(f"reintento {action['coin']} {action['side']} sin repetir la alerta")
            else:
                print(f"alerta {alert_type} {action['coin']} {post_alert(event)}")
            dirty = True
        elif action["kind"] == "alert":
            event = _event(action["type"], action, dry_run, now)
            append_event({"at": event["at"], "type": action["type"], "coin": action.get("coin"), "dry_run": dry_run})
            print(f"alerta {action['type']} {action.get('coin') or ''} {post_alert(event)}")
            dirty = True
    if dirty:
        save_memory(memory)
    return dirty


def _event(kind, action, dry_run, now):
    return {
        "source": "seg_guard",
        "type": kind,
        "coin": action.get("coin"),
        "side": action.get("side"),
        "size": action.get("size"),
        "entryPx": action.get("entryPx"),
        "sl": action.get("sl"),
        "mark": action.get("mark"),
        "liquidationPx": action.get("liquidationPx"),
        "at": _iso(now),
        "dry_run": bool(dry_run),
    }


def cycle(now, memory, *, dry_run, codes, wallet_reader, pilot):
    """Un ciclo. `wallet_reader` devuelve (posiciones, marks) o lanza."""
    try:
        wallet, marks = wallet_reader()
        api_ok = True
    except Exception as exc:
        print(f"API de Hyperliquid no responde: {public_api_error(exc)}")
        wallet, marks, api_ok = [], {}, False
    actions = step(now, wallet, pilot, memory, marks, api_ok=api_ok)
    handle(actions, memory, dry_run=dry_run, codes=codes, now=now)
    n = 0 if not api_ok else len(wallet)
    print(f"ciclo posiciones={n} acciones={len(actions)} dry_run={'sí' if dry_run else 'no'}")
    return actions


def run_for(seconds, poll=POLL_SECONDS):
    """Turno. Refresca el estado del piloto cada pocos minutos."""
    dry = dry_run_enabled()
    codes = load_codes()
    memory = load_memory()
    wallet = wallet_address()
    print(f"vigilante SL wallet={wallet} dry_run={'sí' if dry else 'no'} turno={seconds}s")
    from seg_live.spec import all_coins
    for line in pair_checklist(codes, all_coins(), _pair_cfg().get("pair_codes")):
        print(line)
    deadline = time.time() + seconds
    last_refresh = 0.0
    while True:
        now = time.time()
        if now - last_refresh >= STATE_REFRESH_SECONDS:
            refresh_pilot_from_git()
            last_refresh = now
        cycle(now, memory, dry_run=dry, codes=codes, wallet_reader=lambda: read_account(wallet), pilot=load_pilot())
        save_memory(memory)
        if time.time() >= deadline:
            break
        time.sleep(min(poll, max(0.0, deadline - time.time())))
    print("turno del vigilante terminado")


def probe():
    """Una lectura de la wallet, sin órdenes. Sirve para la prueba en seco."""
    wallet = wallet_address()
    positions, marks = read_account(wallet)
    print(f"prueba en seco wallet={wallet} posiciones={len(positions)}")
    for pos in positions:
        mark = marks.get(pos["coin"])
        print(
            f"  {pos['coin']} {pos['side_name']} tamaño={pos['size']} "
            f"entrada={pos['entry_px']} mark={mark} liquidacion={pos['liquidation_px']}"
        )
    if not positions:
        print("la wallet no tiene posiciones abiertas")
    return positions


if __name__ == "__main__":
    import sys
    if "--probe" in sys.argv:
        probe()
    else:
        raw = (os.environ.get("SEG_GUARD_MAX_SECONDS") or "").strip()
        try:
            seconds = int(raw) if raw else 345 * 60
        except ValueError:
            seconds = 345 * 60
        if seconds <= 0:
            seconds = 345 * 60
        run_for(seconds)
