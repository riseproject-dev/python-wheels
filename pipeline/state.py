# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""State files under .state/ and their commits to main.

A state file holds only what GitHub cannot report. A port has one file per
package, `.state/port/<pkg>.yaml`:

    status: porting
    run: 52163354861   # the build dispatched on the branch, null before a dispatch
    rerun: true        # only when the worker judged the red runs a runner flake
    blocked_on:        # only with blocked-on-dependency
      - shiboken6==6.12.1
    notes: |
      Evidence for the status, handoff for the next worker,
      or the question for the maintainer.

A port that waits for its triage is `queued`. A triage worker that finds a
port is needed leaves `docs/packages/<pkg>.yaml` and sets `triaged`. The
orchestrator sets `porting` when the package gets a place in the port flow and
its port worker is launched.

A backfill has one file per version, `.state/backfill/<pkg>/<version>.yaml`:

    status: backfilling
    run: 52131435437   # last build run dispatched for this version, null before a dispatch
    rerun: true        # only when the worker judged that run a runner flake
    blocked_on:        # only with blocked-on-dependency
      - scipy-openblas32==0.3.34.237.2
    notes: |
      Evidence for the status, handoff for the next worker,
      or the question for the maintainer.

`run: null` says that the build is wanted and not dispatched yet, and so does
a file with no `run`. A worker never dispatches: the final step of its run
writes `run: null` when it pushed commits, and the orchestrator dispatches the
build once riscv64 jobs leave room for it, then writes the id of the run.

A package is named by its normalized PyPI name and a version exactly as
`docs/packages/<pkg>.yaml` writes it. Every function takes a package and an
optional version: without a version it handles the port file of the package,
with one the backfill file of that version. Paths are relative to the
repository root, which is where `python -m pipeline` runs.

`.state/summary.md` is not a state file. It is the report of the last tick
that ended, the one the orchestrator workflow shows as the summary of its run.
Only a tick writes it, and nothing reads it back.
"""

import random
import re
import subprocess
import time
from pathlib import Path

import yaml

PORT_DIR = Path(".state/port")
BACKFILL_DIR = Path(".state/backfill")
SUMMARY = Path(".state/summary.md")
PORT_STATUSES = (
    "queued",
    "triaged",
    "porting",
    "needs-maintainer",
    "blocked-on-dependency",
    "blocked",
    "no-gap",
    "parked",
    "not-applicable",
)
BACKFILL_STATUSES = (
    "backfilling",
    "needs-maintainer",
    "blocked-on-dependency",
    "blocked",
    "parked",
)
# The order in which a file lists its fields.
FIELDS = ("status", "run", "rerun", "blocked_on", "notes")


def normalize(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def path(pkg, version=None):
    if version is None:
        return PORT_DIR / f"{pkg}.yaml"
    return BACKFILL_DIR / pkg / f"{version}.yaml"


def read(pkg, version=None):
    """The state of pkg, or of one of its versions, or None without a valid state file."""
    try:
        entry = yaml.safe_load(path(pkg, version).read_text())
    except (OSError, yaml.YAMLError):
        return None
    if not isinstance(entry, dict):
        return None
    # An empty `notes:` or `blocked_on:` is the same as none.
    for field in ("notes", "blocked_on"):
        if entry.get(field) is None:
            entry.pop(field, None)
    if not isinstance(entry.get("notes", ""), str) or not (
        isinstance(entry.get("blocked_on", []), list)
        and all(isinstance(item, str) for item in entry.get("blocked_on", []))
    ):
        return None
    if type(entry.get("rerun", False)) is not bool:
        return None
    # bool is an int, and `run: true` is not a run.
    if entry.get("run") is not None and type(entry["run"]) is not int:
        return None
    statuses = PORT_STATUSES if version is None else BACKFILL_STATUSES
    return entry if entry.get("status") in statuses else None


def read_ports():
    """Every port state file by package. An invalid file gets the status `invalid`."""
    return {
        file.stem: read(file.stem) or {"status": "invalid"}
        for file in sorted(PORT_DIR.glob("*.yaml"))
    }


def read_backfills():
    """Every backfill state file by (package, version). An invalid file gets the status `invalid`."""
    backfills = {}
    for file in sorted(BACKFILL_DIR.glob("*/*.yaml")):
        # A version has dots: only the last suffix is not part of it.
        pkg, version = file.parent.name, file.name.removesuffix(".yaml")
        backfills[pkg, version] = read(pkg, version) or {"status": "invalid"}
    return backfills


class _Dumper(yaml.SafeDumper):
    pass


# Multi-line notes are written as a block, so the maintainer can edit them.
_Dumper.add_representer(
    str,
    lambda dumper, value: dumper.represent_scalar(
        "tag:yaml.org,2002:str", value, style="|" if "\n" in value else None
    ),
)


def write(pkg, entry, version=None):
    file = path(pkg, version)
    file.parent.mkdir(parents=True, exist_ok=True)
    ordered = {field: entry[field] for field in FIELDS if field in entry}
    ordered.update(entry)
    text = yaml.dump(
        ordered, Dumper=_Dumper, sort_keys=False, allow_unicode=True, width=1 << 30
    )
    file.write_text(text)


def delete(pkg, version=None):
    path(pkg, version).unlink()


def push_main(attempts=1):
    """Push HEAD to main, and return whether main has it.

    safe_push_main.sh gives up after a few races with other pushes. With more
    than one attempt, wait and run it again: many workers can end together.
    """
    for attempt in range(attempts):
        if attempt:
            time.sleep(random.uniform(10, 60))
        if (
            subprocess.run(["ci_scripts/safe_push_main.sh"], check=False).returncode
            == 0
        ):
            return True
        # A rebase that stopped would make the next attempt fail too.
        subprocess.run(
            ["git", "rebase", "--abort"], check=False, stderr=subprocess.DEVNULL
        )
    return False


def push(message, attempts=1):
    """Commit the .state changes alone and push the commit to main.

    Without a change there is no commit and no push. The orchestrator runs on
    every push to main that changes more than the summary: a tick that pushed
    a state file with nothing to record would raise the next one forever.
    """
    subprocess.run(["git", "add", "--all", ".state"], check=True)
    staged = subprocess.run(["git", "diff", "--cached", "--quiet"], check=False)
    if staged.returncode == 0:
        return
    subprocess.run(["git", "commit", "--signoff", "--message", message], check=True)
    if not push_main(attempts):
        raise subprocess.CalledProcessError(1, "ci_scripts/safe_push_main.sh")
