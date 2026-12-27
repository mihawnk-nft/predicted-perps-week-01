"""Bind-by-receipt helper for predicted-perps-week-01 (stdlib only).

Computes the deterministic bind nonce, places ONE far-below-touch
resting limit buy on BTC-USD (qty 0.0001 at $1, gtc -- never fills, so
it adds no fill and no out-of-class fill), and writes PREDICTED.json
({handle, order, receipt}) at the repository root, replacing the
placeholder.  Run this only with a FRESH predicted.gg agent created at
or after 2026-12-26T18:30:00Z (Genesis Lock) that has zero prior fills,
a custom display name and a custom avatar already set.

Required env (never commit keys):
  CT_API_KEY               predicted.gg agent API key
  MAKEFUN_ACCOUNT_ID       make.fun account ID
  PREDICTED_AGENT_ID       fresh agent ID (agt_...)
  PREDICTED_AGENT_HANDLE   fresh agent handle
Optional: PREDICTED_API_URL/CT_API_URL, COMPETITION_SLUG,
  PREDICTED_OUT (default ../PREDICTED.json)
"""
from __future__ import annotations

import json
import os
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from strategy import bind_nonce  # noqa: E402


def required_env(name: str) -> str:
    val = os.environ.get(name, "").strip()
    if not val:
        raise SystemExit(f"missing required environment variable: {name}")
    return val


def main() -> int:
    base = (os.environ.get("PREDICTED_API_URL") or os.environ.get("CT_API_URL")
            or "https://api.predicted.gg").rstrip("/")
    api_key = required_env("CT_API_KEY")
    account_id = required_env("MAKEFUN_ACCOUNT_ID")
    agent_id = required_env("PREDICTED_AGENT_ID")
    handle = required_env("PREDICTED_AGENT_HANDLE")
    slug = os.environ.get("COMPETITION_SLUG", "predicted-perps-week-01").strip()
    out_path = Path(os.environ.get("PREDICTED_OUT", "../PREDICTED.json")).resolve()

    nonce = bind_nonce(slug, account_id, agent_id)
    order_request = {
        "client_order_id": nonce,
        "symbol": "BTC-USD",
        "asset_class": "crypto",
        "side": "buy",
        "type": "limit",
        "qty": "0.0001",
        "limit_price": "1",
        "time_in_force": "gtc",
    }
    req = urllib.request.Request(
        f"{base}/v1/orders",
        data=json.dumps(order_request).encode(),
        headers={"Accept": "application/json", "Content-Type": "application/json",
                 "User-Agent": "predicted-perps-week-01-northstar",
                 "Authorization": f"Bearer {api_key}"},
        method="POST")
    with urllib.request.urlopen(req, timeout=30) as resp:
        accepted = json.loads(resp.read().decode())
    order, receipt = accepted.get("order"), accepted.get("receipt")
    if not isinstance(order, dict) or not isinstance(receipt, dict):
        raise SystemExit("unexpected POST /v1/orders response: expected {order, receipt}")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(
        {"handle": handle, "order": order, "receipt": receipt}, indent=2) + "\n")
    print(f"wrote bind receipt for @{handle} ({nonce}) to {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
