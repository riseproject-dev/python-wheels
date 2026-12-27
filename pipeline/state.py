# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Per-package state files under .state/port/ and their commits to main.

A state file holds only what GitHub cannot report:

    status: porting
    blocked_on:        # only with blocked-on-dependency
      - shiboken6==6.12.1
    notes: |
      Evidence for the status, handoff for the next worker,
      or the question for the maintainer.

The file name is the normalized PyPI name. Paths are relative to the
repository root, which is where `python -m pipeline` runs.
"""

import re
import subprocess
from pathlib import Path

import yaml

PORT_DIR = Path(".state/port")
STATUSES = (
    "porting",
    "needs-maintainer",
    "blocked-on-dependency",
    "blocked",
    "no-gap",
    "parked",
    "not-applicable",
)


def normalize(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def path(pkg):
    return PORT_DIR / f"{pkg}.yaml"


def read(pkg):
    """The state of pkg, or None when it has no valid state file."""
    try:
        entry = yaml.safe_load(path(pkg).read_text())
    except (OSError, yaml.YAMLError):
        return None
    if isinstance(entry, dict) and entry.get("status") in STATUSES:
        return entry
    return None


def read_all():
    """Every state file by package. An invalid file gets the status `invalid`."""
    return {
        file.stem: read(file.stem) or {"status": "invalid"}
        for file in sorted(PORT_DIR.glob("*.yaml"))
    }


class _Dumper(yaml.SafeDumper):
    pass


# Multi-line notes are written as a block, so the maintainer can edit them.
_Dumper.add_representer(
    str,
    lambda dumper, value: dumper.represent_scalar(
        "tag:yaml.org,2002:str", value, style="|" if "\n" in value else None
    ),
)


def write(pkg, entry):
    PORT_DIR.mkdir(parents=True, exist_ok=True)
    text = yaml.dump(
        entry, Dumper=_Dumper, sort_keys=False, allow_unicode=True, width=1 << 30
    )
    path(pkg).write_text(text)


def push(message):
    """Commit the .state changes alone and push the commit to main."""
    subprocess.run(["git", "add", "--all", ".state"], check=True)
    staged = subprocess.run(["git", "diff", "--cached", "--quiet"], check=False)
    if staged.returncode == 0:
        return
    subprocess.run(["git", "commit", "--signoff", "--message", message], check=True)
    subprocess.run(["ci_scripts/safe_push_main.sh"], check=True)
