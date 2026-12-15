"""Cuerpos advanced_json para el webhook del Signal Bot.

Los nombres siguen el cuerpo de alerta (orderType, orderTypeSettings, takeProfits,
stopLoss como objeto, trailingStop) y el esquema del bot de WunderTrading.
Un bot de varios pares no acepta precio absoluto de stop: se manda la fracción.
"""
import json

# La guía de alertas exige al menos 0,1% en el stop y en el TP de un bot multipar.
MIN_DEVIATION = 0.001
# El trailing admite 0,01%.
MIN_TRAIL = 0.0001


def _clip(frac, lo, hi):
    return max(lo, min(hi, frac))


def deviations(side, entry, stop, tp):
    """Fracciones respecto a la entrada prevista. None si el preset no lleva TP."""
    entry = float(entry)
    stop_frac = abs(float(entry) - float(stop)) / entry
    tp_frac = None if tp is None else abs(float(tp) - entry) / entry
    notes = []
    # Largo: el stop no puede ser una fracción >= 1. Corto: el TP no puede ser >= 1.
    if side == 1:
        stop_lo, stop_hi = MIN_DEVIATION, 0.999
        tp_lo, tp_hi = MIN_DEVIATION, None
    else:
        stop_lo, stop_hi = MIN_DEVIATION, None
        tp_lo, tp_hi = MIN_DEVIATION, 0.999
    clipped_stop = stop_frac
    if stop_frac < stop_lo:
        clipped_stop = stop_lo
        notes.append("stop ampliado al mínimo del webhook (0,1%)")
    if stop_hi is not None and stop_frac > stop_hi:
        clipped_stop = stop_hi
        notes.append("stop recortado al máximo del webhook")
    clipped_tp = None
    if tp_frac is not None:
        clipped_tp = tp_frac
        if tp_frac < tp_lo:
            clipped_tp = tp_lo
            notes.append("tp ampliado al mínimo del webhook (0,1%)")
        if tp_hi is not None and tp_frac > tp_hi:
            clipped_tp = tp_hi
            notes.append("tp recortado al máximo del webhook")
    return clipped_stop, clipped_tp, notes


def entry_payload(code, *, side, size, entry, stop, tp, atr, exit_rule, execution, amount_type, leverage):
    """Orden de entrada. TP único al 100% si el preset tiene objetivo; X3 lleva trailing."""
    from seg_live.spec import EXITS

    ksl, tpx, trl, _maxb = EXITS[exit_rule]
    stop_frac, tp_frac, notes = deviations(side, entry, stop, tp)
    order_type = execution["order_type"]
    body = {
        "code": code,
        "orderType": order_type,
        "amountPerTradeType": amount_type,
        "amountPerTrade": size,
        "leverage": leverage,
        "stopLoss": {"priceDeviation": round(stop_frac, 6)},
        "stopLossOrderType": "market",
        "placeConditionalOrdersOnExchange": True,
        "reduceOnly": False,
    }
    if order_type == "best_bid_ask_limit":
        body["orderTypeSettings"] = {
            "postOnly": bool(execution.get("post_only", True)),
            "maxAttempts": int(execution.get("max_attempts", 3)),
            "afterMaxAttemptsReached": execution.get("after_max_attempts", "cancel"),
            "maxChaseDistance": float(execution["max_chase_distance"]),
        }
    if tpx > 0 and tp_frac is not None:
        # Un solo tramo: el paper cierra el 100% en ese precio. No hay TP2 en el preset.
        body["takeProfits"] = [{"priceDeviation": round(tp_frac, 6), "portfolio": 1}]
        body["takeProfitOrderType"] = "best_bid_ask_limit"
    if trl > 0 and atr is not None and entry:
        act = (trl - ksl) * float(atr) / float(entry)
        exe = trl * float(atr) / float(entry)
        if side == 1:
            act_c = _clip(act, MIN_TRAIL, 10)
            exe_c = _clip(exe, MIN_TRAIL, 0.999)
        else:
            act_c = _clip(act, MIN_TRAIL, 0.999)
            exe_c = _clip(exe, MIN_TRAIL, 10)
        if abs(act_c - act) > 1e-9 or abs(exe_c - exe) > 1e-9:
            notes.append("trailing ajustado a los límites del webhook")
        body["trailingStop"] = {"activation": round(act_c, 6), "execute": round(exe_c, 6)}
    return body, notes


def exit_payload(code, *, size, amount_type):
    """Cierre a mercado, solo reduce. Sirve para la salida por tiempo."""
    return {
        "code": code,
        "orderType": "market",
        "reduceOnly": True,
        "amountPerTradeType": amount_type,
        "amountPerTrade": size,
    }


def pair_code(coin, pair_codes=None):
    """Código de par del cabinet. kPEPE -> KPEPE-USDC. Un override en config gana."""
    custom = (pair_codes or {}).get(coin)
    if custom:
        return str(custom)
    return f"{str(coin).upper()}-USDC"


def apply_pair(body, coin, cfg):
    """Añade el par si el bot es multipar.

    La doc oficial no nombra la clave del JSON de alerta. `dynamicPair` dice que
    cada señal nombra el par, y el cabinet lista `BTC-USDC`. Mandamos `pair`
    (o `pair_field` si se cambia en la config).
    """
    if cfg and cfg.get("include_pair"):
        key = cfg.get("pair_field") or "pair"
        body[key] = pair_code(coin, cfg.get("pair_codes"))
    return body


ACTION_KINDS = ("enter_long", "enter_short", "exit_long", "exit_short")


def code_status(codes, coin):
    """sí, o la lista de acciones que faltan. No devuelve el valor del código."""
    block = {}
    if isinstance(codes, dict):
        own = codes.get(coin) or {}
        star = codes.get("*") or {}
        if isinstance(own, dict):
            block.update(own)
        if isinstance(star, dict):
            for key, value in star.items():
                block.setdefault(key, value)
    missing = [kind for kind in ACTION_KINDS if not (isinstance(block, dict) and block.get(kind))]
    if not missing:
        return "sí"
    return "no, faltan " + ", ".join(missing)


def pair_checklist(codes, coins, pair_codes=None):
    """Una línea por moneda, sin secretos."""
    lines = []
    for coin in coins:
        lines.append(f"par {coin} -> {pair_code(coin, pair_codes)} códigos={code_status(codes, coin)}")
    return lines


def redact(payload):
    """El código de acción es un secreto. No sale en el registro."""
    data = json.loads(json.dumps(payload))
    if isinstance(data, dict) and "code" in data:
        data["code"] = "***"
    return data


def dumps(payload):
    return json.dumps(redact(payload), ensure_ascii=False, separators=(",", ":"))
