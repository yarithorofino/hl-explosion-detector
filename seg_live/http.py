"""Cabeceras comunes. Cloudflare bloquea el User-Agent por defecto de Python."""
import urllib.error
import urllib.request

USER_AGENT = "Mozilla/5.0 (compatible; seg-pilot/1.0)"


def json_request(url, data, extra=None):
    headers = {"Content-Type": "application/json", "User-Agent": USER_AGENT}
    if extra:
        headers.update(extra)
    return urllib.request.Request(url, data, headers)


def error_body(exc):
    try:
        return exc.read().decode("utf-8", errors="replace")
    except Exception:
        return ""


def blocked(status, body):
    """403 de Cloudflare (1010 y vecinos): el aviso no llegó."""
    return int(status) == 403 and "error code: 10" in (body or "").lower()
