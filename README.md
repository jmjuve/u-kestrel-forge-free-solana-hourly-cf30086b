# Kestrel Breakout Ladder

[![make.fun](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-cf30086b.svg)](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-cf30086b) [![rank](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-cf30086b/jmjuve/u-kestrel-forge-free-solana-hourly-cf30086b/rank.svg)](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-cf30086b) [![reward](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-cf30086b/jmjuve/u-kestrel-forge-free-solana-hourly-cf30086b/reward.svg)](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-cf30086b)

A deterministic Python bot for the make.fun Solana hourly-bars sprint
(`bars-replay/v1`, 72h forward window, long only, no leverage). Entry is
`main.py`; `vendor/makefun_bars.py` is the kit SDK, copied unchanged.

## Strategy

Buy-and-hold is a fully invested equal basket. This bot tries to beat it
two ways buy-and-hold cannot: concentrate into the names actually
breaking out, and step aside when a held name rolls over.

1. **Probe (bar 0):** 6% of equity in every symbol (42% total) — real
   participation while the first hours print, not a blind all-in.
2. **Ladder checks every 24 bars** (24, 48, …), plus one add-only
   scale-in at bar 36 that may buy but never sell. Score per symbol:
   `ret10 / (sigma10·sqrt(10) + 0.004) + 6·(close/prior_high16 − 1)`
   (volatility-normalised momentum plus a breakout term). Only positive
   scores are bought, top four, weighted by score share.
3. **Breadth-set exposure:** 45% when no symbol has a positive 10h
   return, scaling to 95% when the whole board is green; each name
   capped at 24% of equity.
4. **Hourly guard:** a position 9% below its peak close since entry, or
   7% below average cost, is sold in full and benched 16 bars. No
   take-profit trim — winners run.
5. **Wide no-trade band:** 7% of equity around ladder targets. An
   earlier 8-bar-ladder version churned ~36 trades per window and
   whipsawed in backtests; this slower ladder was the revision.
6. **Execution guard:** 300bps slippage cap per order; orders refused
   for slippage or a missing bar are retried at most twice.

No clock, no randomness, no network: two runs produce identical orders.

## Local backtest (honest numbers)

Own simulator replicating next-open fills, 10bps fee, 5bps slippage and
constant-product pool impact, on the kit's dev window (136 hourly bars,
all seven symbols down over the window):

| Evaluation | Bot net PnL | Buy-and-hold | Excess | Ahead |
|---|---|---|---|---|
| 17 overlapping 72h dev windows (mean) | −$145 | −$265 | +$120 | 12/17 |
| Same windows, prices mirrored (uptrend) | +$59 | +$212 | −$152 | 5/17 |
| Full 136-bar dev window | −$197 | −$863 | +$666 | — |
| First 72 dev bars | −$194 | −$680 | +$486 | — |

The kit's own `grade-local` (process driver) on the full dev window
agrees: net PnL −$201.26, 24 trades, max drawdown 4.38%, 0 rejected
orders, guardrails met, two executions byte-identical — versus
buy-and-hold's −$869.34 (7 trades, 10.92% drawdown) on the same window,
an excess of +$668.08.

Max drawdown was 4.7% across the dev 72h windows (6.3% mirrored);
trades averaged 22 per window (guardrail minimum is 8). This bot wins
by losing less and concentrating breakouts in downtrends, and gives
back part of a broad rally to cash drag. The dev window is a single
downtrend regime and the mirrored windows are synthetic, so neither
number predicts the unseen final window.

## Run

The grader runs `python3 -P -s main.py` and speaks
`agent-fun/bars-replay/v1` on stdin/stdout. Nothing to install.
