"""Velas y metadatos públicos de Hyperliquid. Sin claves."""
import json
import time
import urllib.error
import urllib.request

import pandas as pd

from seg_live.http import json_request
from seg_live.pace import PACE, InfoError, candle_weight, endpoint_name, retry_delay

API = "https://api.hyperliquid.xyz/info"
_STEP_MS = {"1m": 60_000, "1h": 3_600_000, "5m": 300_000}


def _requested_candles(body):
    """Velas que pediría candleSnapshot. None si la petición no es de velas."""
    if not isinstance(body, dict) or body.get("type") != "candleSnapshot":
        return None
    req = body.get("req") or {}
    step = _STEP_MS.get(req.get("interval") or "1h")
    start = req.get("startTime")
    end = req.get("endTime")
    if step is None or start is None or end is None:
        return 60
    n = max(0, int((int(end) - int(start)) / step))
    return min(3000, n)


def post(body, attempts=6):
    data = json.dumps(body).encode()
    endpoint = endpoint_name(body)
    last = None
    for i in range(attempts):
        n = _requested_candles(body)
        if n is not None:
            PACE.acquire(candle_weight(n))
        try:
            req = json_request(API, data)
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.load(resp)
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
        }
    return out


def candles(coin, interval, start_ms, end_ms):
    """Página en tramos cortos. La API, si el tramo pasa de ~5000 velas, se queda con el final."""
    step = {"1m": 60_000, "1h": 3_600_000, "5m": 300_000}[interval]
    span = 3000 * step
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
            nxt = int(part[-1]["t"]) + step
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


def funding_8h(coin, start_ms, end_ms):
    """Suma el funding en tramos de 8 h, estampado en la hora de liquidación."""
    out = []
    t = int(start_ms)
    while t < end_ms:
        part = post({"type": "fundingHistory", "coin": coin, "startTime": t, "endTime": int(end_ms)}) or []
        if not part:
            break
        out.extend(part)
        nxt = int(part[-1]["time"]) + 1
        if nxt <= t:
            break
        t = nxt
        if len(part) < 500:
            break
    if not out:
        return None
    f = pd.DataFrame(out)
    f["ts"] = pd.to_datetime(f.time, unit="ms", utc=True).dt.floor("h")
    f["fr"] = f.fundingRate.astype(float)
    f["b"] = f.ts.dt.floor("8h") + pd.Timedelta(hours=8)
    return f.groupby("b").fr.sum()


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
