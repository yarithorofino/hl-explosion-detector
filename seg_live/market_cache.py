"""Caché de velas de 1h y de funding. La pasada pide solo lo nuevo.

Si no hay caché, o está rota, se descarga el tramo entero. El funding de
MID_FUND_SHORT solo cubre la ventana del z-score (90 velas de 4h), no todo
el histórico. El solape reescribe la última vela, que pudo quedar a medias.
"""
import json
import subprocess
from pathlib import Path

from seg_live.pace import HOUR_MS

OVERLAP_HOURS = 2
FUND_OVERLAP_HOURS = 8
# rolling(90) sobre la vela de 4h. Un día de más cubre el borde de las 8h.
FUND_LOOKBACK_HOURS = 90 * 4 + 24
CANDLE_KEEP = 4500 + 72
CANDLE_WIDTH = 6
FUND_WIDTH = 2
MAX_CANDLE_HOLE_MS = 6 * HOUR_MS
MAX_FUND_HOLE_MS = 24 * HOUR_MS


def empty_cache():
    return {"version": 1, "coins": {}}


def _num_row(row, width):
    if not isinstance(row, (list, tuple)) or len(row) != width:
        return None
    try:
        out = [int(row[0])]
        out.extend(float(x) for x in row[1:])
    except (TypeError, ValueError):
        return None
    return out


def series_ok(rows, width, max_hole_ms):
    """Serie monótona y sin un agujero grande. Vacía no sirve de caché."""
    if not isinstance(rows, list) or len(rows) < 2:
        return False
    prev = None
    for row in rows:
        parsed = _num_row(row, width)
        if parsed is None:
            return False
        t = parsed[0]
        if prev is not None and (t <= prev or t - prev > max_hole_ms):
            return False
        prev = t
    return True


def merge_rows(old, new, width):
    """Une por instante. La lista nueva pisa el solape."""
    by_t = {}
    for row in list(old or []) + list(new or []):
        parsed = _num_row(row, width)
        if parsed is None:
            continue
        by_t[parsed[0]] = parsed
    return [by_t[t] for t in sorted(by_t)]


def drop_open_rows(rows, now_ms, step_ms=HOUR_MS):
    """Una vela con t + paso > now todavía se está formando. No entra en la caché."""
    limit = int(now_ms)
    return [r for r in rows or [] if int(r[0]) + int(step_ms) <= limit]


def has_close_at_floor(rows, now_ms, step_ms=HOUR_MS):
    """La vela que cierra en floor(now): su apertura es una hora (o un paso) antes."""
    floor_ms = (int(now_ms) // int(step_ms)) * int(step_ms)
    need = floor_ms - int(step_ms)
    return any(int(r[0]) == need for r in rows or [])


def trim_rows(rows, keep):
    if keep and len(rows) > keep:
        return rows[-keep:]
    return rows


def plan_start(rows, full_start_ms, *, width, max_hole_ms, overlap_ms):
    """Inicio de la petición y si se puede apoyar en la caché."""
    if not series_ok(rows, width, max_hole_ms):
        return int(full_start_ms), False
    return max(int(full_start_ms), int(rows[-1][0]) - int(overlap_ms)), True


def cache_ok(data):
    if not isinstance(data, dict) or data.get("version") != 1:
        return False
    coins = data.get("coins")
    return isinstance(coins, dict)


def coin_rows(cache, coin, key):
    if not cache_ok(cache):
        return None
    coin_map = cache["coins"].get(coin)
    if not isinstance(coin_map, dict):
        return None
    rows = coin_map.get(key)
    return rows if isinstance(rows, list) else None


def put_coin(cache, coin, candles=None, fund=None):
    cache.setdefault("coins", {})
    slot = cache["coins"].setdefault(coin, {})
    if candles is not None:
        slot["1h"] = trim_rows(candles, CANDLE_KEEP)
    if fund is not None:
        slot["fund"] = fund


def merge_market(local, remote):
    """Une dos cachés. En el solape manda la local, que es la pasada que guarda."""
    if not cache_ok(local) and not cache_ok(remote):
        return empty_cache()
    if not cache_ok(local):
        return {"version": 1, "coins": dict((remote or {}).get("coins") or {})}
    if not cache_ok(remote):
        return {"version": 1, "coins": dict(local.get("coins") or {})}
    coins = {}
    names = set(local["coins"]) | set(remote["coins"])
    for name in names:
        loc = local["coins"].get(name) if isinstance(local["coins"].get(name), dict) else {}
        rem = remote["coins"].get(name) if isinstance(remote["coins"].get(name), dict) else {}
        candles = merge_rows(rem.get("1h"), loc.get("1h"), CANDLE_WIDTH)
        fund = merge_rows(rem.get("fund"), loc.get("fund"), FUND_WIDTH)
        slot = {}
        if series_ok(candles, CANDLE_WIDTH, MAX_CANDLE_HOLE_MS):
            slot["1h"] = trim_rows(candles, CANDLE_KEEP)
        elif series_ok(rem.get("1h"), CANDLE_WIDTH, MAX_CANDLE_HOLE_MS):
            slot["1h"] = trim_rows(rem["1h"], CANDLE_KEEP)
        if fund:
            slot["fund"] = fund
        elif isinstance(rem.get("fund"), list):
            slot["fund"] = rem["fund"]
        if slot:
            coins[name] = slot
    return {"version": 1, "coins": coins}


def read_cache(path):
    """None si el fichero no está o está roto: la pasada descarga entero."""
    file = Path(path)
    if not file.exists():
        return None
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not cache_ok(data):
        return None
    return data


def write_cache(path, data):
    file = Path(path)
    file.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n"
    tmp = file.with_suffix(file.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(file)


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
    return data if cache_ok(data) else None


def merge_market_file(path, parent, git_path="seg_live/market.json"):
    """Reescribe la caché unida a la del padre. Una caché rota no pisa la buena."""
    file = Path(path)
    local = read_cache(file)
    remote = _show(parent, git_path)
    if local is None and remote is None:
        return None
    merged = merge_market(local or empty_cache(), remote or empty_cache())
    write_cache(file, merged)
    return merged
