#!/usr/bin/env python3
"""Sample the riscv64 runner load for one backfill run.

Usage: runner-load.py <coordination-dir>

Prints one JSON object {"running", "pending", "reserved"} on stdout, plus
"bypass": true while a maintainer-set window is open (see bypass_active).
Counts
the riseproject-dev jobs in the scheduler's usage.json, prunes this run's
reservations (a reservation is dropped once its GitHub run completed or its
run ID appears in a scheduler job URL, because visible jobs are already
counted), and sums the jobs of the remaining ones. Exits non-zero when the
scheduler cannot be read or parsed.
"""
import fcntl
import json
import os
import subprocess
import sys
from datetime import datetime, timezone

USAGE_URL = "https://riseriscvrunnerappqdvknz9s-scheduler.functions.fnc.fr-par.scw.cloud/usage.json"
ENTITY = "riseproject-dev"
REPO = "riseproject-dev/python-wheels"


def run_completed(run_id):
    out = subprocess.run(
        ["gh", "api", f"repos/{REPO}/actions/runs/{run_id}", "-q", ".status"],
        capture_output=True, text=True,
    )
    return out.returncode == 0 and out.stdout.strip() == "completed"


def bypass_active(coordination):
    """True only when <coordination>/load-bypass-until holds an ISO-8601 UTC
    timestamp that is still in the future. Missing, unreadable, unparsable,
    naive or past values mean no bypass (fail closed)."""
    try:
        with open(os.path.join(coordination, "load-bypass-until")) as f:
            text = f.read().strip()
        until = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if until.tzinfo is None:
            return False
        return datetime.now(timezone.utc) < until
    except (OSError, ValueError):
        return False


def main():
    coordination = sys.argv[1]
    raw = subprocess.run(["curl", "-sS", "--max-time", "30", USAGE_URL],
                         check=True, capture_output=True, text=True).stdout
    jobs = json.loads(raw)["jobs"]
    mine = [j for j in jobs if j.get("entity_name") == ENTITY]
    running = sum(1 for j in mine if j.get("status") == "running")
    pending = sum(1 for j in mine if j.get("status") in ("pending", "queued"))
    urls = " ".join(j.get("html_url") or "" for j in jobs)

    path = os.path.join(coordination, "reservations.json")
    lock = os.path.join(coordination, "dispatch.lock")
    if os.path.isdir(lock):
        lock = os.path.join(lock, ".flock")
    reserved = 0
    if os.path.exists(path):
        with open(lock, "a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            with open(path) as f:
                entries = json.load(f)
            kept = []
            for entry in entries:
                run_id = str(entry.get("runId") or entry.get("run_id")
                             or entry.get("databaseId") or "")
                if run_id and (f"/actions/runs/{run_id}/" in urls or run_completed(run_id)):
                    continue
                kept.append(entry)
                reserved += int(entry.get("jobs", 0))
            if kept != entries:
                tmp = path + ".tmp"
                with open(tmp, "w") as f:
                    json.dump(kept, f)
                os.replace(tmp, path)
    result = {"running": running, "pending": pending, "reserved": reserved}
    if bypass_active(coordination):
        result["bypass"] = True
    print(json.dumps(result))


if __name__ == "__main__":
    main()
