# Frozen rules — upper Bollinger short paper books

Version 1, written 31 December 2026 (Europe/Madrid). Silent paper trading only. This file does not authorize live trading and does not change any repository or running paper book.

Recommended books to keep: **A (majors)** and **B (memes)**, run as two separate, independent paper books. C, D and E are recorded here only so that their rules are unambiguous if retained as controls. The A+B combination is a portfolio diagnostic; do not count it as a third independent strategy.

All candidates are short only on Hyperliquid perpetual markets. No BTC filter, no market-regime filter other than the per-coin ADX filter of B and C, and no re-optimization.

## Universe and data

- Majors (6): BTC, ETH, SOL, BNB, XRP, ADA.
- Midcaps (14): AVAX, DOT, LINK, NEAR, OP, ARB, AAVE, UNI, INJ, SUI, TIA, ENA, LDO, ATOM.
- Memes (10): DOGE, kPEPE, kBONK, WIF, kSHIB, kFLOKI, POPCAT, BOME, FARTCOIN, MEME.
- Pooled crypto (30): majors + midcaps + memes, in that order.
- Fixed universe and priority order. A coin may trade only while listed and active on Hyperliquid. Do not replace coins.

Signal data for every candidate: public **Binance USDT-M Futures** candles. Binance symbol = coin + USDT, except Hyperliquid kPEPE, kBONK, kSHIB and kFLOKI, which map to 1000PEPEUSDT, 1000BONKUSDT, 1000SHIBUSDT and 1000FLOKIUSDT.

- A–D: 15-minute klines, including volume and taker buy base volume. Historical data: data.binance.vision. Forward data: public Binance USD-M Futures endpoint `GET /fapi/v1/klines` (same fields).
- Binance is a disclosed proxy. Its taker volume is **not** Hyperliquid taker volume. If Binance data are missing or delayed, skip the new signal; do not substitute another exchange or estimated delta.
- E: Binance USDT-M 1-hour klines, aggregated into 4-hour candles.
- Funding: actual hourly Hyperliquid funding for that coin, obtained through the official public Hyperliquid info API (`fundingHistory`). Positive funding means the short receives funding; negative funding means the short pays.

## Candle alignment and indicators

Align all candles to UTC. 4-hour candles start at 00:00, 04:00, 08:00, 12:00, 16:00, 20:00 UTC (01:00, 05:00, etc. in Madrid during winter; one hour later during summer). 1-hour candles start on the hour.

Use at least 30 days of warm-up data. Recursive indicators are initialized with a simple average of their first periods, as in the reference engines.

- **Bollinger Bands (20, 2.5):** middle = SMA of 20 closes; upper = middle + 2.5 × population standard deviation (ddof=0).
- **ATR (14):** Wilder's average true range; updates as (previous × 13 + current true range) / 14.
- **MACD (12, 26, 9):** EMA12 − EMA26 of closes; signal = EMA9 of MACD; histogram = MACD − signal.
- **RSI (14):** Wilder RSI on closes.
- **ADX (14), B and C only:** Wilder ADX on the pair's own 4-hour candles. True range, +DM and −DM are each Wilder-smoothed over 14 periods; DI = 100 × smoothed DM / smoothed TR; DX = 100 × |+DI − −DI| / (+DI + −DI); ADX is the Wilder average of DX over 14 periods.

### Partial 4-hour candle (A–D)

At the close of every 15-minute candle t, reconstruct the current 4-hour candle using only the closed 15-minute candles from the start of that 4-hour period through t. Compute provisional 4-hour Bollinger Bands, ATR and ADX by applying one update to the state of the previously **closed** 4-hour candles. Bollinger Bands use the 19 previous closed 4-hour closes plus the current 15-minute close. Commit the state only when the 4-hour candle ends. Never use future data or wait for the remaining part of the 4-hour candle.

1-hour MACD and RSI for A–D use only fully closed 1-hour candles. Between hourly closes, keep the latest fully closed hourly values. Let h be that latest closed 1-hour candle; h−1 and h−2 are the preceding ones.

### Volume delta (A–D)

- 15-minute delta[t] = 2 × taker buy base volume[t] − total base volume[t] (aggressive buys minus aggressive sells).
- delta z-score[t] = (delta[t] − mean) / population standard deviation, over the 96 fifteen-minute candles ending at and including t (24 hours). At least 48 valid values are required; a zero-variance window gives 0.
- CVD1h[t] = sum of delta over the last four 15-minute candles, t−3 through t. CVD1h[t−1] is the same rolling sum one candle earlier.

## Candidate rules

| Book | Source identifier | Universe | Entry filter | Stop loss | Take profit |
|---|---|---|---|---|---|
| A | majors\|short\|combo_macd1h_delta\|bb2.5\|sl2.0\|rr3 | Majors | None | 2.0 × 4h ATR | 3R |
| B | memes\|short\|adx_lt25\|fixed_rr2\|sl3.0 | Memes | Partial 4h ADX(14) < 25 | 3.0 × 4h ATR | 2R |
| C | pooled_crypto\|short\|adx_lt25\|fixed_rr2\|sl3.0 | All 30 | Partial 4h ADX(14) < 25 | 3.0 × 4h ATR | 2R |
| D | pooled_crypto\|short\|combo_macd1h_delta\|bb2.5\|sl3.0\|rr2 | All 30 | None | 3.0 × 4h ATR | 2R |
| E | BM\|pooled_crypto\|1h_2bar\|bb2.5\|touch\|turn\|rsi14\|rr2\|sl3.0\|short | All 30 | None; closed-4h reference rule | 3.0 × 4h ATR | 2R |

### A, B, C and D — intrabar entry

After each closed 15-minute candle t, open a short only if **all** of the following hold:

1. **Band touch:** the partial 4-hour high at t is greater than or equal to the upper 4-hour Bollinger band (20, 2.5) at t, **or** the partial 4-hour high at t−1 is greater than or equal to the upper band at t−1.
2. **1-hour MACD:** histogram[h] < histogram[h−1] < histogram[h−2].
3. **1-hour RSI:** RSI[h−1] > 65 and RSI[h] < RSI[h−1].
4. **Delta:** delta z-score[t] ≤ −0.5 and CVD1h[t] < CVD1h[t−1].
5. **B and C only:** the pair's own partial 4-hour ADX(14) at t is finite and strictly below 25.
6. All required indicator values are finite, and ATR > 0.

Enter with a simulated market (taker) sell at the open of the immediately following 15-minute candle, as soon as t has closed. There is no additional waiting for a 1-hour or 4-hour close and no maker limit order. If the signal cannot be processed within that following 15-minute candle, discard it. Stop and target use the partial 4-hour ATR at t.

### E — closed-4-hour reference

After each closed 1-hour candle s, use K, the latest 4-hour candle that was fully closed at the close of s (K must have at least one preceding 4-hour candle). Open a short only if **all** hold:

1. High of 4-hour candle K ≥ upper Bollinger band (20, 2.5) of candle K.
2. 1-hour MACD histogram[s] < histogram[s−1] < histogram[s−2].
3. 1-hour closes: close[s] < close[s−1] < close[s−2].
4. 1-hour RSI: RSI[s] > 65 and RSI[s] < RSI[s−1]. Note the difference from A–D: E requires the **current** hourly RSI to be above 65.
5. All required values are finite and ATR > 0.

Enter at the open of the immediately following 1-hour candle with a simulated market sell. If not processed within that hour, discard. Stop and target use the ATR(14) of closed 4-hour candle K. E uses no volume delta.

## Exits — all candidates

- Stop price = entry price + stop distance.
- Take-profit price = entry price − reward multiple × stop distance.
- Close 100% at either level. No partial exits, break-even moves, trailing stops or discretionary exits.
- Exits act immediately, intrabar, including during the entry candle, and are never blocked by entry filters.
- If stop and target are both touched within the same candle, count the stop first. If price gaps through the stop, fill at the worse opening price. If price gaps through the target, fill at the opening price unless recording an actual observed fill.
- **Time exit:** close at the open after 8 days = 48 four-hour candles = 192 one-hour candles = 768 fifteen-minute candles.
- If a coin is delisted or its position data become unavailable, close the paper position at the last available valid price, record the reason and flag it for review.
- At most one open position per coin within each book. A new entry requires a fresh evaluation after the previous position has closed.

### Forward fills on Hyperliquid

The backtests computed signals and fills on Binance. For forward paper trading, record the Hyperliquid price available when the signal closes as the paper entry price. Convert the Binance ATR into a relative distance using the Binance open of the entry candle (or, if unavailable, the Binance close of the signal candle): relative stop = (stop multiple × Binance ATR) / Binance reference price. Apply that relative distance to the Hyperliquid entry price. This also handles coins quoted per 1,000 units on Binance. Monitor exits on Hyperliquid prices, and also store the corresponding Binance reference signal for reconciliation. If the relative target is such that the target price would be ≤ 0, skip the signal.

## Costs

Charge fixed all-in costs (fees plus slippage) of **0.10% per side (0.20% round trip)** for majors and midcaps and **0.16% per side (0.32% round trip)** for memes. Add actual Hyperliquid funding separately for every funding timestamp during which the position is open.

Reference engines differ slightly: A and D use `bb_intrabar_delta_study/intrabar_engine.py`, which fills gaps at the open and applies half a period of funding on an intrabar exit candle. B and C use `bb_detector_proposals_study/proposals_engine.py`, which fills stops and targets exactly at their levels and applies no funding on the intrabar exit candle. E uses the 1-hour engine in `bb_macd_study/bb_macd_engine.py`. The forward books follow the unified exit and funding rules above.

## Portfolio sizing and limits

Each book starts independently with **10,000 USDC**.

- **Primary sizing:** fixed risk of **0.25% of starting equity = 25 USDC per trade**, without compounding. Notional = 25 / (stop distance / entry price). Costs and funding are additional, so realized losses can exceed 25 USDC.
- The 1.0% risk scenario (100 USDC per trade) and the 5-position limit were sensitivity analyses only; they are not the paper defaults.
- **Maximum open positions: 10 per book.** If the book is full, skip the signal permanently; do not queue it.
- Process exits before new entries at the same instant. If several new signals occur together, process them in the fixed universe order above.
- Maximum gross open notional: 5 × current marked book equity. Skip a signal if it would exceed this limit.
- **Daily stop:** a day runs from 00:00 to 24:00 UTC (01:00 Madrid in winter, 02:00 in summer). If the book's marked-to-market equity, including unrealized profit and loss, costs and funding, falls to or below 4.5% under that day's starting equity, open no new positions for the rest of that day. The block remains even if equity recovers. Existing positions continue to be managed by their normal exits. Re-enable entries at the next UTC day unless a longer pause applies.
- An optional combined A+B diagnostic book would share one 10,000 USDC account and the same 10-position and daily limits, giving A priority over simultaneous B signals.

## Review and pause criteria — proposed, fixed before forward trading

Evaluate each book separately using only forward paper trades closed after this specification was frozen. Do not mix in backtest trades.

Profit factor = sum of net profits / absolute sum of net losses, in USDC, after costs and funding, at the fixed 25 USDC risk. Also report trade count, wins, losses, win rate, breakdown by segment, daily Sharpe and daily Sortino.

1. **Review at 40 closed trades.** Pause the book if profit factor is below 1.0. Thereafter repeat the review at 60, 80, and every additional 20 closed trades, applying the same rule.
2. **Drawdown pause at any time:** if marked-to-market book equity falls more than **15%** below its previous peak, immediately pause new entries, regardless of trade count. Existing positions keep their normal exits.
3. **Consider live trading** only after at least **80 closed forward paper trades**, with profit factor **greater than 1.2**, no drawdown breach and no unresolved pause. Also compare actual forward costs and the daily correlation with other strategies. Meeting these conditions is permission only to consider a proposal; going live requires Yarith's explicit decision.
4. A paused book remains paused until Yarith explicitly decides otherwise. Do not tune parameters and continue under the same record. Any rule change requires a new specification, a new hash and a new forward sample.

## Validation disclaimer

The historical holdout (1 June 2026 to 30 November 2026) was used to select candidates, including choosing the ADX filter after viewing holdout results. Holdout results are therefore not clean out-of-sample evidence. Only forward paper trading under these frozen rules provides clean validation.

## Reference engine hashes (SHA-256)
- /workspace/seg-invest/bb_intrabar_delta_study/intrabar_engine.py: b6df330e512d97c85ebed16ec9beaea478e7fd9eef1a817db11c64107d8db4f8
- /workspace/seg-invest/bb_detector_proposals_study/proposals_engine.py: 269a3909d16143076f55e48cd786d7f06c415f4d1f696ca0c02fee8f4f703fbe
- /workspace/seg-invest/bb_macd_study/bb_macd_engine.py: f9862b1371ab154013155afdf67130489ba56c5672cb09346725078ccd424b1a
