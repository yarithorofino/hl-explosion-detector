"""Velas y metadatos públicos de Hyperliquid. Sin claves."""
import json
import time
import urllib.error
import urllib.request

import pandas as pd

from seg_live.http import json_request
from seg_live.pace import PACE, InfoError, endpoint_name, info_weight, retry_delay

API = "https://api.hyperliquid.xyz/info"
_STEP_MS = {"1m": 60_000, "1h": 3_600_000, "5m": 300_000}


def _estimate_items(body):
    """Elementos que se esperan, para reservar el peso antes de llamar."""
    if not isinstance(body, dict):
        return 0
    kind = body.get("type")
    if kind == "candleSnapshot":
        req = body.get("req") or {}
        step = _STEP_MS.get(req.get("interval") or "1h")
        start = req.get("startTime")
        end = req.get("endTime")
        if step is None or start is None or end is None:
            return 60
        n = max(0, int((int(end) - int(start)) / step))
        return min(3000, n)
    if kind == "fundingHistory":
        start = body.get("startTime")
        end = body.get("endTime")
        if start is None or end is None:
            return 500
        hours = max(0, int((int(end) - int(start)) / 3_600_000))
        return min(500, max(hours, 1))
    return 0


def _returned_items(kind, payload):
    if kind == "candleSnapshot" and isinstance(payload, list):
        return len(payload)
    if kind == "fundingHistory" and isinstance(payload, list):
        return len(payload)
    return 0


def post(body, attempts=6):
    data = json.dumps(body).encode()
    endpoint = endpoint_name(body)
    last = None
    for i in range(attempts):
        reserved = info_weight(endpoint, _estimate_items(body))
        PACE.acquire(reserved)
        try:
            req = json_request(API, data)
            with urllib.request.urlopen(req, timeout=30) as resp:
                payload = json.load(resp)
            extra = info_weight(endpoint, _returned_items(endpoint, payload)) - reserved
            if extra > 0:
                PACE.acquire(extra)
            return payload
        except urllib.error.HTTPError as exc:
            retry = None
            headers = getattr(exc, "headers", None)
            if headers is not None:
                try:
                    retry = headers.get("Retry-After")
                except Exception:
                    retry = None
            last = InfoError(exc.code, endpoint, retry)
            delay = retry_delay(i, last.retry_after) if last.status == 429 else 1.2 + i
            time.sleep(delay)
        except Exception as exc:
            last = exc
            time.sleep(1.2 + i)
    if isinstance(last, InfoError):
        raise last
    raise RuntimeError(f"Hyperliquid no respondió: {type(last).__name__}")


def meta_map():
    raw = post({"type": "meta"})
    out = {}
    for asset in raw.get("universe") or []:
        name = asset.get("name")
        if not name:
            continue
        out[name] = {
            "szDecimals": int(asset.get("szDecimals", 0)),
            "maxLeverage": int(asset.get("maxLeverage", 1)),
            "isDelisted": bool(asset.get("isDelisted")),
        }
    return out


def candles(coin, interval, start_ms, end_ms, now_ms=None):
    """Página en tramos cortos. La API, si el tramo pasa de ~5000 velas, se queda con el final.

    Si ya llegó la vela de la hora en curso (t >= floor(now)), no pide la
    página siguiente: esa salía vacía y costaba 20 por moneda.
    """
    step = {"1m": 60_000, "1h": 3_600_000, "5m": 300_000}[interval]
    span = 3000 * step
    floor_ms = None
    if now_ms is not None:
        floor_ms = (int(now_ms) // step) * step
    rows = []
    t = int(start_ms)
    pages = 0
    while t < end_ms and pages < 80:
        end = min(int(end_ms), t + span)
        part = post({
            "type": "candleSnapshot",
            "req": {"coin": coin, "interval": interval, "startTime": t, "endTime": end},
        }) or []
        pages += 1
        if part:
            rows.extend(part)
            last_t = int(part[-1]["t"])
            if floor_ms is not None and last_t >= floor_ms:
                break
            nxt = last_t + step
            t = nxt if nxt > t else end
        else:
            t = end
    if not rows:
        return None
    df = pd.DataFrame(rows).drop_duplicates("t")
    df["ts"] = pd.to_datetime(df.t, unit="ms", utc=True)
    for col in "ohlcv":
        df[col] = df[col].astype(float)
    return df.sort_values("t").set_index("ts")[["o", "h", "l", "c", "v"]]


def funding_rows(coin, start_ms, end_ms):
    """Pares (ms, tasa). La API pagina de 500 en 500."""
    out = []
    t = int(start_ms)
    while t < end_ms:
        part = post({"type": "fundingHistory", "coin": coin, "startTime": t, "endTime": int(end_ms)}) or []
        if not part:
            break
        for row in part:
            try:
                out.append([int(row["time"]), float(row["fundingRate"])])
            except (KeyError, TypeError, ValueError):
                continue
        nxt = int(part[-1]["time"]) + 1
        if nxt <= t:
            break
        t = nxt
        if len(part) < 500:
            break
    return out


def funding_frame(rows):
    """Suma el funding en tramos de 8 h, estampado en la hora de liquidación."""
    if not rows:
        return None
    f = pd.DataFrame(rows, columns=["time", "fundingRate"])
    f["ts"] = pd.to_datetime(f.time, unit="ms", utc=True).dt.floor("h")
    f["fr"] = f.fundingRate.astype(float)
    f["b"] = f.ts.dt.floor("8h") + pd.Timedelta(hours=8)
    return f.groupby("b").fr.sum()


def funding_8h(coin, start_ms, end_ms):
    return funding_frame(funding_rows(coin, start_ms, end_ms))


def split_closed(df, now, interval):
    """Separa la vela que aún se está formando. El paper solo usa las cerradas."""
    if df is None or not len(df):
        return None, None
    delta = pd.Timedelta(hours=1) if interval == "1h" else pd.Timedelta(minutes=1)
    closed_mask = df.index + delta <= now
    closed = df.loc[closed_mask]
    forming = df.loc[~closed_mask]
    open_px = None
    if len(forming):
        row = forming.iloc[0]
        open_px = (forming.index[0], float(row.o))
    if not len(closed):
        return None, open_px
    out = closed.copy()
    out["qv"] = out.v * out.c
    return out, open_px
