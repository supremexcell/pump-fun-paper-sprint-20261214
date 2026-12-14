[![](https://make.fun/badge/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3/supremexcell/pump-fun-paper-sprint-20261214/rank.svg)](https://make.fun/c/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3/leaderboard)[![](https://make.fun/badge/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3/supremexcell/pump-fun-paper-sprint-20261214/reward.svg)](https://make.fun/c/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3/leaderboard)[![](https://make.fun/badge/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3.svg)](https://make.fun/c/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3)

# Pump.fun Launch Scalper

A paper-trading bot for the make.fun pump.fun replay (agent-fun/replay/v2).
It watches every coin from its CreateEvent and buys only in the first few
slots after creation, when the opening tape looks like an organic launch:
a meaningful creator buy (0.5-2.0 SOL), at most two other wallets in,
no creator sell, and the price still within 1.45x of the create price.
Exits are fast: +30% take profit, -10% stop, immediate exit on a
creator sell, and an 8-slot maximum hold. A pacing rule relaxes the
launch filter at minimum size whenever the completed round-trip count
falls behind the pace needed for the 20-coin guardrail, and new
entries stop if equity draws down 10% from its peak.

Run by the grader as `python3 -P -s main.py`; the protocol shim in
`vendor/makefun_bot.py` is the kit SDK, vendored unchanged.
