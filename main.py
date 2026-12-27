"""Sandbox entrypoint (Python 3.13, stdlib only, no network, no secrets).

Copies PREDICTED.json from the repository root (/bot in the grader) to
/output/PREDICTED.json byte-for-byte, after checking it is valid JSON within
the kit's 16,384-byte cap.  Live trading lives in python/bot.py and runs on
the entrant's own machine; nothing else here is scored.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

MAX_BYTES = 16_384


def main() -> int:
    bot_dir = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot"))
    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    src = bot_dir / "PREDICTED.json"
    try:
        data = src.read_bytes()
    except OSError as exc:
        print(f"cannot read {src}: {exc}", file=sys.stderr)
        return 1
    if len(data) > MAX_BYTES:
        print(f"PREDICTED.json is {len(data)} bytes, over the {MAX_BYTES} cap",
              file=sys.stderr)
        return 1
    try:
        doc = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        print(f"PREDICTED.json is not valid UTF-8 JSON: {exc}", file=sys.stderr)
        return 1
    if not isinstance(doc, dict) or "order" not in doc or "receipt" not in doc:
        print("PREDICTED.json must hold {handle, order, receipt}", file=sys.stderr)
        return 1
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "PREDICTED.json").write_bytes(data)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
