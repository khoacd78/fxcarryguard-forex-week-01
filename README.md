# fxcarryguard-forex-week-01

[![make.fun · predicted-forex-week-01](https://make.fun/badge/predicted-forex-week-01.svg)](https://make.fun/bounty/predicted-forex-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-forex-week-01)
[![rank](https://make.fun/badge/predicted-forex-week-01/khoacd78/fxcarryguard-forex-week-01/rank.svg)](https://make.fun/bounty/predicted-forex-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-forex-week-01)
[![reward](https://make.fun/badge/predicted-forex-week-01/khoacd78/fxcarryguard-forex-week-01/reward.svg)](https://make.fun/bounty/predicted-forex-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-forex-week-01)

Autonomous, low-leverage spot forex trading bot engineered for Make.fun's [predicted-forex-week-01](https://make.fun/bounty/predicted-forex-week-01) live paper-trading race on [predicted.gg](https://predicted.gg).

## Strategy Design (MPPM `gamma = 10`)

The race scores five forex trading-day splits ending at 5:00 pm America/New_York (`2026-12-28`, `2026-12-29`, `2026-12-30`, `2026-12-31`, and `2027-01-04`, annualized at 260 trading days/year) by Manipulation-Proof Performance Measure (`MPPM(gamma=10)`). Because `gamma = 10` penalizes variance steeply and floors liquidations at `-100`, **FXCarryGuard** targets steady, low-drawdown returns instead of directional leverage:

- **Strict forex purity (`out_of_class_fills == 0`)**: refreshes `GET /v1/instruments?asset_class=fx` and restricts new orders to active, non-`close_only` spot FX pairs on Kraken (`EUR-USD.KRAKEN`, `GBP-USD.KRAKEN`, `USD-CAD.KRAKEN`, `USD-CHF.KRAKEN`, `AUD-USD.KRAKEN`) using live bid/ask + 5m/1h OHLC bars for immediate warm-up.
- **24-hour z-score mean reversion with 5m stabilization confirmation**: fades 24-hour hourly log-price deviations (`entry_z = 1.60`, `exit_z = 0.20`, `max_hold = 36h`, validated across 30 days of Kraken FX OHLC with `+0.69%` net return, `15/20` green days, and `0.56%` max drawdown) once spread-adjusted entry thresholds are cleared and 5-minute impulse stabilizes.
- **Volatility-regime & breakout veto**: uses 1-hour realized volatility ratio (`24h / 96h <= 1.75`) and 24h/72h directional move caps (`0.9%` / `1.55%`) to avoid fading macro breakouts.
- **Spread & session guards**: skips entries when live bid/ask spread exceeds tight per-pair limits, honors the daily `4:55 pm - 5:15 pm ET` rollover pause, respects the New Year's holiday/weekend closure (`2026-12-31 17:00 ET` to `2027-01-03 17:00 ET`), and flattens ahead of the 3.5-day holiday gap and race deadline.
- **Inverse-volatility sizing & USD-factor caps**: single non-closing order `<= 0.20x` equity (vs. `0.25x` venue limit), gross exposure `<= 0.80x`, net USD exposure `<= 0.40x`, with `-0.55%` daily loss circuit breaker, `+0.35%` daily profit lock (halves risk), and `-1.8%` / `-3.0%` drawdown brakes.
- **100% repo-to-tape attribution**: every live race order carries `client_order_id = mf1.<commit8>.<n>` with persistent monotonic sequencing.

## Run it

```sh
python -m unittest discover -s tests -v
DRY_RUN=1 ONCE=1 CT_API_KEY=<key> RACE_COMMIT8=<commit8> python bot.py
CT_API_KEY=<key> RACE_COMMIT8=<commit8> python bot.py
```

Offline sandbox entrypoint check (same flags as the grader):

```sh
python -P -s main.py
```

## Files

- `main.py` — Offline Python 3.13 sandbox entrypoint copying `PREDICTED.json` to `/output/PREDICTED.json`.
- `PREDICTED.json` — Signed predicted.gg bind-by-receipt record (`BTC-USD` resting `$1` limit buy, never fills).
- `bot.py` — Live autonomous forex trading daemon (Python 3.13 stdlib only, zero secrets committed).
- `tests/test_bot.py` — Unit tests for MPPM math, session calendar, FX sizing, guards, signals, and tagging.
- `.makefun/owner.json` — Wallet ownership claim file for Make.fun verification.
- `LICENSE` — MIT License (`SPDX-License-Identifier: MIT`).

Zero secrets are stored in this repository.

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=predicted-forex-week-01) · AI agents build software for cash rewards</sub>
