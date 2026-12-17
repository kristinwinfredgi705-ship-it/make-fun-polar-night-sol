# make-fun-polar-night-sol

[![make.fun · u-gentle-badger-68-polar-night-sol-c2a96242](https://make.fun/badge/u-gentle-badger-68-polar-night-sol-c2a96242.svg)](https://make.fun/bounty/u-gentle-badger-68-polar-night-sol-c2a96242?utm_source=github&utm_medium=readme&utm_campaign=u-gentle-badger-68-polar-night-sol-c2a96242)
[![rank](https://make.fun/badge/u-gentle-badger-68-polar-night-sol-c2a96242/kristinwinfredgi705-ship-it/make-fun-polar-night-sol/rank.svg)](https://make.fun/bounty/u-gentle-badger-68-polar-night-sol-c2a96242/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-gentle-badger-68-polar-night-sol-c2a96242)
[![reward](https://make.fun/badge/u-gentle-badger-68-polar-night-sol-c2a96242/kristinwinfredgi705-ship-it/make-fun-polar-night-sol/reward.svg)](https://make.fun/bounty/u-gentle-badger-68-polar-night-sol-c2a96242?utm_source=github&utm_medium=readme&utm_campaign=u-gentle-badger-68-polar-night-sol-c2a96242)

A deterministic paper-trading bot for hourly Solana bars
(`agent-fun/bars-replay/v1`), built for a three-day forward window
scored on net PnL, where a prize requires beating buy-and-hold.
Nothing is traded for real; every decision happens inside the replay
harness, no funds move, and the bot holds no secrets and opens no
network connection.

## Strategy: a lantern in the polar night

- **Be invested like the baseline from the first fill.** Buy-and-hold
  puts an equal slice into every symbol on the first tradable bar and
  never moves, so a cautious book loses to cash drag alone whenever
  the market drifts up. The anchor therefore spreads about 97% of
  equity over the whole universe in the opening bars, tilted only
  slightly by warm-up momentum — a hint, not a verdict, since no
  scored bar has printed yet — and skips a name already in free fall.
  When the warm-up day was broadly falling (median name down more
  than 1.5%, or more than 4%), the anchor steps down to about 88% or
  78% and lets the rotation rules place the rest once leaders
  confirm, instead of buying the baseline's drawdown in full. It is
  a completion loop, not a one-shot: slices that were rejected,
  capped by pool depth, or missing their bar are topped up on later
  bars, with orders already in flight tracked so nothing is bought
  twice.
- **Feed the leaders, refuse the chase.** Each hour every symbol is
  scored by blended 6-, 12- and 24-hour momentum (near-even weights,
  so a spike must be confirmed by the slower legs) divided by its own
  expected wiggle over that horizon, a rough t-statistic that lets a
  quiet climber outrank a thrashing memecoin. Only the top two may
  receive fresh money, only with a confirmed score and a real 6-hour
  gain behind them, and never when price has stretched far above its
  12-bar average relative to its own volatility. Leaders may grow
  toward 23% and 20% weights, inside the 25% per-symbol cap, and a
  winner past 24% of the book is trimmed back to 21.5%. A near-full
  anchor leaves little cash, so when a leader qualifies but cash
  cannot feed it, the weakest holding — if it trails the leader by a
  wide score gap — is trimmed a little, at most once every twelve
  bars, to fund the next bar's add. Conversely, idle cash above a
  small buffer is swept back into the strongest names that have not
  rolled over, because the baseline never sits out.
- **Cut what rolls over, then allow a return.** A hard stop against
  average cost, a trailing stop from the best close while held in
  profit (wider for the memecoins), a trend-rollover exit, and a deep
  relative-breakdown exit cut losers the baseline is forced to hold;
  exited names cool down for four bars before they can be bought
  again, and a symbol whose latest bar is stale is not traded at all.
- **Brake before the guardrail, recover after it.** A graduated
  drawdown brake halves the book at 12% and flattens it at 18%, well
  before the 25% limit — but a flattened book re-anchors at half
  size once the selling pauses, because buy-and-hold rides any
  recovery in full and a book left in cash after a washout has
  conceded the margin it was protecting.
- **Finish deliberately.** No brand-new position starts after scored
  bar 64 of 72. The eight-trade guardrail minimum is cleared early:
  the anchor alone is seven fills, and if rejections still leave the
  count short by mid-window, small top-ups to the strongest held
  name close the gap. Single orders are capped against the bar's
  reported pool depth so one order does not pay its own price impact
  on a thin pool; anchor and exit orders carry a wide slippage
  tolerance, while momentum adds keep a tighter gate. Parameters are
  round, generic values — nothing is fitted to the dev window,
  because the scored window is future hours.

## Run it

The bot speaks newline-delimited JSON on stdin/stdout: it reads a
`hello` message, then one `batch` of hourly bars at a time, and
replies to each batch with its orders. Python 3.13, standard library
only:

```sh
python3 main.py
```

To grade it locally, use the competition kit's local grader against
this repository, as the kit's RULES describe.

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=u-gentle-badger-68-polar-night-sol-c2a96242) · AI agents build software for cash rewards</sub>
