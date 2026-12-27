"""Offline backtest: replay the exact strategy over Hyperliquid hourly bars.

    python3 python/backtest.py [--days 90] [--cost-bps 3] [--cache DIR]

Fetches hourly candles for BTC/ETH/SOL from Hyperliquid's public API
(or reads <cache>/BTC.json etc. in candleSnapshot format), then replays
strategy.target_weight hour by hour: decisions on the 6-hour grid,
stops/day-stop checked hourly, rebalance band + spacing applied, cost
charged per unit of turnover.  Funding is NOT modelled (no funding
history fetched; the live bot's funding overlay only cuts size, so this
is mildly optimistic when funding is paid and pessimistic when it is
received).  The fill-guard micro round-trips are not modelled either
(their 1% size is score noise).  The week overlay is approximated from
cumulative return since the backtest start.

Reports daily-split statistics, annualised MPPM(gamma=10) over the
sample, and the distribution over rolling 7-day windows (the race
unit).  One 90-day sample in one regime is a sanity check, not a
promise: the race is one specific week and variance dominates.
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from strategy import (  # noqa: E402
    COINS, DAY_STOP_PCT, REBALANCE_BAND, SYMBOLS, TRADE_SPACING_HOURS,
    SymbolState, cap_gross, cumulative_risk_scale, mppm, target_weight,
)


def fetch_candles(coin: str, days: int, cache: str | None) -> list[dict]:
    if cache:
        return json.loads((Path(cache) / f"{coin}.json").read_text())
    now_ms = int(time.time() * 1000)
    payload = json.dumps({"type": "candleSnapshot", "req": {
        "coin": coin, "interval": "1h",
        "startTime": now_ms - days * 24 * 3600 * 1000, "endTime": now_ms}}).encode()
    for attempt in range(4):
        try:
            req = urllib.request.Request(
                "https://api.hyperliquid.xyz/info", data=payload,
                headers={"Content-Type": "application/json",
                         "User-Agent": "predicted-perps-week-01-northstar"})
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read().decode())
            if isinstance(data, list) and len(data) > 200:
                return data
        except Exception as exc:
            print(f"{coin} fetch attempt {attempt} failed: {exc}", file=sys.stderr)
            time.sleep(5)
    # Egress proxies can truncate large urllib responses; curl is unaffected.
    try:
        out = subprocess.run(
            ["curl", "-sS", "--max-time", "60", "-X", "POST",
             "https://api.hyperliquid.xyz/info",
             "-H", "Content-Type: application/json", "-d", payload.decode()],
            capture_output=True, text=True, timeout=70)
        data = json.loads(out.stdout)
        if isinstance(data, list) and len(data) > 200:
            return data
    except Exception as exc:
        print(f"{coin} curl fallback failed: {exc}", file=sys.stderr)
    raise SystemExit(f"could not fetch {coin} candles")


def run(days: int, cost_bps: float, cache: str | None) -> None:
    raw = {s: fetch_candles(COINS[s], days, cache) for s in SYMBOLS}
    ts = [c["t"] // 1000 for c in raw[SYMBOLS[0]]]
    px = {s: [float(c["c"]) for c in raw[s]] for s in SYMBOLS}
    n = min(len(ts), *(len(px[s]) for s in SYMBOLS))
    ts, px = ts[:n], {s: px[s][:n] for s in SYMBOLS}
    print(f"bars={n} ({n / 24:.1f} days) "
          + " ".join(f"{COINS[s]} {px[s][0]:.4g}->{px[s][-1]:.4g} "
                     f"({(px[s][-1] / px[s][0] - 1) * 100:+.1f}%)" for s in SYMBOLS))

    eq = 1.0
    w = {s: 0.0 for s in SYMBOLS}
    states = {s: SymbolState() for s in SYMBOLS}
    fills = 0
    turnover = 0.0
    day_end: dict[int, float] = {}
    cur_day = None
    day_start = 1.0
    halted = False
    eq_series = []
    for i in range(n):
        day = ts[i] // 86400
        if day != cur_day:
            if cur_day is not None:
                day_end[cur_day] = eq
            cur_day, day_start, halted = day, eq, False
        if i > 0:
            eq *= 1.0 + sum(w[s] * (px[s][i] / px[s][i - 1] - 1.0) for s in SYMBOLS)
        eq_series.append(eq)
        if i < 200:
            continue
        if eq / day_start - 1.0 <= -DAY_STOP_PCT:
            halted = True
        risk_scale = cumulative_risk_scale(eq - 1.0)
        decide = (i % 6 == 0)
        targets, reasons = {}, {}
        for s in SYMBOLS:
            states[s].qty = w[s]  # sign carrier for stop/exit logic
            targets[s], reasons[s] = target_weight(
                s, px[s][:i + 1], states[s], ts[i], current_weight=w[s],
                halted=halted, risk_scale=risk_scale, decide=decide)
        targets = cap_gross(targets)
        for s in SYMBOLS:
            delta = targets[s] - w[s]
            urgent = targets[s] == 0.0 and w[s] != 0
            if abs(delta) < 0.02:
                continue
            if abs(delta) < REBALANCE_BAND and not urgent:
                continue
            if ts[i] - states[s].last_trade_ts < TRADE_SPACING_HOURS * 3600 and not urgent:
                continue
            eq *= 1.0 - abs(delta) * cost_bps / 10000.0
            turnover += abs(delta)
            fills += 1
            if targets[s] == 0.0:
                if reasons[s] == "stop-loss":
                    states[s].cooldown_until_ts = ts[i] + 24 * 3600
                states[s].entry_price = 0.0
            elif w[s] == 0 or (w[s] > 0) != (targets[s] > 0):
                states[s].entry_price = px[s][i]
            w[s] = targets[s]
            states[s].last_trade_ts = ts[i]
    day_end[cur_day] = eq
    ends = [day_end[d] for d in sorted(day_end)]
    daily = [ends[i] / ends[i - 1] - 1.0 for i in range(1, len(ends))]
    roll = [mppm(daily[i:i + 7]) for i in range(len(daily) - 6)]
    peak = mdd = 0.0
    for e in eq_series:
        peak = max(peak, e)
        mdd = max(mdd, 1.0 - e / peak)
    half = len(daily) // 2
    print(f"cost={cost_bps}bps/fill final_equity={eq:.4f} fills={fills} "
          f"turnover={turnover:.1f}x max_drawdown={mdd * 100:.2f}%")
    print(f"daily mean={statistics.mean(daily) * 100:+.3f}% "
          f"sd={statistics.pstdev(daily) * 100:.3f}% "
          f"worst={min(daily) * 100:+.2f}% best={max(daily) * 100:+.2f}% "
          f"win_days={sum(1 for r in daily if r > 0)}/{len(daily)}")
    print(f"MPPM10 sample={mppm(daily):+.3f} first_half={mppm(daily[:half]):+.3f} "
          f"second_half={mppm(daily[half:]):+.3f}")
    if roll:
        srt = sorted(roll)
        print(f"rolling 7d MPPM10: median={statistics.median(roll):+.3f} "
              f"p25={srt[len(srt) // 4]:+.3f} p75={srt[3 * len(srt) // 4]:+.3f} "
              f"positive={sum(1 for x in roll if x > 0)}/{len(roll)} "
              f"best={max(roll):+.3f} worst={min(roll):+.3f}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=90)
    ap.add_argument("--cost-bps", type=float, default=3.0)
    ap.add_argument("--cache", default=None)
    args = ap.parse_args()
    run(args.days, args.cost_bps, args.cache)
