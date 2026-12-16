"""Tope de peso de la API pública de Hyperliquid.

El límite por IP es 1200 por minuto. candleSnapshot pesa 20 más un punto
por cada 60 velas devueltas. Las descargas de velas se quedan en el 60 %
para que la lectura de la wallet quepa en el mismo minuto.
"""
import time
import urllib.error
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

WEIGHT_PER_MINUTE = 1200
CANDLE_SHARE = 0.6
CANDLE_BUDGET = int(WEIGHT_PER_MINUTE * CANDLE_SHARE)  # 720
PAGE_CANDLES = 3000
HOUR_MS = 3_600_000


def candle_weight(n_candles):
    """20 + un punto por cada grupo de 60 velas, también el incompleto."""
    n = max(0, int(n_candles))
    return 20 + (n + 59) // 60


def endpoint_name(body):
    """Solo el tipo de la petición. Sin URL, sin cuerpo y sin la wallet."""
    kind = ""
    if isinstance(body, dict):
        kind = str(body.get("type") or "")
    kind = "".join(ch for ch in kind if ch.isalnum())[:40]
    return kind or "info"


def parse_retry_after(value, now=None):
    """Segundos de Retry-After. None si el valor no se entiende."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return max(0.0, float(text))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    base = now or datetime.now(timezone.utc)
    if base.tzinfo is None:
        base = base.replace(tzinfo=timezone.utc)
    return max(0.0, (when - base).total_seconds())


class InfoError(RuntimeError):
    """Fallo de la API pública: código y tipo, nada más."""

    def __init__(self, status, endpoint, retry_after=None):
        self.status = int(status) if status is not None else None
        self.endpoint = endpoint_name({"type": endpoint})
        self.retry_after = parse_retry_after(retry_after)
        super().__init__(f"HTTP {self.status} {self.endpoint}")


def public_api_error(exc):
    """Texto de log: HTTP y tipo, o el nombre de la clase. Sin URL ni cuerpo."""
    status = getattr(exc, "status", None)
    endpoint = getattr(exc, "endpoint", None)
    if status and endpoint:
        return f"HTTP {int(status)} {endpoint_name({'type': endpoint})}"
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTP {exc.code} info"
    return exc.__class__.__name__


class Pace:
    """Espera lo justo para no pasar el peso permitido en una ventana."""

    def __init__(self, limit=CANDLE_BUDGET, window=60.0, sleep=None, clock=None):
        self.limit = int(limit)
        self.window = float(window)
        self.sleep = sleep or time.sleep
        self.clock = clock or time.monotonic
        self.events = []
        self.grants = []

    def acquire(self, weight):
        weight = max(1, int(weight))
        if weight > self.limit:
            raise ValueError(f"peso {weight} por encima del tope {self.limit}")
        while True:
            now = self.clock()
            self.events = [(t, w) for t, w in self.events if now - t < self.window]
            used = sum(w for _, w in self.events)
            if used + weight <= self.limit:
                self.events.append((now, weight))
                self.grants.append((now, weight))
                return now
            oldest = min(t for t, _ in self.events)
            wait = self.window - (now - oldest)
            if wait <= 0:
                self.events = [(t, w) for t, w in self.events if t != oldest]
                continue
            self.sleep(wait)


def candle_page_weights(start_ms, end_ms, step_ms=HOUR_MS, page=PAGE_CANDLES):
    """Peso de cada página que pediría candles() entre esos dos instantes."""
    weights = []
    t = int(start_ms)
    end_ms = int(end_ms)
    pages = 0
    while t < end_ms and pages < 80:
        end = min(end_ms, t + page * step_ms)
        n = min(page, max(0, int((end - t) / step_ms)))
        weights.append(candle_weight(n))
        t = end
        pages += 1
    return weights


def pass_elapsed(weights, limit=CANDLE_BUDGET, window=60.0):
    """Segundos que el limitador haría esperar esa lista de pesos. Sin red."""
    clock = {"t": 0.0}

    def now():
        return clock["t"]

    def sleep(seconds):
        clock["t"] += float(seconds)

    pace = Pace(limit=limit, window=window, sleep=sleep, clock=now)
    for weight in weights:
        pace.acquire(weight)
    return clock["t"], pace


PACE = Pace()


def retry_delay(attempt, retry_after=None):
    """Backoff de un 429: 2, 5, 10… y nunca menos que Retry-After."""
    schedule = (2.0, 5.0, 10.0, 20.0, 40.0, 60.0)
    delay = schedule[min(max(0, int(attempt)), len(schedule) - 1)]
    if retry_after:
        delay = max(delay, float(retry_after))
    return delay
