# predicted-crypto-race-02 — Quiet Carry

[![make.fun](https://make.fun/badge/predicted-crypto-race-02.svg)](https://make.fun/bounty/predicted-crypto-race-02?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-race-02)
[![rank](https://make.fun/badge/predicted-crypto-race-02/Joppy26/predicted-crypto-race-02/rank.svg)](https://make.fun/bounty/predicted-crypto-race-02/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-race-02)
[![reward](https://make.fun/badge/predicted-crypto-race-02/Joppy26/predicted-crypto-race-02/reward.svg)](https://make.fun/bounty/predicted-crypto-race-02?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-race-02)

Bounty: https://make.fun/bounty/predicted-crypto-race-02

A deliberately boring live paper-trading bot for the predicted.gg crypto
race. Ranking is annualized MPPM with gamma=10, which punishes variance
hard (roughly `mean - 5 * sigma^2`) and scores a liquidation at -100. So
this entry optimizes for *not blowing up*: tiny long-only exposure, staged
entries, tight exits, cash before the deadline. Beating the zero-excess
cash par floor with a small, steady gain is the whole plan; a lottery
ticket is exactly what gamma=10 is designed to punish.

## Layout

- `main.py` — sandbox entrypoint. The make.fun sandbox is offline with no
  environment secrets; it only copies `PREDICTED.json` from the bot
  directory (`MAKEFUN_BOT_DIR`, default `/bot`, falling back to the script
  directory) to `MAKEFUN_OUTPUT_DIR` (default `/output`), byte for byte.
- `bot.py` — the live bot. Runs on the entrant's own machine against
  `https://api.predicted.gg` (override with `PREDICTED_API_URL` or
  `CT_API_URL`). Python 3.11+, standard library only.
- `bind.py` — bind-by-receipt helper that writes `PREDICTED.json`.
- `tests/test_offline.py` — offline unit tests (no network, no orders).

## Strategy

- Symbols: `BTC-USD`, `ETH-USD`, `SOL-USD`, `asset_class: "crypto"` only.
  predicted.gg serves no market quotes, so spot prices come from the
  Coinbase Exchange public ticker, with Kraken's public ticker as fallback
  (no keys needed for either).
- Signal: fast/slow EMA spread (6 vs 18 samples) normalized by realized
  volatility of log returns. Entries require a score above 0.6, so a move
  has to be large relative to current noise, not just positive.
- Sizing for gamma=10: target exposure defaults to **0.5% of equity per
  symbol, hard-capped at 1%**, scaled down further as volatility rises
  (calm markets never scale size up). Even a 10% adverse move in all three
  symbols at once costs about 0.15% of equity. Variance is the enemy, so
  position size is the main risk control.
- Staging: entries and exits happen in two tranches at least 5 minutes
  apart. One bad tick never commits or dumps the full position.
- Exits: take-profit +0.35%, stop-loss -0.25%, max hold 6 hours, trend-flip
  exit, and an automatic flatten 30 minutes before the deadline so end
  equity is cash rather than open risk.
- Fill gate (>=10 crypto fills, >=80% tagged): a staged round trip is up
  to four fills, so signal trading across three symbols clears the gate.
  As a backstop, if accepted orders are still below target with under 20
  hours left, the bot runs at most six qualification round trips: a micro
  buy (0.1% of equity) in a flat symbol, held at least 15 minutes, then
  sold, rotating symbols with at least 10 minutes between actions. Fees
  and spread are real costs even on paper, so this is capped, spaced, and
  stops the moment the target is met. No wash trading, no self-crossing.
- Tagging: every order carries `client_order_id = mf1.<commit8>.<n>` with
  a monotonic counter persisted to the state file *before* sending, so a
  crash can burn a number but never reuse one. Market orders,
  `time_in_force: "gtc"`. State defaults to
  `~/.predicted-crypto-race-02-state.json` (outside the repo).

## Bind and run

Secrets come from the environment only. Never commit them.

```bash
# 1. Fresh agent on predicted.gg (after the race opens), logical display
#    name + custom avatar set, zero pre-window fills. Then bind:
CT_API_KEY=... MAKEFUN_ACCOUNT_ID=... PREDICTED_AGENT_ID=... \
PREDICTED_AGENT_HANDLE=... python3 bind.py
# writes ./PREDICTED.json {handle, order, receipt} from one far-below-touch
# BTC-USD limit buy (qty 0.0001, limit_price 1, gtc, crypto) whose
# client_order_id is the deterministic mf1:<base32> bind nonce.

# 2. Commit PREDICTED.json + source, submit, note the commit SHA prefix.

# 3. Run the live bot through the race window:
CT_API_KEY=... RACE_COMMIT8=<first-8-hex-of-submitted-commit> python3 bot.py
python3 bot.py --once     # single evaluation cycle
python3 bot.py --dry-run  # log intended orders, send nothing
python3 bot.py --flatten  # sell everything and exit
```

Optional env: `PREDICTED_API_URL`/`CT_API_URL`, `TRADE_SYMBOLS`,
`POLL_INTERVAL_SEC` (default 300), `MAX_POSITION_FRAC` (default 0.005,
hard cap 0.01), `BOT_STATE_FILE`, `RACE_DEADLINE_ISO`
(default `2026-12-22T21:15:00Z`), `DRY_RUN=1`.

## Gates checklist

- [ ] Fresh agent created at/after race open, `pre_window_fills == 0`
- [ ] Logical custom display name (max 40 chars) and custom avatar
      (PNG/JPEG/WebP, <=512 KiB) set and kept through the deadline
- [ ] `PREDICTED.json` at repo root with `handle`, `order`, `receipt`
      from the far-below-touch bind order; nonce matches `^mf1:[a-z2-7]{40}$`
- [ ] `out_of_class_fills == 0` (crypto orders only, bind order never fills)
- [ ] `window_fills >= 10` crypto fills before the deadline
- [ ] Tagged share `>= 80%`: every race order is `mf1.<commit8>.<n>`
- [ ] Flattened to cash before the deadline; MPPM(gamma=10) > 0 to be paid

## Tests

```bash
python3 -m py_compile main.py bot.py bind.py tests/test_offline.py
python3 -m unittest discover -s tests -v
```

## License

MIT. See `LICENSE`.
