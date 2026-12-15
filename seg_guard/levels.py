"""Nivel de stop que vigila WunderTrading, no el del paper.

El aviso manda `stopLoss.priceDeviation` como fracción de la entrada prevista.
WunderTrading la aplica a la entrada real (entryPx). El trailing de X3 va igual:
la activación y la distancia son fracciones de esa entrada, no un ATR absoluto.
"""
from seg_live.payloads import MIN_TRAIL, _clip, deviations
from seg_live.spec import EXITS

# 0,10% más allá del nivel. El mark se mueve unos pocos puntos básicos sin haber
# roto el stop; 0,10% queda por encima de ese ruido y muy por debajo de un stop
# de 1,5–2,5 ATR. Además la posición tiene que seguir así 60 s.
SL_MARGIN = 0.001
BREACH_SECONDS = 60
# Si el cierre no aplana la posición, se avisa una vez.
STILL_OPEN_SECONDS = 120
# La pasada horaria tarda en empujar detector-state. Una posición nueva no es huérfana al momento.
ORPHAN_GRACE_SECONDS = 600
API_DOWN_SECONDS = 180
# Mark a menos de un 5% de la liquidación.
LIQ_FRACTION = 0.05
POLL_SECONDS = 30
STATE_REFRESH_SECONDS = 180
DEFAULT_WALLET = "0x9Cb0dBA8502a08085eae4D65B19d165190AeCDEA"


def initial_stop(side, planned_entry, planned_stop, actual_entry):
    """Stop inicial de WT: la misma fracción redondeada, aplicada a entryPx."""
    frac, _tp, _notes = deviations(int(side), float(planned_entry), float(planned_stop), None)
    frac = round(frac, 6)
    entry = float(actual_entry)
    if int(side) == 1:
        return entry * (1 - frac), frac
    return entry * (1 + frac), frac


def trail_fractions(side, planned_entry, atr, exit_rule):
    """Activación y distancia del trailing, o None si el preset no lleva trailing."""
    _ksl, _tpx, trl, _maxb = EXITS[exit_rule]
    if trl <= 0 or not atr or not planned_entry:
        return None
    ksl = EXITS[exit_rule][0]
    act = (trl - ksl) * float(atr) / float(planned_entry)
    exe = trl * float(atr) / float(planned_entry)
    if int(side) == 1:
        act_c = _clip(act, MIN_TRAIL, 10)
        exe_c = _clip(exe, MIN_TRAIL, 0.999)
    else:
        act_c = _clip(act, MIN_TRAIL, 0.999)
        exe_c = _clip(exe, MIN_TRAIL, 10)
    return round(act_c, 6), round(exe_c, 6)


def effective_stop(side, entry_px, initial, fractions, extreme):
    """El stop efectivo es el más ceñido entre el inicial y el trailing ya activado.

    La distancia del trailing es `execute * entryPx` (fracción de la entrada real).
    `extreme` es el mejor mark visto: el más alto en largo, el más bajo en corto.
    Si aún no hubo excursión favorable, extreme puede ser la propia entrada.
    """
    if not fractions or extreme is None:
        return float(initial), "inicial"
    activation, execute = fractions
    entry = float(entry_px)
    side = int(side)
    if side == 1:
        if float(extreme) - entry < activation * entry:
            return float(initial), "inicial"
        trail = float(extreme) - execute * entry
        if trail > initial:
            return trail, "trailing"
        return float(initial), "inicial"
    if entry - float(extreme) < activation * entry:
        return float(initial), "inicial"
    trail = float(extreme) + execute * entry
    if trail < initial:
        return trail, "trailing"
    return float(initial), "inicial"


def update_extreme(side, entry_px, previous, mark):
    """El extremo solo mejora. Arranca en la entrada para no usar un precio de antes."""
    side = int(side)
    mark = float(mark)
    base = float(entry_px if previous is None else previous)
    if side == 1:
        return max(base, mark)
    return min(base, mark)


def breached(side, mark, stop, margin=SL_MARGIN):
    """True si el mark ha pasado el stop por el margen."""
    mark = float(mark)
    stop = float(stop)
    if int(side) == 1:
        return mark <= stop * (1 - margin)
    return mark >= stop * (1 + margin)


def near_liquidation(mark, liquidation_px, fraction=LIQ_FRACTION):
    if liquidation_px is None or not mark:
        return False
    return abs(float(mark) - float(liquidation_px)) / float(mark) <= fraction
