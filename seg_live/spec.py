"""Universo y reglas del piloto seg_v1. Ocho estrategias; el resto del libro queda fuera."""
import pandas as pd

# Mismas salidas que paper_seg.EXITS: (k_sl, k_tp, k_trail, velas_max).
# X1 y X2 cierran el 100% en un solo objetivo. X3 no tiene TP fijo: el stop sigue al extremo.
EXITS = {
    "X1": (1.5, 1.5, 0.0, 24),
    "X2": (2.0, 4.0, 0.0, 48),
    "X3": (2.5, 0.0, 3.0, 120),
}

SEGMENTS = {
    "majors": ["BTC", "ETH", "SOL", "BNB", "XRP", "ADA"],
    "memes": ["DOGE", "kPEPE", "kBONK", "WIF", "kSHIB", "kFLOKI", "POPCAT", "BOME", "FARTCOIN", "PNUT", "MEME"],
    "midcaps": ["AVAX", "DOT", "LINK", "NEAR", "OP", "ARB", "AAVE", "UNI", "INJ", "SUI", "TIA", "ENA", "LDO", "ATOM"],
}

# id, segmento, tf, regla, lado, filtro, salida. Orden = prioridad si dos señales piden la misma moneda.
PILOT = [
    ("MID_KMR_SHORT", "midcaps", "4h", "Keltner MR 1.5", -1, "EMA200", "X3"),
    ("MID_ICHI_SHORT", "midcaps", "4h", "Ichimoku TK sobre nube", -1, None, "X1"),
    ("MAJ_RV2_SHORT", "majors", "4h", "RelVol 2.0x continuación", -1, None, "X2"),
    ("MAJ_ICHI1H_SHORT", "majors", "1h", "Ichimoku TK sobre nube", -1, None, "X2"),
    ("MEM_KMR_SHORT", "memes", "1h", "Keltner MR 2.5", -1, "EMA200", "X2"),
    ("MEM_RSI_LONG", "memes", "4h", "RSI MR 25/75", 1, None, "X1"),
    ("MEM_RSI_SHORT", "memes", "1h", "RSI MR 25/75", -1, "EMA200", "X3"),
    ("MID_FUND_SHORT", "midcaps", "4h", "Funding extremo z1.5 (contrario)", -1, None, "X1"),
]

EXCLUDED = (
    "MEM_RV5_SHORT",
    "MAJ_ICHI_LONG",
    "MID_RV5_LONG",
    "MAJ_KMR_SHORT",
    "MAJ_ST_SHORT",
    "MEM_ICHI_SHORT",
    "MID_MACD_SHORT",
)

START = pd.Timestamp("2026-11-17 00:00", tz="UTC")
# El paper calienta los indicadores desde aquí. Hay que usar el mismo origen para que la EMA/RMA coincidan.
WARMUP_HOURS = 4500

# El condicional de WunderTrading reintenta cada 40 s. 3 intentos = 120 s.
CHASE_ATTEMPTS = 3
ATTEMPT_SECONDS = 40
CHASE_WINDOW = pd.Timedelta(seconds=CHASE_ATTEMPTS * ATTEMPT_SECONDS)
CHASE_FRACTION = 0.0025  # punto medio de 0,2%–0,3%

CAPITAL_USD = 300.0
RISK_PCT = 0.0035
RISK_USD = CAPITAL_USD * RISK_PCT  # 1,05 USDC por R
MAX_POSITIONS = 6
MAX_LEVERAGE = 5.0
# El kill ya no es −10R desde el inicio. Se mide desde el máximo realizado.
KILL_DD_R = -70.0
WARN_DD_R = -45.0
MIN_NOTIONAL_USD = 11.0


def pilot_by_id():
    return {row[0]: row for row in PILOT}


def coins_for(segment):
    return list(SEGMENTS[segment])


def all_coins():
    out = []
    for name in ("majors", "memes", "midcaps"):
        out.extend(SEGMENTS[name])
    return out
