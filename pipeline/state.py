# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""State files under .state/ and their commits to main, which GitHub signs.

A state file holds only what GitHub cannot report. A port has one file per
package, `.state/port/<pkg>.yaml`:

    status: porting
    version: 4.4.0     # the version that the port builds, from the triage on
    run: 52163354861   # the build dispatched on the branch, null before a dispatch
    worker: 52462553613  # the worker run that was launched, while it has not completed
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

`version` is the one version that the port builds: the build of its pull
request is dispatched with it, and it is the version that is backfilled once
the pull request is merged, and no other. The final step of the triage writes
it, from the package file it pushes, and only the maintainer changes it
afterwards, to a version that the package file declares on main. A port must
have one: a port that is `triaged` or `porting` becomes `needs-maintainer`
when its file has no `version`, when main does not have its package file, or
when that file does not declare its version. Only a package that was never
triaged has none. A version that YAML would read as a number is quoted:
`version: '1.17'`.

`worker` is the id of the run of the worker that the orchestrator launched
for the package, as GitHub returned it for the dispatch. A file of a version
has one too. The package has a worker while that run has not completed, and
nothing else says that it has one: no tick looks for a worker run that no
state file names. A launch for which GitHub returns no run id makes the
package, or the version, `needs-maintainer`. The orchestrator
writes it right after the launch and removes it once the run has completed,
and the final step of a worker run never writes it. A run that has not
started 15 minutes after its launch is cancelled, when GitHub lets it be,
and makes the package, or the version, `needs-maintainer`. A package with no state file gets one for its triage
worker, with the status `queued`.

A backfill has one file per version, `.state/backfill/<pkg>/<version>.yaml`:

    status: backfilling
    run: 52131435437   # last build run dispatched for this version, null before a dispatch
    worker: 52455322091  # the worker run that was launched, while it has not completed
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

import logging
import random
import re
import subprocess
import time
from pathlib import Path

import yaml

from . import github, signed_push

log = logging.getLogger(__name__)

REPO = "riseproject-dev/python-wheels"
# Pushes of others that a push to main is rebased on before it gives up.
RACES = 5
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
FIELDS = ("status", "version", "run", "worker", "rerun", "blocked_on", "notes")


def normalize(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def path(pkg, version=None):
    if version is None:
        return PORT_DIR / f"{pkg}.yaml"
    return BACKFILL_DIR / pkg / f"{version}.yaml"


def parse(text, port):
    """The state that the text of a state file holds, or None when it is not valid.

    `port` tells whether it is the file of a port or the one of a version.
    """
    try:
        entry = yaml.safe_load(text)
    except yaml.YAMLError:
        return None
    if not isinstance(entry, dict):
        return None
    # An empty `notes:`, `blocked_on:`, `version:` or `worker:` is the same as none.
    for field in ("notes", "blocked_on", "version", "worker"):
        if entry.get(field) is None:
            entry.pop(field, None)
    # `version: 1.10` is the number 1.1, and no version.
    if "version" in entry and not (
        isinstance(entry["version"], str) and entry["version"]
    ):
        return None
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
    if "worker" in entry and type(entry["worker"]) is not int:
        return None
    statuses = PORT_STATUSES if port else BACKFILL_STATUSES
    return entry if entry.get("status") in statuses else None


def read(pkg, version=None):
    """The state of pkg, or of one of its versions, or None without a valid state file."""
    try:
        text = path(pkg, version).read_text()
    except OSError:
        return None
    return parse(text, port=version is None)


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


def put_on_main():
    """Put HEAD on main, on top of what others pushed, and return the commit that main got, or None.

    HEAD is rebased on main whenever main is not under it. A rebase that
    stops on a conflict needs a decision, and is left as it stopped.
    """
    for _ in range(RACES):
        fetched = subprocess.run(
            ["git", "fetch", "--quiet", "origin", "main"], check=False
        )
        if fetched.returncode:
            return None
        base = signed_push.revision("origin/main")
        based = subprocess.run(
            ["git", "merge-base", "--is-ancestor", base, "HEAD"], check=False
        )
        if based.returncode:
            log.warning("HEAD is not on the latest main: rebasing")
            if subprocess.run(["git", "rebase", "origin/main"], check=False).returncode:
                log.error("The rebase on main stopped on a conflict")
                return None
        try:
            return signed_push.push("HEAD", "refs/heads/main", base, [base], REPO)
        except signed_push.Rejected:
            log.warning("main moved while it was pushed: trying again")
        except (signed_push.Error, github.Error) as error:
            log.error("The push to main failed: %s", error)
            return None
    log.error("Gave up the push to main after %d races with other pushes", RACES)
    return None


def push_main(attempts=1):
    """Put HEAD on main, and return the commit that main got for it, or None.

    The commits of HEAD that main does not have are not sent: GitHub creates
    them again, and signs them (signed_push.py). main gets other
    commits than the local ones, with the same content, and HEAD is left on
    the last of them.

    A push gives up after a few races with other pushes. With more than one
    attempt, wait and try again: many workers can end together.
    """
    for attempt in range(attempts):
        if attempt:
            time.sleep(random.uniform(10, 60))
        pushed = put_on_main()
        if pushed:
            # The commit of GitHub has the tree of HEAD: nothing changes in
            # the checkout.
            subprocess.run(["git", "fetch", "--quiet", "origin", "main"], check=False)
            subprocess.run(["git", "reset", "--quiet", "--soft", pushed], check=False)
            return pushed
        # A rebase that stopped would make the next attempt fail too.
        subprocess.run(
            ["git", "rebase", "--abort"], check=False, stderr=subprocess.DEVNULL
        )
    return None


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
        raise RuntimeError(f"the commit `{message}` could not be put on main")
