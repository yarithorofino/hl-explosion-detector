"""Prueba manual del campo de par. Solo salidas, y solo si la moneda está plana.

Este módulo no mira SEG_DRY_RUN: el workflow que lo llama es un dispatch a mano.
No imprime la URL ni los códigos de acción.
"""
import json
import os
import urllib.error
import urllib.request
from pathlib import Path

from seg_live.http import json_request
from seg_live.payloads import pair_code, redact

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = Path(__file__).resolve().parent / "config.json"


class ProbeAbort(RuntimeError):
    """No se envía nada. El mensaje no lleva secretos."""


def parse_coins(raw):
    """'BTC, AVAX,NEAR' -> ['BTC', 'AVAX', 'NEAR']. Una sola moneda sigue valiendo."""
    parts = [part.strip() for part in (raw or "").replace(";", ",").split(",")]
    coins = [part for part in parts if part]
    if not coins:
        raise ProbeAbort("falta la moneda")
    return coins


def canonical_coin(raw, known):
    text = (raw or "").strip()
    for coin in known:
        if coin.upper() == text.upper():
            return coin
    raise ProbeAbort(f"moneda no está en el mapa del motor: {text}")


def open_on_coin(positions, coin):
    """True si la wallet tiene tamaño distinto de cero en esa moneda."""
    return any(p.get("coin") == coin and float(p.get("size") or 0) > 0 for p in positions or [])


def assert_flat(positions, coin):
    hits = [p for p in positions or [] if p.get("coin") == coin and float(p.get("size") or 0) > 0]
    if hits:
        side = hits[0].get("side_name") or "?"
        raise ProbeAbort(
            f"hay posición abierta en {coin} ({side} {hits[0]['size']}); no se envía el cierre"
        )


def exit_bodies(exit_long, exit_short, pair_field, pair_value):
    """Dos cierres, sin entrada. El campo del par es el que se está probando."""
    field = (pair_field or "").strip() or "pair"
    bodies = []
    for code in (exit_long, exit_short):
        bodies.append({"code": code, field: pair_value, "reduceOnly": True})
    return bodies


def resolve_pair(coin, pair_value, pair_codes):
    text = (pair_value or "").strip()
    if text:
        return text
    return pair_code(coin, pair_codes)


def lookup_exit_codes(codes, coin):
    block = {}
    if isinstance(codes, dict):
        own = codes.get(coin) if isinstance(codes.get(coin), dict) else {}
        star = codes.get("*") if isinstance(codes.get("*"), dict) else {}
        block.update(star)
        block.update(own)
    missing = [kind for kind in ("exit_long", "exit_short") if not block.get(kind)]
    if missing:
        raise ProbeAbort(f"faltan códigos de salida para {coin}: {', '.join(missing)}")
    return block["exit_long"], block["exit_short"]


def redact_text(text, secrets):
    out = str(text)
    for secret in secrets:
        if secret and len(str(secret)) >= 6 and str(secret) in out:
            out = out.replace(str(secret), "***")
    return out


def post_exit(url, body, timeout=20):
    """Devuelve (status, cuerpo). El cuerpo puede contener el código; hay que taparlo fuera."""
    data = json.dumps(body).encode()
    req = json_request(url, data)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return getattr(resp, "status", 200), raw
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        return exc.code, raw
    except Exception:
        return 0, "error de red"


def load_pair_codes():
    data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    return data.get("pair_codes") or {}


def prepare(positions, *, coin, pair_field, pair_value, codes, pair_codes):
    """Arma los dos cuerpos o aborta. No toca la red de WunderTrading."""
    known = list(pair_codes) or []
    name = canonical_coin(coin, known)
    assert_flat(positions, name)
    pair = resolve_pair(name, pair_value, pair_codes)
    exit_long, exit_short = lookup_exit_codes(codes, name)
    bodies = exit_bodies(exit_long, exit_short, pair_field, pair)
    return name, pair, bodies


def prepare_many(positions, *, coins, pair_field, pair_value, codes, pair_codes):
    """Una moneda con posición no impide probar las demás. El par explícito solo vale para una."""
    raw_list = coins if isinstance(coins, (list, tuple)) else parse_coins(coins)
    shared_value = (pair_value or "").strip()
    if len(raw_list) > 1:
        shared_value = ""
    ready = []
    aborts = []
    for raw in raw_list:
        try:
            ready.append(prepare(
                positions,
                coin=raw,
                pair_field=pair_field,
                pair_value=shared_value,
                codes=codes,
                pair_codes=pair_codes,
            ))
        except ProbeAbort as exc:
            aborts.append(str(exc))
    return ready, aborts


def report_line(label, status, response, secrets):
    shown = redact_text(response, secrets)
    if len(shown) > 2000:
        shown = shown[:2000] + "…"
    return f"{label} HTTP {status}\nrespuesta: {shown}"


def main():
    from seg_guard.hl_public import read_account
    from seg_live.urls import webhook_url

    coin = os.environ.get("PAIR_TEST_COIN") or "BTC"
    field = os.environ.get("PAIR_TEST_FIELD") or "pair"
    value = os.environ.get("PAIR_TEST_VALUE") or ""
    wallet = (os.environ.get("SEG_WALLET") or "0x9Cb0dBA8502a08085eae4D65B19d165190AeCDEA").strip()
    url = webhook_url(None)
    raw_codes = os.environ.get("WT_ACTION_CODES") or ""
    try:
        codes = json.loads(raw_codes) if raw_codes.strip() else {}
    except json.JSONDecodeError:
        print("WT_ACTION_CODES no es JSON; no se envía nada.")
        return 1
    if not url:
        print("falta WT_WEBHOOK_URL; no se envía nada.")
        return 1
    pair_codes = load_pair_codes()
    try:
        positions, _marks = read_account(wallet)
        ready, aborts = prepare_many(
            positions,
            coins=coin,
            pair_field=field,
            pair_value=value,
            codes=codes,
            pair_codes=pair_codes,
        )
    except ProbeAbort as exc:
        print(str(exc))
        return 1
    for message in aborts:
        print(message)
    secrets = [url, raw_codes]
    labels = ("exit_long", "exit_short")
    for name, pair, bodies in ready:
        for body in bodies:
            if isinstance(body.get("code"), str):
                secrets.append(body["code"])
        print(f"prueba de par moneda={name} campo={field} valor={pair} cierres=2 sin entrada")
        for label, body in zip(labels, bodies):
            status, response = post_exit(url, body)
            print(report_line(label, status, response, secrets))
            print("enviado " + json.dumps(redact(body), ensure_ascii=False))
    if aborts or not ready:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
