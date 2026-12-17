"""Pasada horaria del piloto. Lee velas públicas, actualiza el estado y, si no es ensayo, hace POST.

SEG_DRY_RUN solo manda de verdad cuando vale exactamente false, 0, no u off.
La URL y los códigos salen de secretos y no se imprimen.
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pandas as pd

from seg_live import hl
from seg_live.book import frame
from seg_guard.hl_public import read_account
from seg_live.engine import empty_state, maker_start, parse_now, run_once
from seg_live.pace import public_api_error, retry_delay
from seg_live.http import blocked, error_body, json_request
from seg_live.payloads import pair_checklist
from seg_live.spec import all_coins
from seg_live.urls import webhook_url
from seg_live.market_cache import (
    CANDLE_WIDTH,
    FUND_OVERLAP_HOURS,
    FUND_WIDTH,
    MAX_CANDLE_HOLE_MS,
    MAX_FUND_HOLE_MS,
    OVERLAP_HOURS,
    coin_rows,
    drop_open_rows,
    empty_cache,
    has_close_at_floor,
    plan_start,
    put_coin,
    read_cache,
    series_ok,
    write_cache,
    merge_rows,
)
from seg_live.spec import PILOT, SEGMENTS, START, WARMUP_HOURS

ROOT = Path(__file__).resolve().parent.parent
BASE = Path(os.environ.get("SEG_LIVE_BASE") or (ROOT / "seg_live_state"))
CONFIG_PATH = Path(__file__).resolve().parent / "config.json"
SZ_PATH = Path(__file__).resolve().parent / "sz_decimals.json"


def _truthy(name, default):
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    return str(raw).strip().lower() in ("1", "true", "yes", "si", "sí", "on")


def dry_run_enabled():
    """Ensayo salvo que la variable pida explícitamente el envío real."""
    raw = os.environ.get("SEG_DRY_RUN")
    if raw is None or not str(raw).strip():
        return True
    return str(raw).strip().lower() not in ("false", "0", "no", "off")


def load_codes():
    raw = os.environ.get("WT_ACTION_CODES") or ""
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        print("WT_ACTION_CODES no es JSON; no se envía nada en vivo.")
        return {}
    if not isinstance(data, dict):
        print("WT_ACTION_CODES no es un objeto; no se envía nada en vivo.")
        return {}
    return data


def load_state():
    path = BASE / "state.json"
    if not path.exists():
        return empty_state()
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise RuntimeError("state.json no es un objeto")
    return data


def _secret_parts():
    parts = []
    for name in ("WT_WEBHOOK_URL", "WT_ACTION_CODES", "SEG_NOTIFY_URL", "SEG_KILL_RESET"):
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


def assert_clean(text, label):
    for part in _secret_parts():
        if part and part in text:
            raise RuntimeError(f"{label} contiene un secreto; no se guarda")


def save_outputs(state, fills, logs, notices=None):
    BASE.mkdir(parents=True, exist_ok=True)
    state_path = BASE / "state.json"
    text = json.dumps(state, ensure_ascii=False, indent=1) + "\n"
    assert_clean(text, "el estado")
    state_path.write_text(text, encoding="utf-8")
    if fills:
        fill_path = BASE / "fills.jsonl"
        prev = fill_path.read_text(encoding="utf-8") if fill_path.exists() else ""
        extra = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in fills)
        merged = (prev + extra).splitlines()
        body = "\n".join(merged[-5000:]) + "\n"
        assert_clean(body, "el registro de fills")
        fill_path.write_text(body, encoding="utf-8")
    event_path = BASE / "events.jsonl"
    prev = event_path.read_text(encoding="utf-8") if event_path.exists() else ""
    now = parse_now().strftime("%Y-%m-%dT%H:%M:%SZ")
    extra = "".join(
        json.dumps({"at": now, "msg": line}, ensure_ascii=False) + "\n" for line in logs
    )
    extra += "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in (notices or []))
    merged = (prev + extra).splitlines()
    body = "\n".join(merged[-2000:]) + "\n"
    assert_clean(body, "el registro")
    event_path.write_text(body, encoding="utf-8")


def post_webhook(body, coin=None):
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


def needed_tfs():
    """Cada segmento lleva su marco y, siempre, la serie de 1h.

    Las midcaps solo operan en 4h, pero la entrada y el stop se miran en la
    apertura y las mechas de 1h. La descarga ya es de 1h.
    """
    out = {}
    for _sid, seg, tf, *_rest in PILOT:
        out.setdefault(seg, set()).add(tf)
        out[seg].add("1h")
    return out


_SECRET_ENV = (
    "WT_WEBHOOK_URL",
    "WT_WEBHOOK_URLS",
    "WT_ACTION_CODES",
    "SEG_NOTIFY_URL",
    "SEG_KILL_RESET",
    "COPYHL_WEBHOOK_TOKEN",
    "COPY_HL_WEBHOOK_URL",
    "GITHUB_TOKEN",
)


def _error_publico(exc):
    """Clase y mensaje, sin URLs ni secretos del entorno."""
    text = str(exc).replace("\n", " ")
    for name in _SECRET_ENV:
        raw = os.environ.get(name) or ""
        if len(raw) >= 6 and raw in text:
            text = text.replace(raw, "***")
    text = re.sub(r"https?://\S+", "", text)
    text = re.sub(r"\s+", " ", text).strip()[:180]
    if text:
        return f"{exc.__class__.__name__}: {text}"
    return exc.__class__.__name__


def _cache_path():
    base = (os.environ.get("SEG_LIVE_BASE") or "").strip()
    if base:
        return Path(base) / "market.json"
    return BASE / "market.json"


def _rows_to_df(rows):
    df = pd.DataFrame(rows, columns=["t", "o", "h", "l", "c", "v"])
    df["ts"] = pd.to_datetime(df.t, unit="ms", utc=True)
    return df.sort_values("t").set_index("ts")[["o", "h", "l", "c", "v"]]


def _df_to_rows(df):
    if df is None or not len(df):
        return []
    out = []
    for ts, row in df.iterrows():
        out.append([
            int(pd.Timestamp(ts).timestamp() * 1000),
            float(row.o), float(row.h), float(row.l), float(row.c), float(row.v),
        ])
    return out


def build_market(now, cache=None, persist=None, skip=None):
    now_ts = pd.Timestamp(now)
    if now_ts.tzinfo is None:
        now_ts = now_ts.tz_localize("UTC")
    start_ms = int((START - pd.Timedelta(hours=WARMUP_HOURS)).timestamp() * 1000)
    end_ms = int(now_ts.timestamp() * 1000)
    fund_full = int((START - pd.Timedelta(days=45)).timestamp() * 1000)
    now_ms = end_ms
    need = needed_tfs()
    need_fund = "MID_FUND_SHORT" in {row[0] for row in PILOT}
    store = cache if cache is not None else read_cache(_cache_path())
    if store is None:
        store = empty_cache()
    if persist is None:
        persist = bool((os.environ.get("SEG_LIVE_BASE") or "").strip())

    every = 10
    raw_every = (os.environ.get("SEG_MARKET_FLUSH_EVERY") or "").strip()
    if raw_every.isdigit() and int(raw_every) >= 1:
        every = int(raw_every)
    since_flush = {"n": 0}

    def _flush(force=False):
        """Escritura atómica cada N monedas, al final y si la pasada se corta."""
        if not persist:
            return
        if not force and since_flush["n"] < every:
            return
        try:
            write_cache(_cache_path(), store)
            since_flush["n"] = 0
        except OSError:
            errors.append("no se pudo guardar la caché de velas")

    frames = {}
    forming = {}
    errors = []
    failed = []
    skipped = {c for c in (skip or []) if c}
    try:
        for seg, tfs in need.items():
            for coin in SEGMENTS[seg]:
                if coin in skipped:
                    continue
                try:
                    cached = coin_rows(store, coin, "1h")
                    fetch_ms, incremental = plan_start(
                        cached, start_ms,
                        width=CANDLE_WIDTH, max_hole_ms=MAX_CANDLE_HOLE_MS,
                        overlap_ms=OVERLAP_HOURS * 3_600_000,
                    )
                    raw = hl.candles(coin, "1h", fetch_ms, end_ms + 3_600_000, now_ms=now_ms)
                    fresh = _df_to_rows(raw)
                    rows = merge_rows(cached, fresh, CANDLE_WIDTH) if incremental else fresh
                    closed_rows = drop_open_rows(rows, now_ms)
                    if not series_ok(closed_rows, CANDLE_WIDTH, MAX_CANDLE_HOLE_MS):
                        raw = hl.candles(coin, "1h", start_ms, end_ms + 3_600_000, now_ms=now_ms)
                        rows = _df_to_rows(raw)
                        closed_rows = drop_open_rows(rows, now_ms)
                    if (
                        not closed_rows
                        or not has_close_at_floor(closed_rows, now_ms)
                        or not series_ok(closed_rows, CANDLE_WIDTH, MAX_CANDLE_HOLE_MS)
                    ):
                        errors.append(f"{coin}: sin la vela que acaba de cerrar")
                        failed.append(coin)
                        continue
                    # split_closed ve la vela en formación: de ahí sale la apertura.
                    closed, open_px = hl.split_closed(_rows_to_df(rows), now_ts, "1h")
                    if closed is None or len(closed) < 1500:
                        errors.append(f"{coin}: sin velas suficientes")
                        failed.append(coin)
                        continue
                    closed = closed.copy()
                    closed["qv"] = closed.v * closed.c
                    put_coin(store, coin, candles=closed_rows)
                    fund = None
                    if need_fund and seg == "midcaps":
                        try:
                            cached_fund = coin_rows(store, coin, "fund")
                            fund_ms, fund_inc = plan_start(
                                cached_fund, fund_full,
                                width=FUND_WIDTH, max_hole_ms=MAX_FUND_HOLE_MS,
                                overlap_ms=FUND_OVERLAP_HOURS * 3_600_000,
                            )
                            got = hl.funding_rows(coin, fund_ms, end_ms)
                            fund_rows = merge_rows(cached_fund, got, FUND_WIDTH) if fund_inc else got
                            put_coin(store, coin, fund=fund_rows)
                            fund = hl.funding_frame(fund_rows)
                        except Exception:
                            errors.append(f"{coin}: sin funding")
                            failed.append(coin)
                            continue
                    frames[coin] = {}
                    for tf in tfs:
                        frames[coin][tf] = frame(closed, tf, fund if tf == "4h" or seg == "midcaps" else None)
                    if open_px is not None:
                        forming[coin] = open_px
                    since_flush["n"] += 1
                    _flush()
                except Exception as exc:
                    errors.append(f"{coin}: {_error_publico(exc)}")
                    failed.append(coin)
    finally:
        _flush(force=True)
    return frames, forming, errors, failed


def minute_windows(state, now):
    """Ventana de 2 minutos desde la apertura prevista, solo para entradas maker aún pendientes."""
    windows = {}
    now_ts = pd.Timestamp(now)
    if now_ts.tzinfo is None:
        now_ts = now_ts.tz_localize("UTC")
    for pos in state.get("positions") or []:
        if pos.get("fill_status") != "pendiente":
            continue
        try:
            start = pd.Timestamp(maker_start(pos))
            if start.tzinfo is None:
                start = start.tz_localize("UTC")
            start_ms = int(start.timestamp() * 1000)
            end_ms = start_ms + 3 * 60_000
            if end_ms > int(now_ts.timestamp() * 1000):
                continue
            df = hl.candles(pos["coin"], "1m", start_ms, end_ms)
            if df is None or not len(df):
                continue
            df = df[(df.index >= start) & (df.index < start + pd.Timedelta(minutes=2))]
            windows[pos["event_id"]] = [(float(r.o), float(r.h), float(r.l), float(r.c)) for r in df.itertuples()]
        except Exception:
            continue
    return windows


def load_guard_closes():
    """Cierres que el vigilante ya pidió, para no mandar otro."""
    path = Path(os.environ.get("SEG_GUARD_BASE") or (ROOT / "seg_guard_state")) / "state.json"
    if not path.exists():
        try:
            import subprocess
            shown = subprocess.run(
                ["git", "show", "origin/detector-state:seg_guard/state.json"],
                cwd=ROOT, capture_output=True, timeout=30,
            )
        except (OSError, subprocess.TimeoutExpired):
            return []
        if shown.returncode != 0 or not shown.stdout:
            return []
        try:
            data = json.loads(shown.stdout.decode("utf-8"))
        except json.JSONDecodeError:
            return []
    else:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
    closes = data.get("closes") if isinstance(data, dict) else None
    return closes if isinstance(closes, list) else []


def load_wallet(sleep=None):
    """Posiciones reales y el mark. None si la API no responde: no se inventa un plano.

    Va antes de las velas. Si Hyperliquid responde 429, reintenta a los 2, 5 y
    10 s, y nunca antes de lo que pida Retry-After.
    """
    from seg_guard.levels import DEFAULT_WALLET
    sleeper = sleep or time.sleep
    wallet = (os.environ.get("SEG_WALLET") or DEFAULT_WALLET).strip()
    last = None
    for attempt in range(4):
        try:
            return read_account(wallet)
        except Exception as exc:
            last = exc
            if attempt >= 3:
                break
            wait = retry_delay(attempt, getattr(exc, "retry_after", None))
            sleeper(wait)
    print(f"no se pudo leer la wallet: {public_api_error(last)}; no se abren entradas vivas")
    return None, {}


def prepare_pass(now, state, skip=None):
    """La wallet se lee antes de bajar velas, para que el peso no la tumbe."""
    wallet, marks = load_wallet()
    frames, forming, errors, failed = build_market(now, skip=skip)
    pending = any(p.get("fill_status") == "pendiente" for p in (state or {}).get("positions") or [])
    windows = minute_windows(state, now) if pending else {}
    return {
        "wallet": wallet,
        "marks": marks,
        "frames": frames,
        "forming": forming,
        "errors": errors,
        "failed": failed,
        "windows": windows,
    }


def alert_guard(event):
    """Mismo webhook y la misma envoltura que el vigilante. No imprime la URL ni códigos."""
    from seg_guard.watch import post_alert
    body = {
        "source": "seg_guard",
        "type": event.get("type"),
        "strategy": event.get("strategy"),
        "coin": event.get("coin"),
        "side": event.get("side"),
        "signal_time": event.get("signal_time"),
        "hour": event.get("hour"),
        "reason": event.get("reason"),
        "delay_s": event.get("delay_s"),
        "dry_run": bool(event.get("dry_run")),
        "at": event.get("at"),
    }
    coins = [c for c in (event.get("coins") or []) if c]
    if coins:
        body["coins"] = coins
    if event.get("strategy"):
        body["strategy"] = event.get("strategy")
    if event.get("side"):
        body["side"] = event.get("side")
    if event.get("priority"):
        body["priority"] = event.get("priority")
    if event.get("size") is not None:
        body["size"] = event.get("size")
    status = post_alert(body)
    label = event.get("strategy") or event.get("hour") or ""
    coin = event.get("coin") or ",".join(coins)
    print(f"alerta {event.get('type')} {label} {coin} {status}")


def _meta_known(live):
    """Un universo vacío, o sin la mayoría de las monedas del piloto, no es fiable."""
    if not isinstance(live, dict) or not live:
        return False
    known = all_coins()
    if not known:
        return False
    found = sum(1 for coin in known if coin in live)
    return found > len(known) // 2


def load_sz():
    """Decimales y monedas delistadas. Una sola llamada a `meta` (peso 20).

    Si la API no responde, o el universo viene vacío o incompleto, los
    decimales guardados siguen valiendo y no se toca el aviso de delistado:
    no se reinicia ni se dispara en falso.
    """
    base = json.loads(SZ_PATH.read_text(encoding="utf-8")) if SZ_PATH.exists() else {}
    try:
        live = hl.meta_map()
    except Exception:
        live = None
    if not _meta_known(live):
        print("meta de Hyperliquid no disponible; se usan los decimales guardados")
        return base, None
    delisted = []
    for name, row in live.items():
        base[name] = {
            "szDecimals": row.get("szDecimals", base.get(name, {}).get("szDecimals", 0)),
            "maxLeverage": row.get("maxLeverage", base.get(name, {}).get("maxLeverage", 1)),
        }
        if row.get("isDelisted"):
            delisted.append(name)
    return base, delisted


def _persist(state, result, cfg, dry, paused):
    fills = (result or {}).get("fills") or []
    logs = (result or {}).get("logs") or []
    save_outputs(state, fills, logs, (result or {}).get("notices"))
    if not result:
        return
    risk = float(cfg.get("capital_usd") or 0) * float(cfg.get("risk_pct") or 0)
    if "risk_usd" in cfg:
        risk = float(cfg["risk_usd"])
    realized = float(state.get("realized_usd") or 0)
    peak = float(state.get("peak_usd") or 0)
    summary = {
        "source": "seg_v1",
        "dry_run": dry,
        "paused": paused,
        "kill": bool(state.get("kill_latched")),
        "kill_reason": state.get("kill_reason") or "",
        "open": len(state.get("positions") or []),
        "payloads": len(result.get("payloads") or []),
        "dd_pico_r": round((realized - peak) / risk, 4) if risk else 0,
        "dd_pico_usd": round(realized - peak, 4),
    }
    text = json.dumps(summary, ensure_ascii=False, indent=1) + "\n"
    assert_clean(text, "el resumen")
    (BASE / "summary.json").write_text(text, encoding="utf-8")


def call_and_persist(fn, persist):
    """Ejecuta `fn` y guarda aunque falle después de un POST. La excepción se relanza."""
    result = None
    error = None
    try:
        result = fn()
    except Exception as exc:
        error = exc
    try:
        persist(result)
    except Exception as exc:
        if error is None:
            error = exc
    if error is not None:
        raise error
    return result


def main():
    dry = dry_run_enabled()
    paused = _truthy("SEG_PAUSED", False)
    if not dry and not webhook_url():
        print("SEG_DRY_RUN está en vivo pero falta WT_WEBHOOK_URL. Se queda en ensayo.")
        dry = True
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    now = parse_now()
    print(f"piloto seg_v1 {now.strftime('%Y-%m-%d %H:%M')} UTC dry_run={'sí' if dry else 'no'}")
    codes = load_codes()
    for line in pair_checklist(codes, all_coins(), cfg.get("pair_codes")):
        print(line)
    state = load_state()
    from seg_live.state_io import migrate_state
    migrate_state(state)
    sz, delisted = load_sz()
    prepared = prepare_pass(now, state, skip=delisted or ())
    frames = prepared["frames"]
    forming = prepared["forming"]
    errors = prepared["errors"]
    windows = prepared["windows"]
    wallet = prepared["wallet"]
    marks = prepared["marks"]
    failed = prepared["failed"]
    for err in errors:
        print(err)

    def work():
        result = run_once(
            frames=frames,
            forming=forming,
            now=now,
            state=state,
            config=cfg,
            codes=codes,
            sz=sz,
            delisted=delisted,
            dry_run=dry,
            paused=paused,
            kill_reset=os.environ.get("SEG_KILL_RESET") or "",
            minute_windows=windows,
            sender=None if dry else post_webhook,
            guard_closes=load_guard_closes(),
            wallet=wallet,
            wallet_known=True,
            marks=marks,
            alerter=alert_guard,
            failed_coins=failed,
        )
        for line in result["logs"]:
            print(line)
        return result

    try:
        call_and_persist(work, lambda result: _persist(state, result, cfg, dry, paused))
    except Exception as exc:
        print(f"piloto detenido: {_error_publico(exc)}")
        return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"piloto detenido: {_error_publico(exc)}")
        sys.exit(1)
