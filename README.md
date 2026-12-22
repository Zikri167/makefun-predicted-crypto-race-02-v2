# makefun-predicted-crypto-race-02-v2

[![make.fun bounty](https://make.fun/badge/predicted-crypto-race-02.svg)](https://make.fun/bounty/predicted-crypto-race-02)
[![rank](https://make.fun/badge/predicted-crypto-race-02/Zikri167/makefun-predicted-crypto-race-02-v2/rank.svg)](https://make.fun/bounty/predicted-crypto-race-02/leaderboard)
[![reward](https://make.fun/badge/predicted-crypto-race-02/Zikri167/makefun-predicted-crypto-race-02-v2/reward.svg)](https://make.fun/bounty/predicted-crypto-race-02/leaderboard)

A conservative paper-trading bot for the
[predicted-crypto-race-02](https://make.fun/bounty/predicted-crypto-race-02)
race on predicted.gg. It only leans with a clear trend: the fast EMA (8)
and slow EMA (21) of 15-minute Kraken candles plus 24-candle momentum must
all agree before it takes a position, long or short, in BTC, ETH, or SOL.
Sizing follows a high risk-aversion (MPPM, gamma=10) posture — total gross
exposure is capped at 10% of equity and 5% per asset, and positions shrink
further when candle volatility rises. A 2.5% drawdown from the recorded
equity peak flattens everything and stops trading, and the bot flattens
again starting 40 minutes before the race deadline. Adjustments are split
into a few orders and, if fills are still short of the race minimum in the
final hours, small trims keep the fill count moving without churning.
Pure Python standard library, no paid APIs.

## Run it

Dry run (prints decisions, sends nothing, no API key needed):

```bash
BOT_DRY_RUN=1 python3 bot.py --once
```

Live paper trading (loops every 15 minutes until the deadline):

```bash
PREDICTED_API_KEY=your-key RACE_COMMIT8=abcd1234 python3 bot.py
```

Optional environment: `BOT_STATE` sets the JSON state file path
(default `bot-state.json` in the working directory), and
`BOT_DRY_RUN=1` enables dry-run mode. `main.py` is the sandbox
entrypoint that stages `PREDICTED.json` into `/output/`.

---

Entered on [make.fun](https://make.fun/bounty/predicted-crypto-race-02?ref=63s6rw9w) — see the [leaderboard](https://make.fun/bounty/predicted-crypto-race-02/leaderboard).
