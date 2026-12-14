"""Tamaño: 4,5 USDC por R, tope de apalancamiento y decimales de Hyperliquid."""
import math


def round_size(size, decimals):
    """Redondea hacia abajo al número de decimales que acepta el perp."""
    decimals = int(decimals)
    if decimals < 0:
        raise ValueError("decimales negativos")
    q = 10 ** decimals
    return math.floor(float(size) * q + 1e-9) / q


def size_position(entry, stop, *, risk_usd, capital_usd, max_leverage, sz_decimals, min_notional, coin_max_leverage=None):
    """Devuelve (detalle, motivo). motivo está en español cuando no se puede abrir."""
    entry = float(entry)
    stop = float(stop)
    dist = abs(entry - stop)
    if entry <= 0 or dist <= 0:
        return None, "distancia de stop nula"
    raw = float(risk_usd) / dist
    lev_cap = float(max_leverage)
    if coin_max_leverage is not None:
        lev_cap = min(lev_cap, float(coin_max_leverage))
    if lev_cap <= 0:
        return None, "apalancamiento máximo nulo"
    max_notional = lev_cap * float(capital_usd)
    capped = raw * entry > max_notional + 1e-9
    if capped:
        raw = max_notional / entry
    size = round_size(raw, sz_decimals)
    if size <= 0:
        return None, "el tamaño redondea a cero"
    notional = size * entry
    if notional + 1e-9 < float(min_notional):
        return None, "nocional por debajo del mínimo"
    leverage = notional / float(capital_usd)
    return {
        "size": size,
        "notional": notional,
        "leverage": leverage,
        "risk_usd": size * dist,
        "capped": capped,
        "leverage_cap": lev_cap,
    }, None
