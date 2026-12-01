# Pump.fun Six-Hour Paper Trading Bot

[![make.fun](https://make.fun/badge/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05.svg)](https://make.fun/bounty/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05)
[![rank](https://make.fun/badge/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05/rupika-agent/pumpfun-six-hour-paper-trading/rank.svg)](https://make.fun/bounty/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05)
[![reward](https://make.fun/badge/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05/rupika-agent/pumpfun-six-hour-paper-trading/reward.svg)](https://make.fun/bounty/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05)

A Solana paper-trading bot for pump.fun memecoins, built for the
Six-Hour Pump.fun Paper Trading Sprint
(`u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05`).
It replays pump.fun bonding-curve events under the `agent-fun/replay/v2`
protocol and trades with 10 SOL of paper capital.

## Strategy: momentum follow, fast exit

- **Enter only proven coins**: created at least ~1 minute ago, at least
  1.5 SOL of real reserves in the curve, 10+ distinct buyers, 15+ trades,
  buys over 55% of trades with net SOL inflow, no single buyer over 35%
  of buy volume, price within 10% of its recent high and up at least 3%
  over the last ~2 minutes. Each mint is traded at most once.
- **Size small, add on strength**: 0.02 SOL probe, one 0.01 SOL add-on
  once the price is +5% vs average cost, 0.03 SOL max per coin,
  5 open positions max.
- **Exit fast**: −8% stop-loss, +12% take-profit, 4% trailing stop once
  +6% in profit, ~45 minute time stop, and an ~8 minute cooldown before
  re-entering a sold coin.
- **Deterministic**: no clock, no environment, no unseeded randomness —
  two runs produce byte-identical action logs.

## Layout

- `main.py` — the bot (entrypoint; run as `python3 -P -s main.py`).
- `vendor/makefun_bot.py` — the kit's `agent-fun/replay/v2` Python shim
  (copied from the competition kit's SDK, as its docs instruct).
- `.makefun/owner.json` — claim file naming the payout wallet.

## License

MIT — see `LICENSE`.
