"""Pure-stdlib strategy for predicted-perps-week-01 (crypto perps, 24/7).

Design goal: maximise annualised MPPM(gamma=10) over the eight UTC
calendar-day splits of the seven-day race (2026-12-26T23:48Z to
2027-01-02T23:48Z).  Gamma=10 punishes a losing / high-variance day far
more than it rewards a lottery day, a paid place needs MPPM > 0, and one
liquidation scores the entry at the -100 floor.  So this bot is built to
truncate the left tail of every split while keeping real upside on a
trend week:

  * Long AND short (perps have no borrow constraint), but gross exposure
    is capped at 39% of equity (~0.39x, far under the 5x venue cap), so
    liquidation is arithmetically out of reach and a -10% crypto day
    costs at most ~4% of equity before stops.
  * Slow multi-horizon trend score per symbol from hourly closes:
    75% slow leg (EMA48 vs EMA168 + 168h momentum) and 25% fast leg
    (EMA12 vs EMA48 + 24h momentum), each normalised by 72h realised
    hourly volatility and squashed with tanh into [-1, 1].  Hourly
    trend-chasing whipsaws; the 90-day backtest (python/backtest.py)
    showed the slow leg carries the edge and fast signals mostly add
    turnover.
  * Decisions only on a 6-hour grid; stops are checked every poll.
    Sizing is volatility-scaled (never levered up in quiet markets),
    quantised to 5% steps, with an 8%-of-equity rebalance band and a
    12-hour minimum spacing between non-exit trades per symbol.
  * Risk overlays: per-symbol stop -2.8% from entry (24h cooldown, no
    revenge re-entry); portfolio day stop -1.0% from UTC day start
    flattens and halts until the next UTC day (a split that is already
    lost should not get worse); week overlay scales exposure to 75%
    after a cumulative -0.8% week and 50% after -1.5%, and trims to
    80% after +2.0% (protect a banked score instead of lotterying it).
  * Funding overlay: if the position direction pays more than
    0.005%/hour funding (~0.12%/day on notional), target size is cut
    to 70%; receiving funding never scales size up.
  * Fill gate: the kit requires >= 10 window fills and >= 80% of
    accepted orders tagged mf1.<commit8>.<n>.  The slow strategy alone
    trades only ~4 times a week, so the bot paces submitted orders to
    14 across the race and, only when behind pace, takes small
    1%-of-equity BTC round-trips in the prevailing trend direction
    (genuine market risk, held at least one poll apart).  With 14
    tagged orders the untagged bind order still leaves tagged share
    14/15 ~= 93%.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

SYMBOLS = ("BTC-PERP.HYPERLIQUID", "ETH-PERP.HYPERLIQUID", "SOL-PERP.HYPERLIQUID")
COINS = {s: s.split("-")[0] for s in SYMBOLS}
# Per-symbol caps before SCALE; effective caps are cap * SCALE
# (BTC 19.5%, ETH 14.3%, SOL 11.7% of equity).
PER_SYMBOL_CAP = {
    "BTC-PERP.HYPERLIQUID": 0.30,
    "ETH-PERP.HYPERLIQUID": 0.22,
    "SOL-PERP.HYPERLIQUID": 0.18,
}
SCALE = 0.65
MAX_GROSS = 0.60 * SCALE          # 0.39 of equity, both sides combined
ENTRY_SCORE = 0.35
EXIT_SCORE = -0.10                # score this far against a position closes it
STOP_PCT = 0.028                  # per-symbol adverse move from entry
COOLDOWN_HOURS = 24
DAY_STOP_PCT = 0.010              # UTC-day equity loss that flattens + halts
REBALANCE_BAND = 0.08             # ignore target changes under 8% of equity
WEIGHT_STEP = 0.05
TRADE_SPACING_HOURS = 12
DECIDE_EVERY_HOURS = 6
FUNDING_PAY_CAP = 0.00005         # 0.005%/hour paid funding starts to bite
FUNDING_SCALE = 0.70
TARGET_SUBMITTED_ORDERS = 14      # >=10 fills gate + buffer; bind untagged
MICRO_FRAC = 0.01                 # fill-guard round-trip size, fraction of equity
MAX_ORDER_FRAC = 0.20             # chunk orders under the 25%-of-equity rule

RACE_START_TS = 1798328880        # 2026-12-26T23:48:00Z
RACE_END_TS = 1798933680          # 2027-01-02T23:48:00Z
NO_NEW_ENTRY_BEFORE_END_SEC = 12 * 3600
FLATTEN_BEFORE_END_SEC = 2 * 3600


def ema(values: list[float], span: int) -> float:
    if not values:
        return 0.0
    k = 2.0 / (span + 1.0)
    out = values[0]
    for v in values[1:]:
        out = v * k + out * (1.0 - k)
    return out


def hourly_vol(closes: list[float], lookback: int = 72) -> float:
    """Stdev of hourly log returns over the lookback (0 if not enough)."""
    if len(closes) < 3:
        return 0.0
    rets = [math.log(b / a) for a, b in zip(closes, closes[1:])
            if a > 0 and b > 0][-lookback:]
    if len(rets) < 2:
        return 0.0
    mean = sum(rets) / len(rets)
    return math.sqrt(sum((r - mean) ** 2 for r in rets) / len(rets))


def realised_vol_scale(closes: list[float]) -> float:
    """Scale exposure down when hourly vol is above the 0.60% reference.

    Clamped to [0.35, 1.00]: a quiet market is never levered up.
    """
    vol = hourly_vol(closes)
    if vol <= 0:
        return 0.6
    return max(0.35, min(1.00, 0.006 / vol))


def signal_score(closes: list[float]) -> float:
    """Multi-horizon trend score in [-1, 1]; 0 until 169 hourly closes."""
    if len(closes) < 169 or closes[-1] <= 0:
        return 0.0
    price = closes[-1]
    vol = hourly_vol(closes) or 0.006
    fast = (0.6 * math.tanh(((ema(closes, 12) - ema(closes, 48)) / price)
                            / (vol * math.sqrt(12)))
            + 0.4 * math.tanh(math.log(price / closes[-25])
                              / (vol * math.sqrt(24))))
    slow = (0.6 * math.tanh(((ema(closes, 48) - ema(closes, 168)) / price)
                            / (vol * math.sqrt(48)))
            + 0.4 * math.tanh(math.log(price / closes[-169])
                              / (vol * math.sqrt(168))))
    return 0.25 * fast + 0.75 * slow


def cumulative_risk_scale(cumulative_return: float) -> float:
    """Week-level exposure scale from return since the race start.

    Never scales exposure up: after a losing start, halving size roughly
    quarters the variance penalty of the remaining splits; after a
    strong gain, trimming protects the score already banked.
    """
    if cumulative_return <= -0.015:
        return 0.50
    if cumulative_return <= -0.008:
        return 0.75
    if cumulative_return >= 0.020:
        return 0.80
    return 1.00


def funding_scale(score: float, funding_rate_hourly: float | None) -> float:
    """Cut size when the position direction pays heavy funding.

    Positive funding means longs pay shorts.  Receiving funding is a
    reason to hold, never a reason to size up.
    """
    if funding_rate_hourly is None or score == 0:
        return 1.0
    paid = funding_rate_hourly if score > 0 else -funding_rate_hourly
    return FUNDING_SCALE if paid > FUNDING_PAY_CAP else 1.0


@dataclass
class SymbolState:
    qty: float = 0.0                # signed, in coin units
    entry_price: float = 0.0
    cooldown_until_ts: int = 0
    last_trade_ts: int = 0


def target_weight(
    symbol: str,
    closes: list[float],
    state: SymbolState,
    now_ts: int,
    current_weight: float = 0.0,
    halted: bool = False,
    risk_scale: float = 1.0,
    funding_rate_hourly: float | None = None,
    decide: bool = True,
) -> tuple[float, str]:
    """Desired signed portfolio weight for one symbol, with a reason."""
    if not closes or closes[-1] <= 0:
        return 0.0, "no-prices"
    price = closes[-1]
    if state.qty != 0 and state.entry_price > 0:
        adverse = (price / state.entry_price - 1.0) * (1 if state.qty > 0 else -1)
        if adverse <= -STOP_PCT:
            return 0.0, "stop-loss"
    if halted:
        return 0.0, "day-stop"
    if now_ts >= RACE_END_TS - FLATTEN_BEFORE_END_SEC:
        return 0.0, "flatten-before-deadline"
    if not decide:
        return current_weight, "hold-between-decisions"
    if now_ts < state.cooldown_until_ts:
        return 0.0, "cooldown"
    score = signal_score(closes)
    if abs(score) <= ENTRY_SCORE:
        if state.qty != 0 and score * (1 if state.qty > 0 else -1) < EXIT_SCORE:
            return 0.0, "trend-exit"
        return (current_weight, "hold") if state.qty != 0 else (0.0, "no-trend")
    if state.qty == 0 and now_ts >= RACE_END_TS - NO_NEW_ENTRY_BEFORE_END_SEC:
        return 0.0, "no-new-entry-late"
    strength = min(1.0, (abs(score) - ENTRY_SCORE) / 0.45)
    weight = (PER_SYMBOL_CAP[symbol] * SCALE * (0.45 + 0.55 * strength)
              * realised_vol_scale(closes)
              * max(0.0, min(1.0, risk_scale))
              * funding_scale(score, funding_rate_hourly))
    weight = round(weight / WEIGHT_STEP) * WEIGHT_STEP
    weight = min(weight, PER_SYMBOL_CAP[symbol] * SCALE)  # quantise never over cap
    return (weight if score > 0 else -weight), f"trend score={score:.3f}"


def cap_gross(weights: dict[str, float]) -> dict[str, float]:
    gross = sum(abs(w) for w in weights.values())
    if gross <= MAX_GROSS or gross <= 0:
        return dict(weights)
    factor = MAX_GROSS / gross
    return {s: w * factor for s, w in weights.items()}


def fill_pace_target(now_ts: int) -> int:
    """Submitted orders wanted by now, paced evenly across the race."""
    if now_ts <= RACE_START_TS:
        return 0
    frac = min(1.0, (now_ts - RACE_START_TS) / (RACE_END_TS - RACE_START_TS))
    return min(TARGET_SUBMITTED_ORDERS,
               math.ceil(TARGET_SUBMITTED_ORDERS * frac))


def chunk_deltas(delta_frac: float) -> list[float]:
    """Split a weight change into orders each <= MAX_ORDER_FRAC of equity.

    A full flip (e.g. BTC -19.5% to +19.5%) is 39% of equity, over the
    venue's 25%-per-order rule, so it must go as two orders.
    """
    if delta_frac == 0:
        return []
    sign = 1 if delta_frac > 0 else -1
    remaining = abs(delta_frac)
    chunks = []
    while remaining > 1e-9:
        take = min(remaining, MAX_ORDER_FRAC)
        chunks.append(sign * take)
        remaining -= take
    return chunks


def mppm(daily_returns: list[float], gamma: float = 10.0,
         periods_per_year: int = 365) -> float:
    """Annualised Manipulation-Proof Performance Measure (rf = 0)."""
    if not daily_returns:
        return 0.0
    if any(1.0 + r <= 0 for r in daily_returns):
        return -100.0
    g = sum((1.0 + r) ** (1.0 - gamma) for r in daily_returns) / len(daily_returns)
    return max(-100.0, (periods_per_year / (1.0 - gamma)) * math.log(g))


def bind_nonce(slug: str, makefun_account_id: str, agent_id: str) -> str:
    import base64
    import hashlib

    preimage = f"makefun predicted bind v1\n{slug}\n{makefun_account_id}\n{agent_id}".encode()
    encoded = base64.b32encode(hashlib.sha256(preimage).digest()).decode().rstrip("=").lower()
    return f"mf1:{encoded[:40]}"
