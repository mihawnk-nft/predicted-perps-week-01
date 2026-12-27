"""Live bot for predicted-perps-week-01 (Python stdlib only).

Runs on the entrant's own machine against https://api.predicted.gg paper
markets.  predicted.gg serves no quotes (per kit), so hourly closes, mids
and funding rates come from Hyperliquid's public API (no key needed),
overridable with PRICE_FEED_URL (a JSON endpoint returning
{"closes": [...]} per symbol).

Required env (never commit keys):
  CT_API_KEY     predicted.gg agent API key
  RACE_COMMIT8   first 8 hex chars of the SUBMITTED commit SHA
Optional: PREDICTED_API_URL/CT_API_URL, POLL_INTERVAL_SEC (default 300),
  STATE_FILE (default ~/.predicted-perps-week-state.json), ONCE=1,
  DRY_RUN=1 (print intended orders, send nothing; no key needed).

Safety: refuses to run without a valid commit8 tag; every race order
carries client_order_id mf1.<commit8>.<n> with a persisted monotonic
counter; crypto perpetuals only (asset_class "crypto", symbols
<BASE>-PERP.HYPERLIQUID -- never a spot order); orders chunked to at
most 20% of equity (venue rule is 25%); gross capped at 39% of equity
in strategy.py, so liquidation is out of reach; day stop flattens and
halts; flattens 2h before the deadline; paces the >=10-fills gate to
14 submitted orders across the week instead of forcing day-one churn.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from strategy import (  # noqa: E402
    COINS, DECIDE_EVERY_HOURS, MICRO_FRAC, REBALANCE_BAND, SYMBOLS,
    TARGET_SUBMITTED_ORDERS, TRADE_SPACING_HOURS, SymbolState, cap_gross,
    chunk_deltas, cumulative_risk_scale, fill_pace_target, signal_score,
    target_weight,
)

COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")
USER_AGENT = "predicted-perps-week-01-northstar"


def http_json(url: str, api_key: str | None = None, payload: dict | None = None) -> dict:
    data = None if payload is None else json.dumps(payload).encode()
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
    if payload is not None:
        headers["Content-Type"] = "application/json"
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method="GET" if payload is None else "POST")
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode())


def public_json(url: str, payload: dict) -> object:
    """POST to a public (keyless) JSON API, with a curl fallback.

    Some egress proxies truncate large urllib responses from
    api.hyperliquid.xyz (IncompleteRead); curl through the same proxy
    is unaffected.  Never use this for authenticated calls -- the API
    key must not appear in a subprocess argument list.
    """
    last_exc: Exception | None = None
    for _ in range(2):
        try:
            return http_json(url, payload=payload)
        except Exception as exc:
            last_exc = exc
            time.sleep(2)
    try:
        out = subprocess.run(
            ["curl", "-sS", "--max-time", "30", "-X", "POST", url,
             "-H", "Content-Type: application/json",
             "-H", f"User-Agent: {USER_AGENT}", "-d", json.dumps(payload)],
            capture_output=True, text=True, timeout=40)
        return json.loads(out.stdout)
    except Exception:
        raise last_exc  # type: ignore[misc]


def fetch_closes(symbol: str) -> list[float]:
    """Last ~240 hourly closes for the symbol's coin (oldest first)."""
    feed = os.environ.get("PRICE_FEED_URL", "").strip()
    if feed:
        doc = http_json(feed.replace("{symbol}", symbol))
        return [float(x) for x in doc["closes"]]
    now_ms = int(time.time() * 1000)
    doc = public_json("https://api.hyperliquid.xyz/info", {
        "type": "candleSnapshot",
        "req": {"coin": COINS[symbol], "interval": "1h",
                "startTime": now_ms - 240 * 3600 * 1000, "endTime": now_ms},
    })
    if not isinstance(doc, list) or len(doc) < 50:
        raise RuntimeError(f"unexpected candle response: {str(doc)[:120]}")
    return [float(c["c"]) for c in doc]


def fetch_funding() -> dict[str, float]:
    """Latest hourly funding rate per symbol (longs pay when positive)."""
    out: dict[str, float] = {}
    now_ms = int(time.time() * 1000)
    for s in SYMBOLS:
        try:
            doc = public_json("https://api.hyperliquid.xyz/info", {
                "type": "fundingHistory", "coin": COINS[s],
                "startTime": now_ms - 3 * 3600 * 1000, "endTime": now_ms})
            if doc:
                out[s] = float(doc[-1]["fundingRate"])
        except Exception as exc:  # funding is an overlay, never a blocker
            print(f"funding fetch {s} failed, ignoring: {exc}", file=sys.stderr)
    return out


class Bot:
    def __init__(self) -> None:
        self.base = (os.environ.get("PREDICTED_API_URL") or os.environ.get("CT_API_URL")
                     or "https://api.predicted.gg").rstrip("/")
        self.api_key = os.environ.get("CT_API_KEY", "").strip()
        self.commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
        self.dry_run = os.environ.get("DRY_RUN") == "1"
        if not COMMIT8_RE.match(self.commit8):
            raise SystemExit("RACE_COMMIT8 must be the first 8 hex chars of the submitted commit")
        if not self.api_key and not self.dry_run:
            raise SystemExit("CT_API_KEY is required (or DRY_RUN=1)")
        self.state_path = Path(os.environ.get(
            "STATE_FILE", str(Path.home() / ".predicted-perps-week-state.json")))
        self.state = self._load_state()
        self.symbols = {s: SymbolState(**self.state["symbols"].get(s, {}))
                        for s in SYMBOLS}

    def _load_state(self) -> dict:
        if self.state_path.exists():
            try:
                doc = json.loads(self.state_path.read_text())
                if doc.get("commit8") == self.commit8:
                    return doc
                print("state file is for another commit8; starting fresh counter",
                      file=sys.stderr)
            except (ValueError, OSError):
                pass
        return {"commit8": self.commit8, "seq": 0, "submitted": 0,
                "day": None, "day_start_equity": None, "halted": False,
                "week_start_equity": None, "last_decide_hour": None,
                "micro_open": False, "micro_side": None, "symbols": {}}

    def save(self) -> None:
        self.state["symbols"] = {s: vars(st) for s, st in self.symbols.items()}
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=2))
        tmp.replace(self.state_path)

    def place(self, symbol: str, side: str, notional: float | None = None,
              qty: float | None = None) -> None:
        self.state["seq"] += 1
        order: dict = {
            "client_order_id": f"mf1.{self.commit8}.{self.state['seq']}",
            "symbol": symbol,
            "asset_class": "crypto",
            "side": side,
            "type": "market",
            "time_in_force": "gtc",
        }
        if notional is not None:
            order["notional"] = f"{notional:.2f}"
            desc = f"${order['notional']}"
        else:
            order["qty"] = f"{qty:.6f}".rstrip("0").rstrip(".")
            desc = order["qty"]
        ts = datetime.now(timezone.utc).isoformat()
        if self.dry_run:
            print(f"[{ts}] DRY {side} {desc} {symbol} id={order['client_order_id']}")
            self.state["submitted"] += 1
            return
        accepted = http_json(f"{self.base}/v1/orders", self.api_key, order)
        self.state["submitted"] += 1
        status = (accepted.get("order") or {}).get("status", "accepted")
        print(f"[{ts}] {side} {desc} {symbol} id={order['client_order_id']} status={status}")

    def account(self) -> tuple[float, dict[str, tuple[float, str]]]:
        """(equity, {symbol: (signed qty, qty text)}); fake book in dry run."""
        if self.dry_run:
            return 10000.0, {s: (self.symbols[s].qty, str(abs(self.symbols[s].qty)))
                             for s in SYMBOLS}
        acct = http_json(f"{self.base}/v1/account", self.api_key)
        equity = float(acct.get("equity") or 0.0)
        pos = http_json(f"{self.base}/v1/positions", self.api_key)
        out = {}
        for item in pos.get("items", []):
            out[str(item["symbol"])] = (float(item.get("qty") or 0.0),
                                        str(item.get("qty") or "0"))
        return equity, out

    def step(self) -> None:
        now = int(time.time())
        now_dt = datetime.fromtimestamp(now, tz=timezone.utc)
        equity, positions = self.account()
        if equity <= 0:
            raise RuntimeError("account equity unavailable or non-positive")
        if self.state["week_start_equity"] is None:
            self.state["week_start_equity"] = equity
        day = now_dt.date().isoformat()
        if self.state["day"] != day:
            self.state.update(day=day, day_start_equity=equity, halted=False)
        day_ret = equity / self.state["day_start_equity"] - 1.0
        if day_ret <= -0.010:
            self.state["halted"] = True
        risk_scale = cumulative_risk_scale(
            equity / self.state["week_start_equity"] - 1.0)
        decide_hour = now // 3600
        decide = (now_dt.hour % DECIDE_EVERY_HOURS == 0
                  and self.state["last_decide_hour"] != decide_hour)
        funding = fetch_funding()

        closes: dict[str, list[float]] = {}
        for s in SYMBOLS:
            try:
                closes[s] = fetch_closes(s)
            except Exception as exc:
                print(f"{s} price fetch failed, skipping: {exc}", file=sys.stderr)
        targets: dict[str, float] = {}
        reasons: dict[str, str] = {}
        for s in SYMBOLS:
            if s not in closes or not closes[s]:
                continue
            price = closes[s][-1]
            qty, _ = positions.get(s, (0.0, "0"))
            self.symbols[s].qty = qty
            current = qty * price / equity
            targets[s], reasons[s] = target_weight(
                s, closes[s], self.symbols[s], now, current_weight=current,
                halted=self.state["halted"], risk_scale=risk_scale,
                funding_rate_hourly=funding.get(s), decide=decide)
        targets = cap_gross(targets)
        if decide:
            self.state["last_decide_hour"] = decide_hour

        traded = False
        for s, target in targets.items():
            price = closes[s][-1]
            qty, qty_text = positions.get(s, (0.0, "0"))
            current = qty * price / equity
            delta = target - current
            urgent = target == 0.0 and qty != 0
            if abs(delta) < 0.02:
                continue
            if abs(delta) < REBALANCE_BAND and not urgent:
                continue
            if (now - self.symbols[s].last_trade_ts < TRADE_SPACING_HOURS * 3600
                    and not urgent):
                continue
            for chunk in chunk_deltas(delta):
                side = "buy" if chunk > 0 else "sell"
                if side == "buy":
                    self.place(s, side, notional=abs(chunk) * equity)
                elif target == 0.0 and chunk == delta and qty > 0:
                    self.place(s, side, qty=float(qty_text))  # exact full close
                else:
                    self.place(s, side, qty=abs(chunk) * equity / price)
                traded = True
            st = self.symbols[s]
            st.last_trade_ts = now
            if target == 0.0:
                if reasons[s] == "stop-loss":
                    st.cooldown_until_ts = now + 24 * 3600
                st.entry_price = 0.0
            elif qty == 0 or (qty > 0) != (target > 0):
                st.entry_price = price
            print(f"{s}: weight {current:.3f} -> {target:.3f} ({reasons[s]})")

        # Fill-gate guard: pace submitted orders to 14 across the race.
        pace = fill_pace_target(now)
        btc = "BTC-PERP.HYPERLIQUID"
        if self.state["micro_open"]:
            side = "sell" if self.state.get("micro_side") == "buy" else "buy"
            price = closes.get(btc, [0])[-1]
            if side == "buy":
                self.place(btc, side, notional=MICRO_FRAC * equity)
            else:
                self.place(btc, side, qty=MICRO_FRAC * equity / price)
            self.state["micro_open"] = False
            self.state["micro_side"] = None
            print("fill-guard micro round-trip closed")
        elif (not traded and not self.state["halted"]
              and self.state["submitted"] < pace
              and self.state["submitted"] < TARGET_SUBMITTED_ORDERS
              and btc in closes):
            score = signal_score(closes[btc])
            side = "buy" if score >= 0 else "sell"
            if side == "buy":
                self.place(btc, side, notional=MICRO_FRAC * equity)
            else:
                self.place(btc, side, qty=MICRO_FRAC * equity / closes[btc][-1])
            self.state["micro_open"] = True
            self.state["micro_side"] = side
            print(f"fill-guard micro open ({side}, pace {pace}, "
                  f"submitted {self.state['submitted']})")
        self.save()
        print(f"[{now_dt.isoformat()}] equity={equity:.2f} day_ret={day_ret:+.4f} "
              f"risk_scale={risk_scale} halted={self.state['halted']} "
              f"submitted={self.state['submitted']} pace={pace}")


def main() -> int:
    bot = Bot()
    poll = max(60, int(os.environ.get("POLL_INTERVAL_SEC", "300")))
    print(f"Northstar Perps bot commit8={bot.commit8} dry_run={bot.dry_run} poll={poll}s")
    while True:
        try:
            bot.step()
        except Exception as exc:
            print(f"cycle error: {exc}", file=sys.stderr)
        if os.environ.get("ONCE") == "1":
            break
        time.sleep(poll)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
