"""URL del webhook. Una sola basta para varios bots con la misma fuente.

WunderTrading publica el webhook en `/bot/{signalSource}`. Con fuente `other`
(o `trading_view`) la URL es común y el campo `code` elige el bot y la moneda.
Cuatro bots por el límite de 10 pares no exigen cuatro URL. Si el cabinet
enseñara una URL distinta por bot, `WT_WEBHOOK_URLS` es un JSON opcional
`{"BTC": "https://...", "*": "https://..."}`.
"""
import json
import os


def webhook_url(coin=None):
    raw = (os.environ.get("WT_WEBHOOK_URLS") or "").strip()
    if raw:
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            data = None
        if isinstance(data, dict):
            if coin and data.get(coin):
                return str(data[coin]).strip()
            if data.get("*"):
                return str(data["*"]).strip()
    return (os.environ.get("WT_WEBHOOK_URL") or "").strip()
