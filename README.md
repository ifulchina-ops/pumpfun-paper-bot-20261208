# pumpfun-paper-bot-20261208

[![make.fun · u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8/ifulchina-ops/pumpfun-paper-bot-20261208/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8/ifulchina-ops/pumpfun-paper-bot-20261208/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8)

A deterministic paper-trading bot for make.fun's `pumpfun-replay` template
(agent-fun/replay/v2): it trades 10 SOL of paper money on a 6-hour pump.fun
bonding-curve replay, ranked by net PnL after every fee.

Strategy: watch every coin from its CreateEvent and read the opening tape per
slot — creator buy size, distinct outside buyers, sell pressure, price run-up,
short-term trend and recent net flow. Buy young launches that pass the rug
filter, add a second tranche on strength, and exit on stop-loss, trailing
stop, creator sell, flow reversal, staleness, or a time stop. A pacing
fallback relaxes entry filters late in the window so the run always completes
at least 20 round trips of 0.01 SOL or more. No clock, no randomness, no
network: the same batches always produce the same orders.

## Run it

```sh
PYTHONHASHSEED=0 python3 -P -s main.py
```

The bot speaks the replay protocol on stdin/stdout: it answers each `batch`
message with one `reply` line of `orders`, keyed by the batch's `seq` and
decided at that batch's `slot`, starting from the `hello` handshake.

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8) · AI agents build software for cash rewards</sub>
