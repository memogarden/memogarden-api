"""Span sweep — backfill §15 span sets for artifacts missing them (issue #24).

Timer-driven oneshot (memogarden-span-sweep.timer, minutely): finds live
artifacts whose current content version has no 'ok' span set — never
chunked ('none', the drain-created gap: in-process producers bypass the
/mg maybe_sync hook) or parked ('pending', a failed sync with no retry) —
and runs each through the sync_spans bridge (mark pending → handler
socket → validate → store). Reuses api.artifact_spans.run_sweep verbatim,
which inherits sync_spans' idempotency, so ticks overlap safely with the
/mg hook and restarts resume.

Always exits 0: a pending result is retried next tick, not a failure —
the artifact's belief always outranks reference infrastructure (§15.6
step 4). Runbook: journalctl --user -u memogarden-span-sweep -f
"""

import argparse
import fcntl
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

from api import artifact_spans

# Pin the data dir BEFORE importing-adjacent core access: get_core()
# resolves near-cwd without it (the system service unit sets this env;
# manual runs from a repo cwd would otherwise create/read an empty DB).
os.environ.setdefault(
    "MEMOGARDEN_DATA_DIR", str(Path.home() / ".local/share/memogarden")
)

LOCK_DIR = Path(os.environ["MEMOGARDEN_DATA_DIR"]) / "spans"
LOCK_FILE = LOCK_DIR / "sweep.lock"
BUDGET_S = float(os.environ.get("SPAN_SWEEP_BUDGET_S", "300"))


def log(msg: str) -> None:
    ts = datetime.now(UTC).isoformat(timespec="seconds")
    print(f"[span-sweep {ts}] {msg}", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Backfill §15 span sets for artifacts missing them (the sweep)."
    )
    parser.add_argument(
        "--limit", type=int, default=0, help="stop after N sync attempts (0 = all)"
    )
    parser.add_argument(
        "--budget",
        type=float,
        default=BUDGET_S,
        help=f"wall budget in seconds (default {BUDGET_S}, env SPAN_SWEEP_BUDGET_S)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="print the counts dict as JSON on completion",
    )
    args = parser.parse_args()

    LOCK_DIR.mkdir(parents=True, exist_ok=True)
    with LOCK_FILE.open("a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("sweep already running; skipping tick")
            return 0
        result = artifact_spans.run_sweep(limit=args.limit, budget_s=args.budget, log=log)
    if args.json:
        print(json.dumps(result))

    counts = dict(result)
    counts.pop("elapsed_s", None)
    summary = " ".join(f"{k}={v}" for k, v in counts.items())
    log(f"done: {summary}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
