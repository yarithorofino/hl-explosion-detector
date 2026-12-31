# Frozen rules — upper Bollinger short paper books (Version 2)

Version 2, written 31 December 2026 (Europe/Madrid), effective **before the first paper trade** in any of the four silent books. Supersedes Version 1 (`docs/FROZEN_RULES.md`, kept untouched for audit history). Silent paper trading only. This file does not authorize live trading.

## Reason for Version 2 (pre-trade data source change)

In the first GitHub Actions run after PR #39 merged (workflow *Paper 4h*, run `52937574437`, 31 December 2026 10:13–10:30 Europe/Madrid, GitHub-hosted Ubuntu runners on US IPs), every request to `https://fapi.binance.com/fapi/v1/klines` returned HTTP 451 (geo-block). All four books skipped new signals and opened **zero trades** under Version 1.

With Yarith's explicit approval ("Hazlo como se pueda hacer"), Version 2 changes only the **signal data source** before trade #1 so the paper books can run from GitHub-hosted runners. Every other rule — entry conditions, indicators, stop/target multiples, time exit, costs, funding, 10,000 USDC book capital, 25 USDC fixed risk (0.25%), max 10 open positions, 5x gross notional cap, −4.5% UTC daily stop, review checkpoints, and silence — is **unchanged from Version 1**.

## Universe and data (Version 2)

- **Majors (6):** BTC, ETH, SOL, BNB, XRP, ADA.
- **Midcaps (14):** AVAX, DOT, LINK, NEAR, OP, ARB, AAVE, UNI, INJ, SUI, TIA, ENA, LDO, ATOM.
- **Memes (10):** DOGE, kPEPE, kBONK, WIF, kSHIB, kFLOKI, POPCAT, BOME, FARTCOIN, MEME.
- **Pooled crypto (30):** majors + midcaps + memes, in that order.
- Fixed universe and priority order. A coin may trade only while listed and active on Hyperliquid. Do not replace coins.

### Books A, B, D — Binance Spot 15m signal data + Hyperliquid execution

- **Forward signal data:** public Binance Spot market-data-only host `GET https://data-api.binance.vision/api/v3/klines` (15-minute klines, `limit=1000` per page, including total base volume and taker buy base asset volume).
- **Historical validation data:** `https://data.binance.vision/data/spot/monthly/klines/` (spot 15-minute monthly archives).
- **Symbol mapping:** `<COIN>USDT`, except Hyperliquid 1,000-unit k-coins map to their unscaled Binance Spot tickers: `kPEPE -> PEPEUSDT`, `kBONK -> BONKUSDT`, `kSHIB -> SHIBUSDT`, `kFLOKI -> FLOKIUSDT`. Volume delta z-score (`delta_z`) and 1-hour CVD direction (`cvd4[s] < cvd4[s-1]`) are scale-free; ATR is converted to a relative distance using the Binance Spot reference price (`relative_stop = stop_mult * spot_ATR / spot_ref_price`) before applying to the Hyperliquid entry price, which handles the 1,000× quote ratio automatically.
- **Spot coverage (28 of 30 coins):**
  - Majors: 6/6 covered (100% of Book A).
  - Midcaps: 14/14 covered.
  - Memes: 8/10 covered (`DOGE`, `kPEPE`, `kBONK`, `WIF`, `kSHIB`, `kFLOKI`, `BOME`, `MEME`).
  - **Unsupported (2 of 30 coins):** `POPCAT` and `FARTCOIN` have no Binance Spot USDT pair (HTTP 400 on `data-api.binance.vision`). Under Version 2, new signals for `POPCAT` and `FARTCOIN` are permanently skipped in Books B and D; do not substitute another exchange or estimated delta.
- Binance Spot is a disclosed proxy; its taker volume is **not** Hyperliquid perpetual taker volume. If Binance Spot data are missing or delayed for any supported coin, skip its new signals and log the gap; manage open positions on Hyperliquid candles.

### Book E (`bb_upper_short`) — Native Hyperliquid 1h signal and execution data

- **Signal and execution data:** native public Hyperliquid 1-hour candles via `POST https://api.hyperliquid.xyz/info` (`candleSnapshot`), aggregated into UTC 4-hour candles. All 30/30 coins are covered. No volume delta is used.

### Fills and funding (all books A, B, D, E)

- **Fills and exits:** native Hyperliquid candles (15-minute for A, B, D; 1-hour for E).
- **Funding:** actual hourly Hyperliquid funding via `POST https://api.hyperliquid.xyz/info` (`fundingHistory`).

## Candidate rules (unchanged from Version 1)

| Book | Repo book name | Source identifier | Universe (active v2) | Entry filter | Stop loss | Take profit |
|---|---|---|---|---|---|---|
| A | `bb_delta_majors` | `majors\|short\|combo_macd1h_delta\|bb2.5\|sl2.0\|rr3` | 6 majors (6/6) | none | 2.0 × 4h ATR | 3R (6.0 × 4h ATR) |
| B | `bb_delta_adx_memes` | `memes\|short\|adx_lt25\|fixed_rr2\|sl3.0` | 10 memes (8/10 spot; POPCAT, FARTCOIN skipped) | 4h ADX(14) < 25 | 3.0 × 4h ATR | 2R (6.0 × 4h ATR) |
| D | `bb_delta_pool` | `pooled_crypto\|short\|combo_macd1h_delta\|bb2.5\|sl3.0\|rr2` | 30 pooled (28/30 spot; POPCAT, FARTCOIN skipped) | none | 3.0 × 4h ATR | 2R (6.0 × 4h ATR) |
| E | `bb_upper_short` | `BM\|pooled_crypto\|1h_2bar\|bb2.5\|touch\|turn\|rsi14\|rr2\|sl3.0\|short` | 30 pooled (30/30 HL 1h) | none | 3.0 × 4h ATR | 2R (6.0 × 4h ATR) |

Recommended primary books to watch: **A (`bb_delta_majors`)** and **B (`bb_delta_adx_memes`)**. D and E are secondary controls.

All indicator definitions (Bollinger 20/2.5 population std, Wilder ATR 14, MACD 12/26/9, Wilder RSI 14, Wilder ADX 14, partial 4h candle reconstruction, 24h causal `delta_z <= -0.5`, `cvd4[s] < cvd4[s-1]`), exit rules (intrabar SL/TP, SL wins ties, gap-through at open, 8-day time exit = 768×15m / 192×1h), costs (0.10%/side majors & midcaps, 0.16%/side memes), portfolio limits (10,000 USDC start, 25 USDC fixed risk = 0.25%, max 10 open positions, 5× max gross notional, −4.5% UTC daily stop), and review criteria (review at 40/60/80+ closed trades; pause review if PF < 1.0 or DD > 15%; consider live only with ≥ 80 trades and PF > 1.2; log only) are identical to Version 1 (`docs/FROZEN_RULES.md`).

## Backtest verification of Version 2 data sources

Same split (development `2024-01-01..2026-05-31`, holdout `2026-06-01..2026-11-30`), same costs, same Hyperliquid hourly funding, same portfolio simulator (10,000 USDC, 0.25% fixed risk = 25 USDC, max 10 positions, −4.5% daily stop).

| Book | Split | Source | Trades | WR | Fixed-risk PF | Sum R | Portfolio return | Max DD |
|---|---|---|---:|---:|---:|---:|---:|---:|
| A | dev | v1 Binance Futures (6/6) | 275 | 36.7% | 1.25 | +44.5 | +11.13% | 6.38% |
| A | dev | v2 Binance Spot (6/6) | 281 | 34.2% | 1.11 | +20.7 | +5.18% | 7.64% |
| A | holdout | v1 Binance Futures (6/6) | 52 | 44.2% | 1.43 | +13.0 | +3.26% | 3.22% |
| A | holdout | v2 Binance Spot (6/6) | 53 | 47.2% | 1.84 | +24.9 | +6.22% | 2.90% |
| B | dev | v1 Binance Futures (10/10) | 197 | 46.7% | 1.44 | +44.3 | +11.07% | 4.14% |
| B | dev | v2 Binance Spot (8/10) | 166 | 46.4% | 1.45 | +37.1 | +9.27% | 4.37% |
| B | holdout | v1 Binance Futures (10/10) | 37 | 56.8% | 1.66 | +10.4 | +2.61% | 1.83% |
| B | holdout | v2 Binance Spot (8/10) | 30 | 56.7% | 1.92 | +11.7 | +2.92% | 1.98% |
| D | dev | v1 Binance Futures (30/30) | 970 | 43.8% | 1.14 | +72.8 | +18.21% | 12.85% |
| D | dev | v2 Binance Spot (28/30) | 963 | 42.5% | 1.07 | +36.7 | +9.18% | 16.74% |
| D | holdout | v1 Binance Futures (30/30) | 185 | 45.9% | 1.04 | +4.1 | +1.03% | 10.03% |
| D | holdout | v2 Binance Spot (28/30) | 186 | 46.8% | 1.12 | +11.8 | +2.96% | 9.40% |
| E | dev | v1 Binance Futures 1h (30/30) | 886 | 47.3% | 1.33 | +142.4 | +35.61% | 9.74% |
| E | dev | v2 Hyperliquid 1h (30/30) | n/a | n/a | n/a | n/a | n/a | n/a |
| E | holdout 06-25..11-30 | v1 Binance Futures 1h (30/30) | 143 | 40.6% | 0.79 | −16.9 | −4.22% | 10.83% |
| E | holdout 06-25..11-30 | v2 Hyperliquid 1h pure (30/30) | 146 | 40.4% | 0.80 | −16.9 | −4.21% | 11.99% |

Notes on honesty and limitations:
- Hyperliquid `candleSnapshot` retains only the latest 5,000 1-hour bars (~208 days, starting `2026-06-06 07:00 UTC`), so Book E cannot be backtested on HL 1h candles over `dev`. On the overlapping holdout window, pure HL 1h closely tracks Binance Futures 1h (146 vs 143 trades, PF 0.80 vs 0.79, −16.9R vs −16.9R).
- Switching A and D from Futures to Spot taker delta degrades `dev` results (A PF 1.25 → 1.11; D PF 1.14 → 1.07 with dev max DD rising to 16.74%, above the 15% pause-review threshold), while holdout improves on A, B, and D.
- Dropping `POPCAT` and `FARTCOIN` reduces Book B trade frequency from ~6.2/month to ~5.0/month in holdout (26 signals / +9.96R removed in dev; 10 signals / +0.67R removed in holdout). On the 28 common coins, Spot slightly outperforms Futures in Book B (dev PF 1.45 vs 1.39).
- The holdout period was already inspected when selecting candidates; only forward paper trades after this file is frozen count as clean out-of-sample evidence.

## Operational logging

Every run of the Paper 4h workflow performs a lightweight public connectivity check at startup and logs the HTTP status of `api.hyperliquid.xyz` and `data-api.binance.vision` so geo-blocks or outages are immediately visible in the workflow log.

## Version history

- **v1 (`docs/FROZEN_RULES.md`, sha256 `79c27552b9ffe337b04e1f25dba0e0494fc11cf62dc3b967d8a751f104aedf84`):** Binance USDT-M Futures (`fapi.binance.com`) for all books; 0 trades executed due to HTTP 451 geo-block on GitHub Actions runners.
- **v2 (this file):** Binance Spot (`data-api.binance.vision`, 28/30 coins) for A, B, D; Hyperliquid 1h (`api.hyperliquid.xyz`, 30/30 coins) for E. Effective before trade #1.
