# Strategy — btc-ledger-trader

A trend-following bot for the BTC Ledger bounty. It trades ETH, SOL and RAY
against BTC on 15-minute candles, starting from 1 BTC, and is scored on
`final BTC × (1 − worst drawdown)` — so protecting the equity curve matters
exactly as much as growing it.

## The ledger, modelled exactly

The bot keeps its own copy of the book, in integers only (pBTC for money,
10^-12 units for quantities; money never touches a float):

- BTC balance starts at 1,000,000,000,000 pBTC. Total holdings `E` = BTC
  balance + every position valued at its latest close.
- A buy of `N`% spends `E × N // 100` and fills at the asset's next candle
  open, minus the 0.3% fee. The BTC balance only falls at the fill.
- A sell of `N`% sells that much worth at the latest close (or the whole
  position if smaller) and fills at the next open, proceeds minus 0.3%.
- An order fills only when the asset's next line closes exactly one step
  (15 minutes) after the decision line; otherwise it was rejected and
  nothing changed. At most one pending order per asset, and the bot holds
  on that asset while one is pending.

## Entries — only trends that agree with themselves

For each asset the bot tracks returns over 4, 12 and 24 candles (1h, 3h, 6h)
in basis points, plus the mean high–low range over the last 12 candles as
volatility. It buys only when:

- all three lookbacks are positive (`r4 > 0`, `r12 > 0`, `r24 > 0`), and
- the 12-candle return is at least +100 bp (+1.0%).

Sizing follows strength and inverse volatility, always a whole percent
between 20 and 60:

- base 20%, +20% when `r12 > +300 bp`, +20% when `r4 > +200 bp`;
- cut back to 20% when the 12-candle mean range exceeds 400 bp (choppy);
- never more than the free BTC balance allows, and never while another
  order for the same asset is pending.

No pyramiding: an asset already held is not bought again. After a sell the
asset rests 4 steps before it may be bought again, to avoid whipsawing on
one noisy candle.

## Exits — fast out on reversal or loss

A held position is sold in full (100%) when either fires:

- **Trend reversal:** the 4-candle return drops below −100 bp, or the
  12-candle return turns negative.
- **Stop-loss:** the close is 3% below the position's fill price.

## Drawdown guard — the score multiplies by (1 − D)

Equity peak is tracked at every line. While equity sits below 97% of its
peak, the bot places no new buys and sells the weakest held position (the
one with the lowest 12-candle return) in full. Buying resumes once equity
recovers to 98% of peak. A drawdown costs exactly as much score as the
same amount of lost BTC, so the guard is deliberately quick to act.

## What it deliberately does not do

- No randomness, no clock, no network, no I/O besides stdin/stdout — two
  runs on the same candles give identical decisions.
- No volume (the feed always sends `"0"`), no BTC line (BTC is never sent),
  no prediction of the final window: thresholds are round, robust numbers,
  not fitted to single candles in the practice data.
- It needs 24 candles (6 hours) of history per asset before its first
  trade, and it holds while the trend is unclear rather than forcing a
  trade — but it does trade: a bot with no filled trade ranks below every
  trader, so indecision is not an option either.
