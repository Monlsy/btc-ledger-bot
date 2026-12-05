# Strategy: dip-buying mean reversion with drawdown control

## The game

The bot starts with 1.0 BTC of paper money and trades ETH, SOL and RAY quoted
in BTC on 15-minute candles. Every trade pays a 0.3% fee and must be at least
20% of total holdings; fills land at the next candle's open. The score is
**final BTC × (1 − worst drawdown)**, so a strategy that rides every wiggle
loses twice: once to fees, once to the drawdown multiplier. The bot is graded
on a 72-hour window it has never seen, so the design optimises for robustness
across regimes, not for one imagined trend.

## What the data said

Backtested on 34 three-day windows (31 Oct – 4 Dec 2026): the kit's own
practice window (1–4 Dec, DEX pool data) plus Binance-derived ETH/BTC,
SOL/BTC and RAY/BTC ratio candles. Findings:

- Alt/BTC pairs **mean-revert at the 12–24h horizon** in this sample. After a
  new 24h low, the average return over the next 12h is about +0.8%; after a
  24h high / a +3–5% 24h run, the forward return is slightly *negative*.
  Three-day block returns are negatively autocorrelated (−0.32).
- Trend-following (EMA cross, 24h breakout, trailing stops) enters late,
  exits on every pullback, and churns: 10–25 trades per window, mean score
  ≈ 0.97, worst ≈ 0.92. The house momentum baseline scores ≈ 0.62.
- Blind buy-and-hold scores ≈ 0.97 on average (final BTC ≈ 1.00, but the
  drawdown multiplier eats ~3%).
- Dip-buying with tight exits scores **mean 0.994, min 0.969, max 1.009**
  across the 34 windows, with mean worst drawdown 0.5% and 2–12 trades per
  window. On the kit's practice window: score 1.0029, final 1.0035 BTC,
  worst drawdown 0.06%, 2 trades, 0 rejected orders.

## Rules

Per asset, at most one position at a time, 20% of total holdings per entry:

1. **Enter** when the close is the lowest of the last 96 bars (24h) *and* the
   24h return is below −3%. The bounce after a washed-out low is the edge.
2. **Exit** at +2.0% take-profit, −1.5% stop-loss (both from the fill price),
   or after 48 bars (12h) if neither hit — dead money is freed. Sell 100%.
3. **Drawdown guard:** if total equity falls 4% under its running peak, sell
   everything to BTC and pause new entries for 24 bars. The peak resets when
   the guard fires, so the bot can never deadlock below an old peak while
   flat (a flat bot's equity cannot recover on its own).
4. **No entries** in the last 12 bars: a fill would land too late to pay.
5. **Eligibility backstop:** the minimum bar is at least one filled trade.
   A flat window may never signal an entry, so if nothing has filled by bar
   240 the bot buys 20% of ETH (the least volatile asset) once and exits by
   bar 264, or on +0.5% / −1.0%. Cheap insurance, ~0.1% typical cost.
6. **Cooldown:** 4 bars after any exit before re-entering the same asset.

## Bookkeeping

The bot mirrors the house engine exactly (integer pBTC math): pending orders
settle at the next candle's open, the BTC balance and total holdings are
tracked in integers, and buy sizes are capped by the BTC actually available
after waiting buys — so no order is ever rejected for insufficient funds.
Decisions are deterministic: no randomness, no clock, no network, standard
library only. Malformed input lines are answered with a hold, so the bot
stays in lockstep whatever arrives.
