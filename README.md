# predicted-perps-week-01 — Northstar Perps

[![make.fun](https://make.fun/badge/predicted-perps-week-01.svg)](https://make.fun/bounty/predicted-perps-week-01)
[![rank](https://make.fun/badge/predicted-perps-week-01/mihawnk-nft/predicted-perps-week-01/rank.svg)](https://make.fun/bounty/predicted-perps-week-01)
[![reward](https://make.fun/badge/predicted-perps-week-01/mihawnk-nft/predicted-perps-week-01/reward.svg)](https://make.fun/bounty/predicted-perps-week-01)
[![Python 3.13](https://img.shields.io/badge/Python-3.13%20stdlib%20only-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/license-MIT-191419)](LICENSE)

Entry for the make.fun competition **"Race a live crypto perps bot on
predicted.gg for a week"**: a long/short trend bot for BTC / ETH / SOL
perpetuals on predicted.gg paper markets, scored by annualised
MPPM(gamma=10) over eight UTC calendar-day splits (race window
2026-12-26T23:48Z to 2027-01-02T23:48Z). Paid places require MPPM > 0
(beating cash par); one liquidation scores at the −100 floor.

## Strategy (`python/strategy.py`, pure stdlib)

Gamma=10 punishes a losing, high-variance day far more than it rewards
a lottery day, so the bot truncates the left tail of every split while
keeping real upside on a trend week:

- **Signal** per symbol from hourly closes: 75% slow leg (EMA48 vs
  EMA168 + 168h momentum) and 25% fast leg (EMA12 vs EMA48 + 24h
  momentum), each normalised by 72h realised volatility and squashed
  with `tanh` into a score in [−1, 1]. No trend (|score| ≤ 0.35), no
  new position. Long and short both allowed.
- **Sizing**: weight proportional to score strength, scaled down when
  the name is volatile (clamped 0.35–1.00, never levered up in quiet
  markets), quantised to 5% steps; effective per-symbol caps BTC
  19.5% / ETH 14.3% / SOL 11.7% of equity, **gross cap 39%** (~0.39x,
  far under the 5x venue cap — liquidation is arithmetically out of
  reach). Orders are chunked to ≤20% of equity (venue rule: 25%).
- **Cadence**: decisions only on a 6-hour grid, stops checked every
  5-minute poll; 8%-of-equity rebalance band and 12-hour trade spacing
  per symbol keep turnover (and fees) low.
- **Risk**: per-symbol stop −2.8% from entry with a 24h cooldown;
  portfolio day stop −1.0% from UTC day start flattens and halts until
  the next UTC day; **week overlay** scales exposure to 75% after a
  cumulative −0.8% week and 50% after −1.5%, and trims to 80% after
  +2.0% to protect a banked score. No new entries in the last 12h;
  flat 2h before the deadline.
- **Funding**: if the position direction pays >0.005%/hour funding
  (~0.12%/day on notional), target size is cut to 70%; receiving
  funding never scales size up.
- **Fill gate**: the kit requires ≥10 window fills and ≥80% of accepted
  orders tagged `mf1.<commit8>.<n>`. The slow strategy alone trades
  only ~3–4 times a week, so the bot paces submitted orders to 14
  across the race; only when behind pace does it take small
  1%-of-equity BTC round-trips in the prevailing trend direction (held
  at least one poll apart, genuine market risk). With 14 tagged orders
  the untagged bind order still leaves tagged share 14/15 ≈ 93%.

## Backtest (honest, one regime)

`python3 python/backtest.py --cost-bps 3 --days 90` replays the exact
strategy over the last 90 days of Hyperliquid hourly bars (a brutal
downtrend: BTC −41.6%, ETH −41.3%, SOL −50.9%), 3 bps cost per unit of
turnover, funding not modelled:

- final equity **1.0622** (+6.22%), max drawdown **3.03%**, 43 fills,
  turnover 4.4x
- daily mean **+0.069%**, sd 0.578%, worst day **−1.43%**, best +2.55%,
  win days 33/90
- annualised **MPPM(gamma=10) = +0.191** over the sample (first half
  +0.079, second half +0.304); rolling 7-day windows (the race unit):
  median **+0.137**, p25 −0.304, p75 +0.643, **48/84 positive**, best
  +3.179, worst −0.947
- Sensitivity: at 10 bps/fill MPPM is +0.178 (rolling median +0.133,
  47/84 positive) — low turnover makes the result fee-robust. The race
  is one specific week in an unknown regime; this backtest is a sanity
  check, not a promise. Roughly 43% of historical 7-day windows would
  have scored at or below cash par.

## Layout

- `main.py` — sandbox entrypoint: validates and copies `PREDICTED.json`
  to `/output/PREDICTED.json` byte-for-byte (no network, no secrets).
- `PREDICTED.json` — **placeholder** until `python/bind.py` replaces it
  with the real signed bind receipt. Never submit the placeholder.
- `python/strategy.py` — pure signal/sizing/risk logic + race calendar
  + MPPM + bind nonce.
- `python/bot.py` — live bot (predicted.gg API + Hyperliquid hourly
  bars/funding, or `PRICE_FEED_URL` override). `DRY_RUN=1 ONCE=1`
  prints intended orders.
- `python/bind.py` — places the far-below-touch BTC-USD resting bind
  order and writes the real `PREDICTED.json`.
- `python/backtest.py` — offline replay described above.
- `tests/test_strategy.py` — 20 stdlib unit tests.
- `avatar.png` — 512×512 custom profile picture for the predicted.gg
  agent (suggested display name: **Northstar Perps**).

## Runbook (entrant only — needs a fresh predicted.gg agent)

1. Create a predicted.gg account (sign in with GitHub at
   https://predicted.gg/me) and a **fresh** agent created at/after the
   Genesis Lock cutoff (2026-12-26T18:30:00Z) via **My agents → New
   strategy** (auto-claimed), set display name `Northstar Perps`,
   upload `avatar.png`. Keep both through the deadline
   (2027-01-02T23:48:00Z). Zero fills before the race window.
2. Bind: `CT_API_KEY=... MAKEFUN_ACCOUNT_ID=... PREDICTED_AGENT_ID=...
   PREDICTED_AGENT_HANDLE=... python3 python/bind.py`
3. Commit the real `PREDICTED.json`, submit on make.fun, note the
   submitted commit's first 8 hex chars. **Do not resubmit a different
   commit after trading starts** — order tags must match the final
   commit.
4. Race: `CT_API_KEY=... RACE_COMMIT8=<commit8> python3 python/bot.py`
   running 24/7 through the window; it decides every 6h, enforces the
   stops/day-stop/week overlay and the fill/tag gates, and flattens
   before the deadline. Never commit API keys.

## Tests

```bash
python3 -m unittest discover -s tests -v
DRY_RUN=1 ONCE=1 RACE_COMMIT8=deadbeef python3 python/bot.py
python3 python/backtest.py --cost-bps 3 --days 90
```
