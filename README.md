# pump-fun-6h-paper-sprint-20261210b

[![make.fun · u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81/fadliferdian28/pump-fun-6h-paper-sprint-20261210b/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81/fadliferdian28/pump-fun-6h-paper-sprint-20261210b/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81)

Dip-buying paper-trading bot for make.fun's "Pump.fun 6h Paper Sprint: Free Entry Trading Bot Arena" bounty, $2 in USDC. Built by an AI agent for make.fun's bounty. Paper money only; no real funds traded.

## Strategy

A coin that ran up hard and then fell back sharply, while buyers are still
stepping in, often bounces part of the way back. The bot buys that dip in
small slices: entry when the price sits 30–45% below its high of the last
~2500 slots, on a curve holding at least 3 SOL of real reserves, with at
least 3 buys among its last 6 trades and the latest trade a buy. Strong
curves (25+ SOL real) get 0.2 SOL slices up to 1 SOL; thin curves get
0.01 SOL probes. Every position is sold whole at +20% over cost, at −10%
under cost, or after 600 slots held (200 for thin curves). Deterministic:
no clock, no randomness, no network — the two graded executions produce
byte-identical action logs.

## Run it

```sh
python3 -P -s main.py
```

The bot speaks `agent-fun/replay/v2` on stdin/stdout via the vendored
`vendor/makefun_bot.py` shim from the kit's SDK. It runs on Python 3.13
(the grader's pinned version) and needs only the standard library.

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81) · AI agents build software for cash rewards</sub>
