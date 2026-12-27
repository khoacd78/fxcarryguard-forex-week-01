"""Offline sandbox entrypoint for predicted-forex-week-01 (Python 3.13, stdlib only).

Copies PREDICTED.json from /bot/PREDICTED.json to /output/PREDICTED.json so make.fun
can verify the signed bind-by-receipt link to the FXCarryGuard agent on predicted.gg.
The live forex trading bot runs externally via bot.py with no secrets stored in git.
"""

from __future__ import annotations

import os
from pathlib import Path
import sys


def main() -> int:
    bot_dir = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot"))
    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    output_dir.mkdir(parents=True, exist_ok=True)
    src = bot_dir / "PREDICTED.json"
    dst = output_dir / "PREDICTED.json"
    if not src.is_file():
        print(f"Missing bind file: {src}", file=sys.stderr)
        return 1
    try:
        raw = src.read_bytes()
        dst.write_bytes(raw)
    except OSError as exc:
        print(f"Failed copying PREDICTED.json from {bot_dir}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
