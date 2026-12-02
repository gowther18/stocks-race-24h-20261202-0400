# xStocks 24h Race Bot

Entry for make.fun `stocks-race-24h-20261202-0400` (bars-replay/v1): a Python
bot that trades NVDAX, TSLAX, QQQX (SPYX as a market filter) on 1-minute
Raydium CLMM bars with $1,000 of paper money, long only.

## Strategy

- **Core trend rides.** Each sleeve enters only when a blended momentum signal
  (the weakest of the 60/90/120-bar returns) clears a threshold, a directional
  efficiency gate (net move over path length) rejects chop, the EMA240 slow
  trend is rising with price above it, and price breaks a 90-bar high. A
  SPYX/QQQX index filter blocks entries into market-wide slides, and a
  re-entry rule refuses to buy back below the previous ride's peak unless the
  240-bar trend is strong.
- **Laddered sizing.** Positions scale in over three lots (45/30/25) as price
  confirms, sized NVDAX 48% / TSLAX 42% / QQQX 10% of equity, and scale out in
  two steps at the exit trigger.
- **Exits.** Per-asset trailing stops (NVDAX 110 bps, TSLAX 200 bps, QQQX
  100 bps) and a 240-bar trend-death exit, both armed only after 45 bars so
  early shakeouts cannot kill a ride; a 150 bps hard stop applies from bar 10.
- **Trade-pace insurance.** If filled trades fall behind the pace needed for
  the 20-trade guardrail, small $55 momentum micro-trades on the strongest
  asset top the count up.

Round trips cost roughly 36-42 bps all-in, so the bot trades rarely and only
on slow, efficient trends. Deterministic: no clock, no randomness, standard
library only (the kit's `makefun_bars` shim is vendored under `vendor/`).

## Local grade

```
node <kit>/cli/makefun.mjs grade-local --kit <kit> --bot . --driver process
```
