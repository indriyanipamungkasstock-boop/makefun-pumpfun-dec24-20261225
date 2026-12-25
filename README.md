[![make.fun](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b/indriyanipamungkasstock-boop/makefun-pumpfun-dec24-20261225/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b/indriyanipamungkasstock-boop/makefun-pumpfun-dec24-20261225/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b)

# Pump.fun 6H Paper Sprint Bot — Fresh Momentum

A deterministic paper-trading bot for the [Pump.fun 6H Paper Sprint (Dec 24 Alpha)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b) bounty on [make.fun](https://make.fun). Paper money only — no real funds are ever traded, no deposits, no wallet needed at runtime.

## Strategy

Most new pump.fun coins are dumped within seconds of their `CreateEvent`, so the bot never buys a coin blind. A coin earns a stake only once its own tape proves broad, real demand:

- **Age gate:** at least 15 slots after its `CreateEvent` (fresh launches are mostly bundled dumps).
- **Momentum:** over its last 20 trades — at least 5 buys from at least 4 distinct wallets, net SOL inflow of at least 0.30 SOL, price up at least 4% from the window start but at most 120% (never chase a vertical), and price holding at 88% or more of the window high.
- **Liquidity:** real quote reserves of at least 1 SOL, so the 1%-of-reserve size cap still allows a meaningful buy.

**Sizing:** 0.05 SOL first buy, pyramid adds of 0.05 SOL only while the signal still holds and the price has moved 3% above the last buy, up to 0.15 SOL per coin. At most 4 momentum positions open at once.

**Exits (checked every batch):** take-profit at +35%, stop-loss at −15%, a trailing stop that arms at +20% and sells on a 10% giveback from the peak, a fade exit when net SOL over the last 12 trades turns ≤ −0.50 SOL, an exit on any single sell of ≥ 0.75 SOL, and a maximum hold of 2,400 slots (~16 minutes).

**Guardrail pacing:** the run must end with round trips of ≥ 0.01 SOL on at least 20 distinct coins. When momentum entries lag that pace, the bot opens tiny 0.02 SOL probe round-trips on the most liquid active coin and sells them as soon as the buy lands.

## Determinism

No clock, no environment reads, no unseeded randomness. The bot speaks `agent-fun/replay/v2` on stdin/stdout (`hello` → one reply per `batch` → `done`), iterates its curves and positions in first-seen order only, and always produces the same orders for the same input stream — so the two graded executions match byte for byte.

## Run

```sh
PYTHONHASHSEED=0 python3 -P -s main.py
```

Standard library only; Python 3.13 (the grader's runtime). The bot reads the harness's `hello` message for its capital, caps and fees — nothing is hard-coded from the competition.

## Files

- `main.py` — the whole bot: protocol shim, curve/position state, and strategy.
- `LICENSE` — MIT.
- `.makefun/owner.json` — claim file naming the entry's payout wallet.
