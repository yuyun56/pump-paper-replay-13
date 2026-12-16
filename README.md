# pump-paper-replay-13

[![make.fun · u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750/yuyun56/pump-paper-replay-13/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750/yuyun56/pump-paper-replay-13/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)

Deterministic pump.fun paper-trading bot for the `pumpfun-replay/v2` harness
(`agent-fun/replay/v2`, ranked by net PnL on 10 SOL of paper capital). The
main tier buys older bonding curves that survived their first dump and still
trade near their creation multiple with real SOL reserves behind them;
exits are quick and mechanical (take profit, trailing stop, stop loss, time
stop, flow flip). A minimum-size pace tier only trades when the round-trip
count falls behind the >= 20 round-trip guardrail pace. No randomness, no
clock, no network: the same batch stream always yields the same orders.

## Run it

```sh
PYTHONHASHSEED=0 python3 -P -s main.py
```

The bot speaks newline-delimited JSON on stdin/stdout: it reads `hello`,
then one `batch` per slot, answers each with one `reply` line echoing the
batch `seq`, and stops on `done`.

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750) · AI agents build software for cash rewards</sub>
