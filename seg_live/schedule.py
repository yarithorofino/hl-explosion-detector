"""Horario del piloto. El cron de GitHub no es fiable; el vigilante es el reloj."""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path


def closed_hour(now):
    """Hora UTC de la vela de 1h que ya debería estar cerrada."""
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now = now.astimezone(timezone.utc)
    closed = now.replace(minute=0, second=0, microsecond=0)
    if now.minute < 3:
        closed -= timedelta(hours=1)
    return closed


def bar_key(now):
    return closed_hour(now).strftime("%Y-%m-%dT%H:%M:%SZ")


def should_chain(elapsed_s, min_s=600, no_chain=""):
    """Un turno que muere enseguida no debe encolar otro al momento."""
    if str(no_chain).strip().lower() in ("1", "true", "yes", "si", "sí"):
        return False
    return int(elapsed_s) >= int(min_s)


def engine_due(now, done_hours):
    """Entre el minuto 5 y el 15, una vez por hora. None si no toca o ya se lanzó.

    La ventana cierra antes del cron de respaldo (minuto 42) para que no coincidan.
    """
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now = now.astimezone(timezone.utc)
    if now.minute < 5 or now.minute > 15:
        return None
    key = bar_key(now)
    if key in (done_hours or []):
        return None
    return key


def load_hours(path):
    p = Path(path)
    if not p.exists():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if isinstance(data, dict):
        data = data.get("hours") or []
    if not isinstance(data, list):
        return []
    return [str(item) for item in data][-72:]


def remember_hour(path, key):
    hours = load_hours(path)
    if key not in hours:
        hours.append(key)
    hours = hours[-72:]
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(hours) + "\n", encoding="utf-8")
    tmp.replace(p)
    return hours


def due_from_file(path, now=None):
    return engine_due(now or datetime.now(timezone.utc), load_hours(path))
