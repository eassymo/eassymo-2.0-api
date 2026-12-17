"""Run the Actividad background projector (incremental, full, market, or single-group).

Usage:
  python -m scripts.run_activity_projector --mode incremental
  python -m scripts.run_activity_projector --mode full
  python -m scripts.run_activity_projector --mode market
  python -m scripts.run_activity_projector --mode group --group-id <GROUP_ID>
  python -m scripts.run_activity_projector --mode incremental --loop --interval-sec 600
"""

from __future__ import annotations

import argparse
import json
import signal
import sys
import time
from pathlib import Path
from typing import List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.repositories import ActivityRepository as repo
from app.services.activity import projector


def _run_once(mode: str, group_id: Optional[str]) -> dict:
    if mode == "incremental":
        return projector.run_incremental()
    if mode == "full":
        return projector.run_full()
    if mode == "market":
        return projector.run_market()
    if mode == "group":
        if not group_id:
            raise ValueError("--group-id is required when --mode group")
        return projector.recalculate_group(group_id)
    raise ValueError(f"Unsupported mode: {mode}")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Run Actividad background projector")
    parser.add_argument(
        "--mode",
        choices=("incremental", "full", "market", "group"),
        default="incremental",
        help="Projection mode to run",
    )
    parser.add_argument("--group-id", default=None, help="Target group_id for --mode group")
    parser.add_argument("--loop", action="store_true", help="Keep running in a loop until interrupted")
    parser.add_argument(
        "--interval-sec",
        type=int,
        default=None,
        help="Sleep seconds between loop iterations (defaults to ActivitySettings.incremental_interval_min * 60)",
    )
    args = parser.parse_args(argv)

    if args.mode == "group" and not args.group_id:
        parser.error("--group-id is required when --mode group")

    stopping = False

    def _handle_sig(signum, frame):
        nonlocal stopping
        stopping = True

    if args.loop:
        signal.signal(signal.SIGINT, _handle_sig)
        signal.signal(signal.SIGTERM, _handle_sig)

    while True:
        try:
            result = _run_once(args.mode, args.group_id)
            print(json.dumps(result, default=str))
            if not args.loop:
                return 0 if result.get("status") in {"ok", "skipped"} else 1
        except Exception as exc:
            print(json.dumps({"status": "error", "mode": args.mode, "error": str(exc)}), file=sys.stderr)
            if not args.loop:
                return 1

        if stopping:
            return 0

        interval = args.interval_sec
        if interval is None:
            try:
                settings = repo.get_settings()
                interval = int(settings.incremental_interval_min) * 60
            except Exception:
                interval = 600
        interval = max(int(interval), 1)
        for _ in range(interval):
            if stopping:
                return 0
            time.sleep(1)


if __name__ == "__main__":
    raise SystemExit(main())
