# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""State files under .state/ and their commits to main.

A state file holds only what GitHub cannot report. A port has one file per
package, `.state/port/<pkg>.yaml`:

    status: porting
    blocked_on:        # only with blocked-on-dependency
      - shiboken6==6.12.1
    notes: |
      Evidence for the status, handoff for the next worker,
      or the question for the maintainer.

A port that waits for its first worker is `queued`. The orchestrator sets
`porting` when it launches that worker.

A backfill has one file per version, `.state/backfill/<pkg>/<version>.yaml`:

    status: backfilling
    run: 52131435437   # last build run dispatched for this version
    rerun: true        # only when the worker judged that run a runner flake
    blocked_on:        # only with blocked-on-dependency
      - scipy-openblas32==0.3.34.237.2
    notes: |
      Evidence for the status, handoff for the next worker,
      or the question for the maintainer.

A package is named by its normalized PyPI name and a version exactly as
`docs/packages/<pkg>.yaml` writes it. Every function takes a package and an
optional version: without a version it handles the port file of the package,
with one the backfill file of that version. Paths are relative to the
repository root, which is where `python -m pipeline` runs.
"""

import re
import subprocess
from pathlib import Path

import yaml

PORT_DIR = Path(".state/port")
BACKFILL_DIR = Path(".state/backfill")
PORT_STATUSES = (
    "queued",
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
    if version is None:
        return entry if entry.get("status") in PORT_STATUSES else None
    if (
        entry.get("status") in BACKFILL_STATUSES
        # bool is an int, and `run: true` is not a run.
        and type(entry.get("run", 0)) is int
        and type(entry.get("rerun", False)) is bool
    ):
        return entry
    return None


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


def push(message):
    """Commit the .state changes alone and push the commit to main."""
    subprocess.run(["git", "add", "--all", ".state"], check=True)
    staged = subprocess.run(["git", "diff", "--cached", "--quiet"], check=False)
    if staged.returncode == 0:
        return
    subprocess.run(["git", "commit", "--signoff", "--message", message], check=True)
    subprocess.run(["ci_scripts/safe_push_main.sh"], check=True)
