"""Lectura pública de Hyperliquid: posiciones de una wallet y mark. Sin claves."""
import json
import urllib.request

API = "https://api.hyperliquid.xyz/info"


def post(body, timeout=20):
    data = json.dumps(body).encode()
    req = urllib.request.Request(API, data, {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def parse_positions(state):
    """Posiciones con tamaño distinto de cero. szi > 0 es largo."""
    out = []
    for row in (state or {}).get("assetPositions") or []:
        pos = row.get("position") or row
        coin = pos.get("coin")
        if not coin:
            continue
        try:
            szi = float(pos.get("szi") or 0)
        except (TypeError, ValueError):
            continue
        if szi == 0:
            continue
        entry = pos.get("entryPx")
        liq = pos.get("liquidationPx")
        out.append({
            "coin": coin,
            "side": 1 if szi > 0 else -1,
            "side_name": "long" if szi > 0 else "short",
            "size": abs(szi),
            "entry_px": float(entry) if entry not in (None, "") else None,
            "liquidation_px": float(liq) if liq not in (None, "") else None,
        })
    return [p for p in out if p["entry_px"]]


def parse_marks(meta_and_ctxs):
    """markPx del universo principal. Si falta, no se inventa."""
    if not isinstance(meta_and_ctxs, list) or len(meta_and_ctxs) < 2:
        return {}
    universe = (meta_and_ctxs[0] or {}).get("universe") or []
    ctxs = meta_and_ctxs[1] or []
    marks = {}
    for asset, ctx in zip(universe, ctxs):
        name = asset.get("name")
        px = (ctx or {}).get("markPx")
        if name and px not in (None, ""):
            try:
                marks[name] = float(px)
            except (TypeError, ValueError):
                continue
    return marks


def read_account(wallet):
    state = post({"type": "clearinghouseState", "user": wallet})
    ctxs = post({"type": "metaAndAssetCtxs"})
    return parse_positions(state), parse_marks(ctxs)
