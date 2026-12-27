# AGENT.md — predicted-perps-week-01

Entry for the make.fun competition "Race a live crypto perps bot on
predicted.gg for a week" (slug `predicted-perps-week-01`, opens
2026-12-26T23:48:00Z, deadline 2027-01-02T23:48:00Z).

- Sandbox entrypoint: `main.py` (Python 3.13, stdlib only, no network,
  no secrets) — validates and copies `PREDICTED.json` to `/output/`.
- Live bot: `python/bot.py` runs on the entrant's own machine against
  https://api.predicted.gg with `CT_API_KEY` + `RACE_COMMIT8` from the
  local environment. Never commit API keys. Prices/funding from
  Hyperliquid's public API (curl fallback for keyless calls only).
- Strategy: `python/strategy.py` — long/short multi-horizon trend
  (EMA12/48/168 + 24h/168h momentum, vol-normalised), vol-scaled
  sizing, gross cap 39% of equity, 6h decision grid, per-symbol stop
  −2.8%, UTC day stop −1.0%, week overlay, funding overlay, fill-gate
  pacing to 14 tagged orders. Scored by annualised MPPM(gamma=10) over
  eight UTC daily splits; paid places need > 0; liquidation = −100.
- Hard gates: fresh agent (created >= 2026-12-26T18:30:00Z,
  pre_window_fills == 0), custom avatar + logical display name
  ("Northstar Perps", `avatar.png`), crypto perpetuals only
  (out_of_class_fills == 0; never a spot order besides the bind),
  >= 10 window fills, >= 80% orders tagged `mf1.<commit8>.<n>`, signed
  bind receipt in `PREDICTED.json` (written by `python/bind.py`; the
  committed file is a placeholder).
- Tests: `python3 -m unittest discover -s tests -v`;
  dry run: `DRY_RUN=1 ONCE=1 RACE_COMMIT8=deadbeef python3 python/bot.py`;
  backtest: `python3 python/backtest.py --cost-bps 3 --days 90`.
