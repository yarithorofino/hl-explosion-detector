"""Tamaño: USDC por R, tope de apalancamiento y decimales de Hyperliquid."""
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


def isolated_leverage(stop_frac, coin_max_leverage, leverage_cap):
    """Apalancamiento aislado para que la liquidación quede más allá de 1,5 veces el stop.

    mmr = 1 / (2 × maxLeverage de la moneda). None si ni a 1x se consigue:
    en ese caso no se abre, porque el exchange liquidaría antes que el stop.
    """
    stop_frac = abs(float(stop_frac))
    cap = float(leverage_cap)
    coin_max = float(coin_max_leverage) if coin_max_leverage else cap
    if stop_frac <= 0 or cap < 1 or coin_max <= 0:
        return None
    mmr = 1.0 / (2.0 * coin_max)
    denom = 1.5 * stop_frac + mmr
    if denom <= 0:
        return None
    raw = math.floor(1.0 / denom + 1e-12)
    ceiling = min(int(math.floor(cap)), int(math.floor(coin_max)))
    if ceiling < 1:
        return None
    lev = max(1, min(ceiling, raw if raw >= 1 else 1))
    # El floor ya busca 1,5 veces el stop. Si ni así la liquidación lo supera, no se abre.
    if (1.0 / lev) - mmr + 1e-9 < 1.5 * stop_frac:
        return None
    return lev
