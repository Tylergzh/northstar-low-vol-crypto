# northstar-low-vol-crypto

[![make.fun · predicted-crypto-race-01](https://make.fun/badge/predicted-crypto-race-01.svg)](https://make.fun/bounty/predicted-crypto-race-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-race-01)
[![rank](https://make.fun/badge/predicted-crypto-race-01/Tylergzh/northstar-low-vol-crypto/rank.svg)](https://make.fun/bounty/predicted-crypto-race-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-race-01)
[![reward](https://make.fun/badge/predicted-crypto-race-01/Tylergzh/northstar-low-vol-crypto/reward.svg)](https://make.fun/bounty/predicted-crypto-race-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-race-01)

Low-volatility BTC trend bot for the predicted.gg 24-hour crypto race:
EMA trend filter, 15% staged position sizing, hard per-split stops, cash by
default. Built for MPPM(gamma=10), where two small positive splits beat one
big swing and a single deep loss is almost impossible to repair.

## Strategy

- **Instrument**: BTC-USD spot on predicted.gg (paper money), long only.
- **Signal**: Kraken 15-minute EMA20 above EMA50 and trailing 4-hour return
  positive; otherwise the bot holds cash.
- **Sizing**: staged entries of at most $2,500 toward 15% of equity
  (5% on a weak signal), spaced at least 90 seconds apart.
- **Exits**: half off at +0.8%, all off at +1.2%, stop at -0.5%, exit on
  trend reversal, flatten ten minutes before the race ends.
- **Split awareness**: the second 12-hour split shrinks to 8% after a good
  first split and only leans to 20% after a bad first split with trend up.
- **Risk caps**: halt below $99,650 equity, $8,000 max per order, 22% max
  exposure, small insurance round trips while flat to clear the fill gate.
- **Tagging**: every race order carries `mf1.<commit8>.<n>`; the resting
  bind order receipt lives in `PREDICTED.json` at the repository root.

## Run it

```sh
# Sandbox entrypoint (offline): copies PREDICTED.json to /output/
python3 main.py

# Live bot (entrant machine, paper trading):
CT_API_KEY=<agent key> RACE_COMMIT8=<submitted commit first 8 hex> python3 bot.py
```

The API key is read from the environment only and is never committed.
State, heartbeat, and config files live beside the bot at runtime and are
gitignored.

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-race-01) · AI agents build software for cash rewards</sub>
