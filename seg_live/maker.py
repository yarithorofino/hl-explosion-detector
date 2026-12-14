"""¿Un límite post-only al precio de la señal se llena en la ventana de persecución?

WunderTrading, con best_bid_ask_limit, deja la orden en el mejor bid (largo) o ask (corto)
y la recoloca cada 40 segundos, como máximo `attempts` veces, sin alejarse más de `chase`
del primer precio. Aquí el primer precio es el cierre de la vela de señal.

Si el precio se va más allá de esa distancia antes de tocar el límite, la orden se cancela:
no cuenta como fill aunque el precio vuelva después.
"""


def chase_fill(side, signal_px, bars, chase):
    """`bars` es una lista de (open, high, low, close) en orden, dentro de la ventana.

    Devuelve (filled, fill_price). fill_price es el límite que llegó a tocarse.
    """
    if signal_px <= 0 or chase < 0:
        return False, None
    limit = float(signal_px)
    cap = signal_px * (1 + chase) if side == 1 else signal_px * (1 - chase)
    for o, h, l, c in bars:
        o, h, l, c = float(o), float(h), float(l), float(c)
        if side == 1:
            # Ya estamos por encima del máximo que aceptamos perseguir, y el mínimo
            # de esta vela no vuelve al límite: la persecución se cancela.
            if o > cap and l > cap:
                return False, None
            if l <= limit:
                return True, limit
            # El mercado se aleja hacia arriba. El siguiente intento sube el límite,
            # sin pasar del tope. Si esta misma vela ya negoció ese precio, cuenta.
            if o > limit:
                limit = min(cap, o)
            if l <= limit:
                return True, limit
        else:
            if o < cap and h < cap:
                return False, None
            if h >= limit:
                return True, limit
            if o < limit:
                limit = max(cap, o)
            if h >= limit:
                return True, limit
    return False, None


def fallback_price(bars):
    """Precio de un mercado al agotar los intentos: cierre de la última vela de la ventana."""
    if not bars:
        return None
    return float(bars[-1][3])
