# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""One tick of the package porting pipeline.

A tick observes GitHub, the dashboard and the versions that main declares. It
then builds and merges the package pull requests of the bot, follows the build
of every version being backfilled, clears the dependency blocks that are
resolved, launches workers, declares the versions that upstream released and
records what else PyPI changed, queues backfill builds, reports and pushes the
state changes with its report, which it leaves in `.state/summary.md`. It
keeps nothing between runs: what is not in `.state/` is read live, and the
report is never read back. What GitHub, PyPI, the RISE registry and the
dashboard answer goes through one HTTP cache, which the orchestrator workflow
keeps from one tick to the next. GitHub is asked every time whether its answer
still holds: see `github.py`.

There are two flows. A port adds a package that main does not build. A triage
worker decides whether the package needs a port and, when it does, leaves
`docs/packages/<pkg>.yaml`, which goes to main alone. A port worker then
develops the build workflow on `package/<pkg>`. The pull request builds nothing
by itself, because main already declares the version: the tick dispatches the
build of the version of the port on the branch, and merges once that build is
green. That version is the `version` of the state file of the port. A backfill
builds one pending version of a package that main builds: the tick dispatches
its build workflow, and a worker session runs only when that build fails. The
version of a port that was just merged is backfilled at once, and so is the
newest version of a package that main builds and that has no published version
yet. A version that a
blocked package waits for, and that main does not declare, is backfilled too:
a worker session declares it first. One that main declares and that is
pending gets a state file, so that its build comes before the versions that
block nothing. A package that a blocked package waits for, and that main does
not build, is triaged whether the dashboard lists it or not.

Every build is dispatched by a tick, and only while fewer than MAX_JOBS riscv64
jobs of the repository are queued or in progress, as GitHub lists them. A build
that ended holds nothing, whatever its result, and neither does a port or a
version that waits for a worker. A build that is wanted and not dispatched yet
has `run: null` in its state file: a later tick dispatches it.

GH_TOKEN must hold a token of the riseproject-dev App: a merge, a push or a
dispatch made with GITHUB_TOKEN raises no events, so CI and publishing would
not start.
"""

import datetime
import functools
import json
import logging
import re
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from urllib.parse import quote

import yaml
from packaging.utils import InvalidWheelFilename, parse_wheel_filename
from packaging.version import InvalidVersion, Version

from . import github, state, upstream

sys.path.append(str(Path(__file__).resolve().parent.parent / "ci_scripts"))
import pending_versions

log = logging.getLogger(__name__)

REPO = state.REPO
BOT = "riseproject-dev[bot]"
TRIAGE_WORKFLOW = "triage-worker.yml"
PORT_WORKFLOW = "port-worker.yml"
BACKFILL_WORKFLOW = "backfill-worker.yml"
# Port packages in flight. The backfill flow has no such limit: it starts
# versions until MAX_JOBS riscv64 jobs are queued or in progress.
MAX_PORTS = 8
# No build is dispatched and no failed job is rerun once that many riscv64
# jobs of the repository are queued or in progress. The last build dispatched
# can take the total over it. A place in the port flow does not depend on it.
MAX_JOBS = 55
# The statuses of a run that has not completed.
UNFINISHED = ("queued", "in_progress", "requested", "waiting", "pending")
# Triage workers that are queued or running at a time. A tick runs on every
# push to main, so a number for each tick would limit nothing. A triage holds
# no place and no job.
MAX_TRIAGES = 50
# Reruns of the failed jobs of one run that a worker can ask for with
# `rerun: true`. A run that was rerun that many times is no longer rerun.
MAX_RERUNS = 3
# How long a worker run that was launched can wait before it starts. One that
# waits longer is given up, and a tick launches another worker in its place:
# GitHub did not start it.
WORKER_START = datetime.timedelta(minutes=5)
# The statuses of the state files, as the report groups them.
STATUS_GROUPS = {
    "Needs you": ("needs-maintainer",),
    "Moving": ("backfilling", "porting", "triaged", "queued"),
    "Waiting": ("blocked", "blocked-on-dependency"),
    "Closed": ("parked", "no-gap", "not-applicable"),
}
DASHBOARD_URL = f"https://raw.githubusercontent.com/{REPO}/refs/heads/gh-pages/dashboard/results.json"
RISE_INDEX = "https://pypi.riseproject.dev/simple"
# Packages that one workflow builds together. They count as one package, named
# after the workflow: one dispatch covers the same version of all of them.
SHARED_WORKFLOWS = {
    "polars-runtime": (
        "polars-runtime-32",
        "polars-runtime-64",
        "polars-runtime-compat",
    ),
}
# The port statuses the orchestrator acts on: `queued` until a triage worker
# handled the package, `triaged` while it waits for a place in the port flow,
# `porting` from then on.
ACTIVE = ("queued", "triaged", "porting")
# A package holds its other versions back while one of them has such a status.
HOLDING = ("backfilling", "needs-maintainer", "blocked-on-dependency")
# The port statuses that the pull request of the port shows as a label of the
# same name. The repository has these labels.
STATUS_LABELS = ("blocked", "blocked-on-dependency", "needs-maintainer")
# The order of the rows of the report, by status: what waits for the
# maintainer, then what runs, then what waits for something else. The statuses
# that the orchestrator skips follow, and a row with no state file comes last.
# A row whose state file the tick deleted, because its package is ported or
# its version is published, comes before every other.
REPORT_ORDER = (
    "needs-maintainer",
    "backfilling",
    "porting",
    "blocked-on-dependency",
    "triaged",
    "queued",
    "blocked",
    "parked",
    "no-gap",
    "not-applicable",
)


def fetch(url):
    """The body of url, through the HTTP cache. A failed request or an error status raises an OSError."""
    return github.fetch(url).content.decode()


def members(pkg):
    """The docs/packages names that the build workflow of pkg builds."""
    return SHARED_WORKFLOWS.get(pkg, (pkg,))


def build_package(name):
    """The package whose build workflow builds the docs/packages name."""
    for pkg, names in SHARED_WORKFLOWS.items():
        if name in names:
            return pkg
    return name


def port_file(pkg):
    """Whether main has the docs/packages file of a package that it does not build yet.

    A triage worker left it for the port of pkg: none of its versions is
    published and no build-<pkg>.yml builds it. A file with a published
    version and no workflow of that name is a package that main builds
    otherwise.
    """
    file = Path(f"docs/packages/{pkg}.yaml")
    if not file.exists() or Path(f".github/workflows/build-{pkg}.yml").exists():
        return False
    try:
        data = yaml.safe_load(file.read_text()) or {}
    except yaml.YAMLError:
        return False
    versions = data.get("versions") if isinstance(data, dict) else None
    return not any(
        isinstance(entry, dict) and "tag" in entry for entry in versions or []
    )


def is_port(pkg):
    """Whether pkg is still to be ported.

    Main has no workflow that builds it, and no docs/packages file for it
    other than the one a triage worker left for its port.
    """
    if Path(f".github/workflows/build-{build_package(pkg)}.yml").exists():
        return False
    return all(
        port_file(name) or not Path(f"docs/packages/{name}.yaml").exists()
        for name in members(pkg)
    )


@functools.cache
def matrix(name):
    """The versions of docs/packages/<name>.yaml, each with the rows of its setup matrix.

    A row is one riscv64 job of the build of the version, whether its target
    is published or not: a build makes them all. Nothing when main has no
    such file or pending_versions.py rejects it.
    """
    # load_versions exits on a file it rejects, and anything can raise on a
    # file whose structure it does not expect.
    try:
        entries = pending_versions.load_versions(name)
        selected = {str(entry["version"]) for entry in entries}
        rows, _ = pending_versions.python_matrix(name, entries, selected)
    except (SystemExit, Exception):  # noqa: BLE001
        return {}
    return {
        version: [row for row in rows if row["version"] == version]
        for version in selected
    }


def version_jobs(name):
    """The riscv64 jobs that a build of each version of docs/packages/<name>.yaml queues."""
    return {version: len(rows) for version, rows in matrix(name).items()}


@functools.cache
def declarable(name, version):
    """The rows of the setup matrix that a version would have once docs/packages/<name>.yaml declares it.

    They are the rows of the targets that a declaration gives it: the ones
    that upstream does not ship for riscv64. Nothing when main has no such
    file, when PyPI does not know the version or when it cannot be declared.
    """
    file = Path(f"docs/packages/{name}.yaml")
    if not version or not file.exists():
        return []
    info = upstream.pypi(name)
    if info is None or version not in info.get("releases", {}):
        return []
    # Anything can raise on a file or an answer whose structure is not expected.
    try:
        text, _ = upstream.check_versions.declare_in_text(file.read_text(), [version], info)
        entries = [
            entry
            for entry in yaml.safe_load(text)["versions"]
            if str(entry["version"]) == version
        ]
        rows, _ = pending_versions.python_matrix(name, entries, {version})
    except (SystemExit, Exception):  # noqa: BLE001
        return []
    return rows


def interpreters(pkg, version):
    """The (interpreter, platform) pairs that a build of a version of pkg runs on.

    It is one pair per row of the setup matrix, such as `("cp314t",
    "musllinux")`. An ABI3 target counts as the interpreter that builds it.
    For a version that main does not declare yet, they are the rows that its
    declaration would give. Nothing when neither is known.
    """
    return frozenset(
        (row["python"], row["platform"])
        for name in members(pkg)
        for row in matrix(name).get(version) or declarable(name, version)
    )


def jobs(pkg, version=None):
    """The riscv64 jobs of one version of pkg, or of every version its files declare."""
    return sum(
        count
        for name in members(pkg)
        for declared, count in version_jobs(name).items()
        if version in (None, declared)
    )


def newest_first(versions):
    def key(version):
        try:
            return 1, Version(version)
        except InvalidVersion:
            return 0, version

    return sorted(versions, key=key, reverse=True)


def buildable(entry):
    """Whether a build can publish a file that a pending version waits for.

    It cannot when every target without a published file is one that the
    CPython floor excludes: no build has a job for such a target.
    """
    missing = [
        item["python"] for item in entry.get("files") or [] if "filename" not in item
    ]
    return "tag" not in entry or any(
        pending_versions.apply_floor(target) is not None for target in missing
    )


def released(pkg):
    """Whether RISE published a version of pkg: a docs/packages file of it has a version with a `tag`."""
    for name in members(pkg):
        try:
            data = yaml.safe_load(Path(f"docs/packages/{name}.yaml").read_text())
            if any("tag" in entry for entry in data.get("versions") or []):
                return True
        except (OSError, yaml.YAMLError, AttributeError, TypeError):
            continue
    return False


def tracked_versions():
    """What main declares for the packages that have a build workflow.

    Returns three values. `declared` maps a docs/packages name to its versions
    and whether each is pending. `pending` maps a package to its pending
    versions, from the newest to the oldest, and to the riscv64 jobs that a
    build of each one queues, which is 0 for a version no build can finish.
    `unreadable` lists the docs/packages names that pending_versions.py
    rejects; their packages are in neither mapping.
    """
    declared, jobs, unreadable = {}, {}, []
    for file in sorted(Path("docs/packages").glob("*.yaml")):
        name = file.stem
        pkg = build_package(name)
        if not Path(f".github/workflows/build-{pkg}.yml").exists():
            continue
        # load_versions exits on a file it rejects, and anything can raise on
        # a file whose structure it does not expect.
        try:
            entries = pending_versions.load_versions(name)
            versions = {
                str(entry["version"]): pending_versions.is_pending(entry)
                for entry in entries
            }
            selected = {version for version, waits in versions.items() if waits}
            matrix, _ = pending_versions.python_matrix(name, entries, selected)
            finishable = {
                str(entry["version"]) for entry in entries if buildable(entry)
            }
        except (SystemExit, Exception):  # noqa: BLE001
            unreadable.append(name)
            continue
        declared[name] = versions
        rows = Counter(row["version"] for row in matrix if row["version"] in finishable)
        for version in selected:
            jobs.setdefault(pkg, Counter())[version] += rows[version]
    for name in unreadable:
        jobs.pop(build_package(name), None)
        for member in members(build_package(name)):
            declared.pop(member, None)
    pending = {
        pkg: {version: counts[version] for version in newest_first(counts)}
        for pkg, counts in jobs.items()
    }
    return declared, pending, unreadable


def pending_now(pkg):
    """The versions of pkg that are pending on main as it is now, which can be ahead of the checkout."""
    subprocess.run(["git", "fetch", "--quiet", "origin", "main"], check=True)
    versions = set()
    for name in members(pkg):
        shown = subprocess.run(
            ["git", "show", f"FETCH_HEAD:docs/packages/{name}.yaml"],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        try:
            entries = (yaml.safe_load(shown.stdout) or {}).get("versions") or []
        except yaml.YAMLError:
            continue
        versions.update(
            str(entry.get("version"))
            for entry in entries
            if pending_versions.is_pending(entry)
        )
    return versions


def pending_on_main(pkg, version):
    """Whether version is pending on main as it is now."""
    return version in pending_now(pkg)


def left_pending(pkg, port, version=None):
    """The version that a pull request merged just now left pending on main, in a list.

    A merge builds nothing, so that version waits for a build. For a port it
    is `version`, the version that the port was made on and that the build of
    its pull request built, and never another one: nothing is left when main
    does not have it pending. For a package that main already built it is
    the newest version that the pull request added: one that the checkout
    declares was pending before, and has its turn like any other pending
    version.
    """
    pkg = build_package(pkg)
    pending = pending_now(pkg)
    if port:
        return [version] if version in pending else []
    known = set()
    for name in members(pkg):
        try:
            data = yaml.safe_load(Path(f"docs/packages/{name}.yaml").read_text())
        except (OSError, yaml.YAMLError):
            continue
        known.update(str(entry.get("version")) for entry in data.get("versions") or [])
    return newest_first(pending - known)[:1]


def active_workers(launched):
    """The worker runs that have not completed, by package.

    `launched` maps the id of a worker run that a state file has in `worker`
    to its (package, version): that is the worker of that package for as long
    as the run has not completed. Nothing else tells that a package has a
    worker: GitHub is asked for each of these runs by its id, and never for
    the list of the worker runs. A worker that no state file names, such as
    one dispatched by hand, is not seen.

    Each run gets a `workflow` key and a `version` key, which is None for a
    triage and for a port.
    """
    workers = {}
    for run_id, (pkg, version) in launched.items():
        try:
            run = github.get(f"repos/{REPO}/actions/runs/{run_id}")
        except github.Error as error:
            # A run that GitHub no longer has is over. Any other failure says
            # nothing: the package keeps its worker until a later tick can
            # read the run.
            if " 404 " in f" {error} ":
                continue
            run = {"id": run_id, "status": "queued", "path": "", "html_url": ""}
        if run["status"] != "completed":
            workflow = Path(run["path"].partition("@")[0]).name
            workers[pkg] = {**run, "workflow": workflow, "version": version}
    return workers


def live_jobs():
    """The riscv64 jobs that are queued or in progress, by run that has not completed.

    It covers every run of the repository but the worker runs, which have no
    riscv64 job. A run maps to None while it has no riscv64 job at all: its
    setup job has not ended, so GitHub has not created the jobs of its matrix.
    """
    workers = (TRIAGE_WORKFLOW, PORT_WORKFLOW, BACKFILL_WORKFLOW)
    live = {}
    for status in UNFINISHED:
        for run in github.get_all(
            f"repos/{REPO}/actions/runs?status={status}&per_page=100", "workflow_runs"
        ):
            if Path(run["path"].partition("@")[0]).name in workers:
                continue
            riscv64 = [
                job
                for job in github.get_all(
                    f"repos/{REPO}/actions/runs/{run['id']}/jobs?per_page=100", "jobs"
                )
                if any("riscv" in label for label in job["labels"])
            ]
            live[run["id"]] = (
                sum(job["status"] != "completed" for job in riscv64)
                if riscv64
                else None
            )
    return live


def bot_prs():
    """The open pull requests of the bot on package/<pkg> branches of this repository, by package."""
    return {
        pr["head"]["ref"].removeprefix("package/"): pr
        for pr in github.get_all(f"repos/{REPO}/pulls?state=open&per_page=100")
        if pr["user"]["login"] == BOT
        and pr["head"]["ref"].startswith("package/")
        # head.repo is null once the fork a pull request came from is deleted.
        and (pr["head"]["repo"] or {}).get("full_name") == REPO
    }


def head_runs(sha):
    """Every workflow run on sha."""
    return github.get_all(
        f"repos/{REPO}/actions/runs?head_sha={sha}&per_page=100", "workflow_runs"
    )


def built(pkg, runs):
    """Whether a build of pkg that was dispatched on the commit of those runs succeeded.

    The run that a pull request raises does not count: it builds no version
    that the base of the pull request already declares.
    """
    return any(
        run["path"].partition("@")[0] == f".github/workflows/build-{pkg}.yml"
        and run["event"] == "workflow_dispatch"
        and run["conclusion"] == "success"
        for run in runs
    )


def checks_of(runs):
    """The newest run of each workflow among the runs of a commit."""
    newest = {}
    for run in runs:
        previous = newest.get(run["workflow_id"])
        if previous is None or run["id"] > previous["id"]:
            newest[run["workflow_id"]] = run
    # GitHub records a failed run with no jobs for a workflow that does not
    # apply to the pull request. It is not a check.
    return [
        run
        for run in newest.values()
        if run["status"] != "completed"
        or github.get(f"repos/{REPO}/actions/runs/{run['id']}/jobs?per_page=1")[
            "total_count"
        ]
    ]


def failed_runs(checks):
    """The runs that make those checks red."""
    return [
        run
        for run in checks
        if run["status"] == "completed"
        and run["conclusion"] not in ("success", "skipped")
    ]


def check_state(checks):
    """`green`, `red` or `running`, from the checks of a commit."""
    if not checks or any(run["status"] != "completed" for run in checks):
        return "running"
    return "red" if failed_runs(checks) else "green"


def has_new_feedback(pr):
    """Whether a non-bot user commented or reviewed after the head commit."""
    number = pr["number"]
    commit = github.get(f"repos/{REPO}/commits/{pr['head']['sha']}")["commit"]
    since = commit["committer"]["date"]
    for path, date in (
        (f"issues/{number}/comments", "created_at"),
        (f"pulls/{number}/comments", "created_at"),
        (f"pulls/{number}/reviews", "submitted_at"),
    ):
        for item in github.get_all(f"repos/{REPO}/{path}?per_page=100"):
            # A pending review has no submitted_at.
            if item["user"]["type"] != "Bot" and (item.get(date) or "") > since:
                return True
    return False


def merge(pr):
    """Mark the pull request ready and squash-merge the head its checks ran on.

    Returns False when GitHub rejects it; the next tick tries again. The
    repository deletes the head branch of a merged pull request by itself.
    """
    try:
        if pr["draft"]:
            # The REST API cannot mark a pull request ready.
            github.graphql(
                "mutation($id: ID!) {"
                " markPullRequestReadyForReview(input: {pullRequestId: $id})"
                " { pullRequest { isDraft } } }",
                id=pr["node_id"],
            )
        github.put(
            f"repos/{REPO}/pulls/{pr['number']}/merge",
            merge_method="squash",
            sha=pr["head"]["sha"],
        )
    except github.Error:
        return False
    return True


def label(pr, status, push):
    """Give the pull request of a port the label of its status, and no other status label.

    A port that is `blocked`, `blocked-on-dependency` or `needs-maintainer` has
    the label of that name, and loses it once it has another status. Any
    other label is left alone. Returns what was done, for the report, or None
    when nothing was. A change that GitHub refuses is made again by the next
    tick.
    """
    had = {item["name"] for item in pr["labels"]} & set(STATUS_LABELS)
    wanted = {status} & set(STATUS_LABELS)
    if had == wanted:
        return None
    labels = f"repos/{REPO}/issues/{pr['number']}/labels"
    if push:
        try:
            if wanted - had:
                github.post(labels, labels=sorted(wanted - had))
            for name in sorted(had - wanted):
                github.call("DELETE", f"{labels}/{quote(name)}")
        except github.Error:
            return "label change refused"
    done = [f"labelled `{name}`" for name in sorted(wanted - had)]
    done += [f"label `{name}` removed" for name in sorted(had - wanted)]
    return ("" if push else "would be ") + ", ".join(done)


def requirement(entry):
    """The normalized name and the version, or None, of a blocked_on entry."""
    name, _, version = (part.strip() for part in entry.partition("=="))
    return state.normalize(name), version or None


def installs(filename, python, platform):
    """Whether a wheel installs on a riscv64 interpreter, such as `cp314t`, of a platform.

    A riscv64 wheel does when it is one of that interpreter, or an ABI3 wheel
    of that CPython release or of an older one, which no free-threaded
    interpreter installs, or a `py3-none` wheel of that platform, which holds
    no extension module and still has to be built for riscv64. A
    `py3-none-any` wheel installs everywhere: it needs no port.
    """
    try:
        tags = parse_wheel_filename(filename)[3]
    except (InvalidWheelFilename, InvalidVersion):
        return False
    minor = int(python.removeprefix("cp3").removesuffix("t"))
    for tag in tags:
        built_for = re.fullmatch(r"(cp|py)3(\d*)", tag.interpreter)
        if built_for is None or int(built_for[2] or 0) > minor:
            continue
        pure = tag.abi == "none" and built_for[1] == "py"
        if pure and tag.platform == "any":
            return True
        if not (tag.platform.startswith(platform) and tag.platform.endswith("riscv64")):
            continue
        if pure:
            return True
        if tag.abi == python and tag.interpreter == python.removesuffix("t"):
            return True
        if tag.abi == "abi3" and built_for[1] == "cp" and not python.endswith("t"):
            return True
    return False


def available(entry, declared, needs=()):
    """Whether a blocked_on entry no longer blocks.

    The entry is a PyPI name with an optional `==version`. When main declares
    that version of that package, it is not available while it is pending.
    Otherwise it is available with riscv64 wheels on PyPI or on the RISE
    registry: a name alone asks for the latest PyPI release or any release on
    the RISE registry. A `py3-none-any` wheel counts as one: it needs no
    port. A `py3-none` wheel of another architecture does not.

    `needs` holds the (interpreter, platform) pairs that the build of what
    waits runs on. Every one of them must have a wheel that it installs: a
    version that has manylinux wheels only is not available to a build that
    has a musllinux job. With no `needs`, because main has no package file
    for what waits, one riscv64 wheel is enough, and so is a version that
    main declares and that is not pending.
    """
    name, version = requirement(entry)
    if version in declared.get(name, {}):
        if declared[name][version]:
            return False
        if not needs:
            return True
    files = []
    try:
        release = json.loads(
            fetch(
                f"https://pypi.org/pypi/{name}/{version + '/' if version else ''}json"
            )
        )
        files += [file["filename"] for file in release["urls"]]
    except OSError:
        pass
    try:
        files += re.findall(r">([^<>]+\.whl)<", fetch(f"{RISE_INDEX}/{name}/"))
    except OSError:
        pass
    files = [
        file
        for file in files
        if file.endswith(("riscv64.whl", "-none-any.whl"))
        and (not version or file.split("-")[1] == version)
    ]
    if not needs:
        return bool(files)
    return all(any(installs(file, *need) for file in files) for need in needs)


def wanted_versions(entries, declared):
    """The versions that main has to declare, with what each one blocks.

    `entries` lists a name, a state file and the (interpreter, platform)
    pairs that its build runs on. A version is wanted when a `blocked_on`
    entry of a `blocked-on-dependency` file names it exactly, main builds its
    package, no docs/packages file of that package declares it, and it is not
    available to that build: see `available`. The result maps a (package,
    version) pair to the sorted names of the state files that wait for it.
    """
    wanted = {}
    for blocked, entry, needs in entries:
        if entry.get("status") != "blocked-on-dependency":
            continue
        for item in entry.get("blocked_on") or []:
            name, version = requirement(item)
            pkg = build_package(name)
            if (
                version
                and name in declared
                and not any(
                    version in declared.get(member, {}) for member in members(pkg)
                )
                and not available(item, declared, needs)
            ):
                wanted.setdefault((pkg, version), set()).add(blocked)
    return {key: sorted(blocked) for key, blocked in wanted.items()}


def named(entries):
    """What the `blocked-on-dependency` files wait for, one item per `blocked_on` entry.

    `entries` is the list that `wanted_versions` takes. An item holds the name
    of the file that waits, its `blocked_on` entry and the (interpreter,
    platform) pairs of its build.
    """
    return [
        (blocked, item, needs)
        for blocked, entry, needs in entries
        if entry.get("status") == "blocked-on-dependency"
        for item in entry.get("blocked_on") or []
    ]


def awaited_versions(entries, pending, taken):
    """The pending versions that a blocked package waits for and that get a state file.

    A `blocked_on` entry names such a version exactly, and a build can finish
    it. `pending` is the one of `tracked_versions`. `taken` holds the
    packages whose files the orchestrator leaves alone, and the versions that
    have a state file. Every other version that is waited for gets a file,
    whatever else its package has in flight: what waits for it would wait
    for ever behind a version that is itself blocked. The result maps a
    (package, version) pair to the sorted names of the state files that wait
    for it.
    """
    filed = {}
    for blocked, item, _ in named(entries):
        name, version = requirement(item)
        pkg = build_package(name)
        if (
            version
            and pending.get(pkg, {}).get(version)
            and pkg not in taken
            and (pkg, version) not in taken
        ):
            filed.setdefault((pkg, version), set()).add(blocked)
    return {key: sorted(blocked) for key, blocked in filed.items()}


def awaited_packages(entries, declared, known):
    """The packages that a blocked package waits for and that no one has looked at.

    A `blocked_on` entry names such a package, with or without a version. It
    is not available to what waits, main does not build it, and it has no
    port state file: `known` holds the packages that have one, which are
    left alone whatever their status. Nothing else would have it triaged
    when the dashboard does not list it. The result maps a package to the
    sorted `blocked_on` entries that name it, each with the name of the
    state file that waits.
    """
    awaited = {}
    for blocked, item, needs in named(entries):
        name = requirement(item)[0]
        if (
            name not in known
            and name not in declared
            and is_port(name)
            and not available(item, declared, needs)
        ):
            awaited.setdefault(name, set()).add((item, blocked))
    return {name: sorted(waiting) for name, waiting in awaited.items()}


def launch_worker(pkg, version=None, triage=False):
    """Dispatch a worker: the triage or the port of pkg, or the repair of one of its versions.

    Returns the id of its run, or None when the response of GitHub has none.
    """
    workflow = TRIAGE_WORKFLOW if triage else PORT_WORKFLOW
    inputs = {"package": pkg}
    if version:
        workflow = BACKFILL_WORKFLOW
        inputs["version"] = version
    response = github.post(
        f"repos/{REPO}/actions/workflows/{workflow}/dispatches",
        ref="main",
        inputs=inputs,
    )
    run = response.get("workflow_run_id") if isinstance(response, dict) else None
    return run if type(run) is int else None


def dispatch_build(pkg, version):
    """Dispatch the build of one exact version on main and return the id of the run.

    Returns None when GitHub accepted the dispatch and its response has no run
    id.
    """
    response = github.post(
        f"repos/{REPO}/actions/workflows/build-{pkg}.yml/dispatches",
        ref="main",
        inputs={"version": version, "cancel-in-progress": "false"},
    )
    run = response.get("workflow_run_id") if isinstance(response, dict) else None
    return run if type(run) is int else None


def dispatch_pr_build(pkg, version):
    """Dispatch the build of one exact version of pkg on the branch of its pull request.

    GitHub knows the workflow from the run that the pull request raised. A run
    on an older commit of the branch is of no use: this one cancels it.
    Returns the id of the run, or None when the response of GitHub has none.
    """
    response = github.post(
        f"repos/{REPO}/actions/workflows/build-{pkg}.yml/dispatches",
        ref=f"package/{pkg}",
        inputs={"version": version, "cancel-in-progress": "true"},
    )
    run = response.get("workflow_run_id") if isinstance(response, dict) else None
    return run if type(run) is int else None


def pr_build(pkg, runs):
    """The newest build run of pkg among the runs of the head commit of its pull request, or None.

    For a port it is a build that a tick dispatched on the branch, with the
    version of the port: the run that its pull request raised builds nothing.
    For a package that main already builds it is the run that the pull
    request raised.
    """
    event = "workflow_dispatch" if port_file(pkg) else "pull_request"
    builds = [
        run
        for run in runs
        if run["path"].partition("@")[0] == f".github/workflows/build-{pkg}.yml"
        and run["event"] == event
    ]
    return max(builds, key=lambda run: run["id"], default=None)


def build_run(run):
    """The build run with that id, or None when GitHub does not return it."""
    try:
        return github.get(f"repos/{REPO}/actions/runs/{run}")
    except github.Error:
        return None


def build_active(pkg):
    """Whether a run of the build workflow of pkg is queued or in progress on main."""
    runs = github.get(
        f"repos/{REPO}/actions/workflows/build-{pkg}.yml/runs?branch=main&per_page=20"
    )
    return any(run["status"] != "completed" for run in runs["workflow_runs"])


def rerun_failed_jobs(run):
    github.post(f"repos/{REPO}/actions/runs/{run}/rerun-failed-jobs")


def tick(push):
    """Run one tick and return its report. Without push, change nothing.

    With push, the report is also left in `.state/summary.md` on main.
    """
    # 1. Observe
    prs = bot_prs()
    ports = state.read_ports()
    backfills = state.read_backfills()
    # A state file names the worker run that was launched for it. Its package
    # has that worker until the run has completed, and the file loses the
    # field then.
    launched = {
        entry["worker"]: (pkg, None) for pkg, entry in ports.items() if "worker" in entry
    } | {
        entry["worker"]: key for key, entry in backfills.items() if "worker" in entry
    }
    workers = active_workers(launched)
    now = datetime.datetime.now(datetime.UTC)
    for run_id, (pkg, version) in launched.items():
        run = workers.get(pkg, {})
        entries, key = (backfills, (pkg, version)) if version else (ports, pkg)
        entry = {
            field: value for field, value in entries[key].items() if field != "worker"
        }
        if run.get("id") != run_id:
            # The run has completed: the file no longer names it.
            pass
        elif (
            run["status"] not in ("in_progress", "pending")
            and "created_at" in run
            and now - datetime.datetime.fromisoformat(run["created_at"]) > WORKER_START
        ):
            # GitHub did not start the run: nothing says that it ever will.
            # That run is no longer the worker of the package, which keeps
            # its status, so this tick launches another worker for it. A run
            # that is `pending` waits for its turn in its concurrency group:
            # it is left alone, or a second one would wait behind it. The
            # run is cancelled, so that it does not start later next to the
            # new one. A cancel that GitHub refuses changes nothing here.
            del workers[pkg]
            if push:
                try:
                    github.post(f"repos/{REPO}/actions/runs/{run_id}/cancel")
                except github.Error as error:
                    log.warning("Worker run %s was not cancelled: %s", run_id, error)
            log.warning(
                "The worker run of %s that was launched at %s had not started "
                "after %d minutes: %s",
                " ".join(filter(None, (pkg, version))),
                run["created_at"],
                WORKER_START.total_seconds() // 60,
                run["html_url"],
            )
        else:
            continue
        entries[key] = entry
        if push:
            state.write(pkg, entry, version)
    dashboard = json.loads(fetch(DASHBOARD_URL))["data"]
    declared, pending, unreadable = tracked_versions()

    builds = {}  # port package -> the build run of its pull request, for the report
    runs = {}  # (package, version) -> its build run, when it was read
    actions = {}  # package or (package, version) -> what this tick did, for the report
    finished = set()  # the keys of `actions` whose state file this tick deleted
    repairs = []  # port packages in flight that want a worker
    fixes = []  # versions that want a worker
    reruns = []  # versions that want a rerun of the failed jobs of their run
    dispatches = []  # versions that want a dispatch of their build
    port_builds = []  # port packages that want a dispatch of the build of their branch
    port_reruns = {}  # port package -> the red runs whose failed jobs it wants rerun
    launches = []  # (package, version or None, whether it is a triage) of the workers to launch
    merged = {}  # port package whose pull request this tick merged -> the version of the port
    published = []  # versions that the merges of this tick left pending, which want their build
    in_flight = set()  # port packages in flight
    wanted = {}  # (package, version) that main has to declare -> what waits for it
    live = {}  # run that has not completed -> its riscv64 jobs queued or in progress
    total = 0  # riscv64 jobs of the repository that are queued or in progress

    def status(pkg):
        """The port status of pkg. An open pull request with no state file is a port in flight."""
        return ports.get(pkg, {}).get("status", "porting" if pkg in prs else None)

    def busy(pkg):
        """Whether a worker runs for pkg, or this tick launches one."""
        return build_package(pkg) in workers or any(
            pkg == name for name, _, _ in launches
        )

    def save(key, entry):
        backfills[key] = entry
        if push:
            state.write(key[0], entry, key[1])

    def forget(key, action):
        del backfills[key]
        finished.add(key)
        actions[key] = action
        if push:
            state.delete(*key)

    def unsettled(pkg):
        """Why the port of pkg cannot go on, or None when it can.

        A port builds one exact version: the `version` of its state file,
        which the package file of main has to declare. Nothing stands in for
        a version that is missing.
        """
        version = ports.get(pkg, {}).get("version")
        file = f"docs/packages/{pkg}.yaml"
        if not port_file(pkg):
            return (
                f"{file} is not on main. A port needs the package file that a "
                "triage leaves there, and the `version` of it that it builds."
            )
        if version is None:
            return (
                "The state file has no `version`. Set it to the version to "
                f"port, which {file} has to declare on main."
            )
        if version not in version_jobs(pkg):
            return (
                f"{file} does not declare {version}, the `version` of the port, "
                "on main. Declare it there, or set `version` to a version that "
                "it declares."
            )
        return None

    def to_maintainer(pkg, reason):
        """Hand the port of pkg to the maintainer, with the reason in its notes."""
        entry = {
            field: value
            for field, value in ports.get(pkg, {}).items()
            if field != "rerun"
        }
        notes = f"{entry.get('notes', '').rstrip()}\n\n{reason}\n"
        ports[pkg] = entry | {"status": "needs-maintainer", "notes": notes.lstrip()}
        actions[pkg] = "handed to the maintainer"
        if push:
            state.write(pkg, ports[pkg])

    def launch(pkg, version=None, triage=False):
        """Plan a worker. A port it handles is `porting` from now on, with no rerun asked."""
        worker = "triage worker" if triage else "worker"
        actions[(pkg, version) if version else pkg] = (
            f"{worker} launched" if push else f"would launch a {worker}"
        )
        launches.append((pkg, version, triage))
        entry = ports.get(pkg, {})
        if (
            version is None
            and not triage
            and (status(pkg) != "porting" or "rerun" in entry)
        ):
            ports[pkg] = {
                field: value for field, value in entry.items() if field != "rerun"
            } | {"status": "porting"}
            if push:
                state.write(pkg, ports[pkg])

    def start(key):
        """Dispatch the build of a version and record the run in its state file.

        Returns False when GitHub refuses the dispatch; the next tick tries again.
        A dispatch that GitHub accepted counts even when its response has no
        run id: the version is in flight and its jobs are queued. Its state
        file then keeps `run: null`, so a later tick dispatches the version
        again once no build run of the package is active on main.
        """
        entry = {"status": "backfilling"} | backfills.get(key, {})
        entry.pop("rerun", None)
        actions[key] = "build dispatched" if push else "would dispatch the build"
        if push:
            try:
                run = dispatch_build(*key)
            except github.Error:
                actions[key] = "dispatch failed"
                return False
            if run is None:
                actions[key] = "build dispatched, GitHub returned no run id"
            entry["run"] = run
            save(key, entry)
        backfills[key] = entry
        return True

    def publish(pkg, port, version=None):
        """Backfill the version that a pull request merged just now left pending.

        A merge builds nothing: no build workflow runs on a push. The state
        file of the version says that its build is not dispatched yet, and
        step 8 dispatches it before any other version. `version` is the
        version of a port.
        """
        for left in left_pending(pkg, port, version):
            key = build_package(pkg), left
            if key not in backfills:
                published.append(key)
                save(key, {"status": "backfilling", "run": None})

    def follow(key, entry):
        """Step 4 for one backfill state file, first match wins."""
        pkg, version = key
        if key in wanted:
            # Main does not declare the version yet: a worker declares it.
            # Any other status says why the last worker did not.
            if entry["status"] == "backfilling":
                fixes.append(key)
        elif entry["status"] == "parked" and not any(
            version in declared.get(name, {}) for name in members(pkg)
        ):
            # A version that no tick may declare: see upstream.py.
            pass
        elif version not in pending.get(pkg, {}):
            forget(key, "no longer pending, state file deleted")
        elif entry["status"] != "backfilling":
            pass
        elif entry.get("run") is None:
            dispatches.append(key)
        elif (run := build_run(entry["run"])) is None:
            actions[key] = "build run unreadable"
        elif run["status"] != "completed":
            runs[key] = run
        elif run["conclusion"] != "success":
            runs[key] = run
            if entry.get("rerun") and run["run_attempt"] <= MAX_RERUNS:
                reruns.append(key)
            else:
                fixes.append(key)
        # The run can have published the version after this tick checked out main.
        elif not pending_on_main(pkg, version):
            del pending[pkg][version]
            forget(key, "published, state file deleted")
        else:
            runs[key] = run
            notes = (
                f"{entry.get('notes', '').rstrip()}\n\n"
                f"Build run {run['html_url']} succeeded and left the version pending.\n"
            )
            actions[key] = "green run left the version pending"
            save(key, entry | {"status": "needs-maintainer", "notes": notes.lstrip()})

    try:
        # A port has its package file on main and a `version`, which that
        # file declares. One that has not goes to the maintainer before it
        # gets a worker, a build or a merge: it is every port that is
        # `triaged` or `porting`, an open pull request with no state file
        # included, and one that is `queued` with a pull request open. A
        # package that only waits for its triage has neither yet.
        for pkg in sorted(set(ports) | set(prs)):
            if (
                status(pkg) in ACTIVE
                and (status(pkg) != "queued" or pkg in prs)
                and is_port(pkg)
                and build_package(pkg) not in workers
                and (reason := unsettled(pkg))
            ):
                to_maintainer(pkg, reason)

        # 2. Pull requests, first match wins
        for pkg, pr in prs.items():
            port = is_port(pkg)
            head = head_runs(pr["head"]["sha"])
            builds[pkg] = pr_build(pkg, head)
            if build_package(pkg) in workers:
                continue
            if port and status(pkg) not in ACTIVE:
                continue
            head_checks = checks_of(head)
            checks = check_state(head_checks)
            if checks == "running":
                continue
            # A worker judged the red runs a runner flake. Step 8 reruns the
            # failed jobs of those that can still be rerun. With none, the
            # request is spent.
            if port and ports.get(pkg, {}).get("rerun"):
                flaky = [
                    run
                    for run in failed_runs(head_checks)
                    if run["run_attempt"] <= MAX_RERUNS
                ]
                if flaky:
                    port_reruns[pkg] = flaky
                    continue
                del ports[pkg]["rerun"]
                if push:
                    state.write(pkg, ports[pkg])
            if port and (checks == "red" or has_new_feedback(pr)):
                repairs.append(pkg)
            elif checks != "green":
                continue
            # Main declares the version, so the checks built nothing: step 8
            # dispatches the build of the version of the port on the branch,
            # and its run joins the checks.
            elif port and not built(pkg, head):
                port_builds.append(pkg)
            elif not push:
                actions[pkg] = "would merge"
            elif merge(pr):
                actions[pkg] = "merged"
                version = ports.get(pkg, {}).get("version") if port else None
                if ports.pop(pkg, None):
                    state.delete(pkg)
                if port:
                    merged[pkg] = version
                publish(pkg, port, version)
            else:
                actions[pkg] = "merge rejected"

        # 3. Port state files with no open pull request, first match wins. One
        # that stays `queued`, `triaged` or `porting` is handled in step 6.
        for pkg in list(ports):
            if pkg in prs or pkg in workers:
                continue
            if not is_port(pkg):
                del ports[pkg]
                finished.add(pkg)
                actions[pkg] = "ported, state file deleted"
                if push:
                    state.delete(pkg)

        # 4. Backfill state files, first match wins
        unread = {build_package(name) for name in unreadable}
        # A package that main builds and that has no published version is
        # not available yet, whatever was ported: the dashboard counts it as
        # missing. Its newest version that a build can finish gets a state
        # file, and so its build comes before the new pending versions of the
        # packages that are available. A package that has a state file, a
        # worker or a pull request is left alone.
        started = {pkg for pkg, _ in backfills} | {build_package(pkg) for pkg in prs}
        for pkg, versions in pending.items():
            if pkg in started or pkg in workers or pkg in unread or released(pkg):
                continue
            first = next((version for version, queued in versions.items() if queued), None)
            if first is not None:
                actions[pkg, first] = "first version of the package"
                save((pkg, first), {"status": "backfilling", "run": None})
        # What each state file waits for, the ports first.
        waits = [
            *(
                (pkg, entry, interpreters(pkg, entry.get("version")))
                for pkg, entry in ports.items()
            ),
            *(
                (" ".join(key), entry, interpreters(*key))
                for key, entry in backfills.items()
            ),
        ]
        # A pending version that a blocked package waits for gets a state
        # file too, so that its build is dispatched with the versions that
        # have one, and before the ones that block nothing. It gets one
        # whatever its package has in flight: a state file only says that
        # the version is wanted. What runs for the package is checked when
        # its build is dispatched.
        for key, blocked in awaited_versions(waits, pending, set(backfills)).items():
            actions[key] = f"{', '.join(blocked)} waits for it"
            save(key, {"status": "backfilling", "run": None})
        # So does a version that main has to declare, with no `run`: a worker
        # declares it. What runs for the package is checked when that worker
        # is launched.
        wanted.update(wanted_versions(waits, declared))
        for key, blocked in wanted.items():
            if key not in backfills:
                actions[key] = f"{', '.join(blocked)} waits for it, to declare"
                save(key, {"status": "backfilling"})
        # A package that a blocked package waits for, that main does not
        # build and that has no state file is queued for its triage, with
        # what waits for it in its notes. One that has a state file is left
        # alone, whatever its status.
        for name, waiting in awaited_packages(waits, declared, ports).items():
            needed = "\n".join(f"- {item}, for {blocked}" for item, blocked in waiting)
            ports[name] = {
                "status": "queued",
                "notes": f"Queued by the orchestrator. A blocked package waits for it:\n{needed}\n",
            }
            actions[name] = "queued for triage: a blocked package waits for it"
            if push:
                state.write(name, ports[name])
        for key, entry in list(backfills.items()):
            if key[0] not in workers and key[0] not in unread and key not in published:
                follow(key, entry)

        # 5. Unblock
        for pkg, entry in ports.items():
            if (
                entry["status"] == "blocked-on-dependency"
                and entry.get("blocked_on")
                and pkg not in workers
                and all(
                    available(item, declared, interpreters(pkg, entry.get("version")))
                    for item in entry["blocked_on"]
                )
            ):
                # With a pull request the port goes on. With its package
                # file on main it waits for a place. Else it is triaged again.
                if pkg in prs:
                    resumed = "porting"
                else:
                    resumed = "triaged" if port_file(pkg) else "queued"
                # The port goes on with the version that was settled for it.
                kept = {"version": entry["version"]} if "version" in entry else {}
                ports[pkg] = {"status": resumed, **kept, "notes": unblocked(entry)}
                if push:
                    state.write(pkg, ports[pkg])
        for key, entry in backfills.items():
            if (
                entry["status"] == "blocked-on-dependency"
                and entry.get("blocked_on")
                and key[0] not in workers
                and (key[1] in pending.get(key[0], {}) or key in wanted)
                and all(
                    available(item, declared, interpreters(*key))
                    for item in entry["blocked_on"]
                )
            ):
                # No run: the version gets a new build, or the worker that
                # declares it when main does not declare it yet.
                save(key, {"status": "backfilling", "notes": unblocked(entry)})
                (fixes if key in wanted else dispatches).append(key)

        # The order of both queues: what a state file is blocked on, then the
        # dashboard, which lists packages from the most to the least downloaded.
        rank = {
            state.normalize(package["name"]): index
            for index, package in enumerate(dashboard)
        }

        def dashboard_order(pkg):
            listed = [rank[name] for name in members(pkg) if name in rank]
            return min(listed, default=len(rank)), pkg

        def blockers(entries):
            """The (package, version) pairs that blocked_on lists name. No version names them all."""
            return {
                (build_package(name), version)
                for entry in entries
                for name, version in map(requirement, entry.get("blocked_on") or [])
            }

        for_ports = blockers(ports.values())
        for_backfills = blockers(backfills.values())
        port_blockers = {pkg for pkg, _ in for_ports}

        def port_order(pkg):
            return pkg not in port_blockers, dashboard_order(pkg)

        def backfill_order(key):
            pkg, version = key
            if key in for_ports or (pkg, None) in for_ports:
                tier = 0
            elif key in for_backfills or (pkg, None) in for_backfills:
                tier = 1
            else:
                tier = 2
            return tier, dashboard_order(pkg), list(pending[pkg]).index(version)

        # 6. Launch workers
        # A package has one worker at a time, and can have several versions
        # in flight: the others wait for the next tick.
        with_pr = {build_package(pkg) for pkg in prs}
        for key in fixes:
            if busy(key[0]):
                continue
            # The worker of a version to declare commits to the package file
            # of main. It waits while the bot has a pull request open for the
            # package, and while a build of it runs on main, which publishes
            # into that file.
            if key in wanted and key[0] in with_pr:
                actions[key] = "worker waits for the pull request"
            elif key in wanted and build_active(key[0]):
                actions[key] = "worker waits for the run active on main"
            else:
                launch(*key)
        for pkg in repairs:
            launch(pkg)
        # A port is in flight with a running port worker, with an open pull
        # request, or with the status `porting` and its package file on main.
        in_flight |= {
            pkg
            for pkg, run in workers.items()
            if run["workflow"] == PORT_WORKFLOW and is_port(pkg)
        }
        in_flight |= {pkg for pkg in prs if is_port(pkg) and status(pkg) in ACTIVE}
        in_flight |= {
            pkg
            for pkg in ports
            if status(pkg) == "porting" and port_file(pkg) and is_port(pkg)
        }
        in_flight -= set(merged)
        # Only the jobs that are queued or in progress count. A build that
        # this pipeline dispatched counts as the matrix of its version until
        # GitHub has created its riscv64 jobs.
        matrix = {
            run["id"]: jobs(pkg, ports.get(pkg, {}).get("version"))
            for pkg, run in builds.items()
            if run
        }
        matrix |= {
            entry["run"]: jobs(*key)
            for key, entry in backfills.items()
            if entry.get("run")
        }
        live = {
            run: matrix.get(run, 0) if count is None else count
            for run, count in live_jobs().items()
        }
        total = sum(live.values())
        # A port in flight with no pull request goes on.
        for pkg in sorted(in_flight, key=port_order):
            if pkg not in prs and not busy(pkg):
                launch(pkg)
        # A triaged package gets a place, and its first port worker, whatever
        # the riscv64 jobs: a worker queues none, and the build of its pull
        # request waits for room like any other.
        for pkg in sorted(ports, key=port_order):
            if len(in_flight) >= MAX_PORTS:
                break
            if (
                status(pkg) != "triaged"
                or not (port_file(pkg) and is_port(pkg))
                or pkg in prs
                or busy(pkg)
            ):
                continue
            launch(pkg)
            in_flight.add(pkg)
        # Every package that no worker handled yet is triaged, as many as the
        # triage workers that have not completed leave room for.
        uncovered = [
            state.normalize(package["name"])
            for package in dashboard
            if not package["riscv64_wheel"]
            and not package["rise_registry"]
            and package["css_class"] != "pure-py"
        ]
        # A package that a blocked package waits for was queued above, whether
        # the dashboard lists it or not.
        candidates = (
            {pkg for pkg in ports if status(pkg) == "queued"}
            | {pkg for pkg in uncovered if pkg not in ports}
        )
        triages = sum(run["workflow"] == TRIAGE_WORKFLOW for run in workers.values())
        for pkg in sorted(candidates, key=port_order):
            if triages >= MAX_TRIAGES:
                break
            if pkg in prs or pkg in in_flight or busy(pkg) or not is_port(pkg):
                continue
            launch(pkg, triage=True)
            triages += 1
        # A package gets no new version while one of its versions holds it, a
        # worker runs for it or the bot has a pull request open for it.
        held = (
            {pkg for (pkg, _), entry in backfills.items() if entry["status"] in HOLDING}
            | set(workers)
            | {build_package(pkg) for pkg in prs}
        )
        # `porting` is on main before a port worker starts, and so is the
        # state file of a version to declare before its worker does. The last
        # step of that worker writes the same file: it must come after this
        # commit.
        if push:
            state.push("state: orchestrator tick")
            for pkg, version, triage in launches:
                run = launch_worker(pkg, version, triage)
                # The state file names the run: the package has that worker
                # until it has completed. A package with no state file waits
                # for its triage, and is `queued`.
                if version:
                    entry = backfills[pkg, version]
                else:
                    entry = ports.get(pkg, {"status": "queued" if triage else "porting"})
                if run is None:
                    # Nothing names the worker that was launched, and no tick
                    # looks for it: the package is handed over.
                    reason = (
                        "A worker was launched and GitHub returned no run id for "
                        "it, so nothing tells whether it runs.\n"
                    )
                    notes = f"{entry.get('notes', '').rstrip()}\n\n{reason}"
                    entry = {
                        field: value for field, value in entry.items() if field != "rerun"
                    } | {"status": "needs-maintainer", "notes": notes.lstrip()}
                    actions[(pkg, version) if version else pkg] = (
                        "worker launched with no run id"
                    )
                else:
                    entry = entry | {"worker": run}
                if version:
                    backfills[pkg, version] = entry
                else:
                    ports[pkg] = entry
                state.write(pkg, entry, version)
            # Before the final step of any of these workers writes its file.
            state.push("state: orchestrator tick")

        # 7. Upstream. A version that upstream released is declared, one
        # that PyPI yanked is marked, what RISE has not built and upstream now
        # ships for riscv64 is dropped, and a package that upstream now ships
        # for riscv64 in full, or as pure Python, is deprecated: each package
        # in a commit of its own, which goes straight to main and builds
        # nothing. The checkout has no other change here: the state files are
        # committed. Every package that has a docs/packages file is checked,
        # with or without a workflow. A package waits for the next tick while
        # a commit to its file could not be put on main next to another one:
        # while it has a worker, while main builds it and it has a pull
        # request, and while a build that runs on main publishes into the
        # slots of its file. A tick makes MAX_COMMITS commits at most, and
        # starts none after MAX_SECONDS: its push raises the next tick, which
        # goes on.
        made = []  # (package, subject) of the local commits that main does not have yet
        commits = 0
        started = time.monotonic()

        def put():
            """Put the local commits on main, in one push."""
            if made:
                result = "pushed" if upstream.push(len(made)) else "push refused"
                for name, subject in made:
                    actions[name] = f"{result}: {subject}"
                made.clear()

        try:
            for name in upstream.packages():
                if (
                    commits >= upstream.MAX_COMMITS
                    or time.monotonic() - started > upstream.MAX_SECONDS
                ):
                    log.info("Upstream: %d commits, the rest waits for the next tick", commits)
                    break
                pkg = build_package(name)
                # A pull request for a package that waits for its port leaves
                # the file of main alone: a triage worker put it there.
                if busy(pkg) or (
                    not port_file(name)
                    and any(build_package(other) == pkg for other in prs)
                ):
                    continue
                parked = {
                    version
                    for (package, version), entry in backfills.items()
                    if package == pkg and entry["status"] == "parked"
                }
                # A package that cannot be checked has its turn on the next tick.
                try:
                    change = upstream.change(name, parked)
                    if not change:
                        continue
                    subject = change[0].splitlines()[0]
                    try:
                        # A package that waits for its port has no workflow.
                        building = not port_file(name) and build_active(pkg)
                    except github.Error:
                        building = False
                    if building:
                        actions[name] = f"waits for the build to end: {subject}"
                    elif not push:
                        commits += 1
                        actions[name] = f"would push: {subject}"
                    elif upstream.commit(name, *change):
                        commits += 1
                        made.append((name, subject))
                        if len(made) >= upstream.BATCH:
                            put()
                    else:
                        actions[name] = f"not committed: {subject}"
                except Exception as error:  # noqa: BLE001
                    log.error("%s: what PyPI changed was not handled: %s", name, error)
        finally:
            put()

        # 8. Queue builds, while fewer than MAX_JOBS riscv64 jobs are queued
        # or in progress. What does not fit waits for a later tick, with
        # `run: null` in its state file. Ports come first, then the versions
        # that have a state file, then new versions.
        for pkg in sorted(port_builds, key=port_order):
            run = None
            # A build is dispatched with one exact version: the one of the
            # port. A port that has none is not built.
            if reason := unsettled(pkg):
                to_maintainer(pkg, reason)
                continue
            version = ports[pkg]["version"]
            if total >= MAX_JOBS:
                actions[pkg] = "build waits for room"
            elif not push:
                actions[pkg] = "would dispatch the build"
                total += jobs(pkg, version)
            else:
                try:
                    run = dispatch_pr_build(pkg, version)
                except github.Error:
                    actions[pkg] = "build dispatch failed"
                else:
                    actions[pkg] = "build dispatched"
                    total += jobs(pkg, version)
            if run is not None:
                builds[pkg] = {
                    "id": run,
                    "status": "queued",
                    "html_url": f"https://github.com/{REPO}/actions/runs/{run}",
                }
            # The state file tells whether the build of the head commit was
            # dispatched.
            entry = ports.get(pkg, {"status": "porting"})
            if entry.get("run", 0) != run:
                ports[pkg] = entry | {"run": run}
                if push:
                    state.write(pkg, ports[pkg])
        for pkg, flaky in port_reruns.items():
            if total >= MAX_JOBS:
                actions[pkg] = "rerun waits for room"
                continue
            if push:
                try:
                    for run in flaky:
                        rerun_failed_jobs(run["id"])
                except github.Error:
                    actions[pkg] = "rerun refused"
                    continue
                del ports[pkg]["rerun"]
                state.write(pkg, ports[pkg])
            actions[pkg] = (
                "failed jobs rerun" if push else "would rerun the failed jobs"
            )
        for key in reruns:
            if total >= MAX_JOBS:
                actions[key] = "rerun waits for room"
                continue
            entry = dict(backfills[key])
            if push:
                try:
                    rerun_failed_jobs(entry["run"])
                except github.Error:
                    actions[key] = "rerun refused"
                    continue
                del entry["rerun"]
                save(key, entry)
            actions[key] = (
                "failed jobs rerun" if push else "would rerun the failed jobs"
            )
        # The version of a port that was just merged comes first.
        for key in [*published, *sorted(dispatches, key=backfill_order)]:
            if total >= MAX_JOBS:
                actions[key] = "build waits for room"
            # A build someone dispatched by hand: wait for it to end.
            elif build_active(key[0]):
                actions[key] = "build waits for the run active on main"
            elif start(key):
                total += jobs(*key)
        candidates = [
            (pkg, version)
            for pkg, versions in pending.items()
            if pkg not in held
            for version, queued in versions.items()
            if queued and (pkg, version) not in backfills
        ]
        for key in sorted(candidates, key=backfill_order):
            if total >= MAX_JOBS:
                break
            if key[0] in held:
                continue
            # One version per package at a time, and none next to a build
            # dispatched by hand.
            held.add(key[0])
            if not build_active(key[0]) and start(key):
                total += jobs(*key)
        # A port that is blocked, or that waits for the maintainer, says so on
        # its pull request, with the label of its status. Only a port has such a status next to a pull
        # request: a triage has no pull request yet, and a backfill has none.
        for pkg, pr in prs.items():
            if done := label(pr, status(pkg), push):
                actions[pkg] = ", ".join(filter(None, (actions.get(pkg), done)))

        # 9. Report. The report goes to main next to the state files, for
        # whoever reads the repository and not the run. A tick that fails
        # leaves the one of the tick before.
        text = report(
            workers=workers,
            prs=prs,
            ports=ports,
            backfills=backfills,
            dashboard=dashboard,
            declared=declared,
            pending=pending,
            unreadable=unreadable,
            builds=builds,
            runs=runs,
            actions=actions,
            finished=finished,
            merged=merged,
            in_flight=in_flight,
            live=live,
        )
        if push:
            state.SUMMARY.write_text(text)
    finally:
        # 10. Persist. A run that a failed tick dispatched stays recorded.
        if push:
            state.push("state: orchestrator tick")
    return text


def unblocked(entry):
    """The notes of a state file whose dependency block the orchestrator cleared."""
    cleared = ", ".join(entry["blocked_on"])
    notes = f"{entry.get('notes', '').rstrip()}\n\nUnblocked by the orchestrator: {cleared} now available.\n"
    return notes.lstrip()


def counts(entries):
    """The number of entries of each status, one line per group that has any.

    In a group, the statuses go from the most to the least common.
    """
    by_status = Counter(entry["status"] for entry in entries)
    lines = []
    for group, statuses in STATUS_GROUPS.items():
        found = [
            f"{count} {status}"
            for status, count in by_status.most_common()
            if status in statuses
        ]
        if found:
            lines.append(f"- **{group}:** {', '.join(found)}")
    return lines or ["- none"]


def package_link(pkg, version=None, state_file=None):
    """`pkg:version`, or `pkg` alone, as a link to its state file.

    Without a state file, the link goes to its docs/packages file when main
    has one.
    """
    label = f"{pkg}:{version}" if version else pkg
    if state_file:
        return (
            f"[{label}](https://github.com/{REPO}/blob/main/{quote(str(state_file))})"
        )
    for name in members(pkg):
        if Path(f"docs/packages/{name}.yaml").exists():
            return f"[{label}](https://github.com/{REPO}/blob/main/docs/packages/{name}.yaml)"
    return label


def worker_link(run):
    """The kind of a worker run, as a link to it."""
    kinds = {TRIAGE_WORKFLOW: "triage", PORT_WORKFLOW: "port"}
    return f"[{kinds.get(run['workflow'], 'backfill')}]({run['html_url']})"


def report(
    workers,
    prs,
    ports,
    backfills,
    dashboard,
    declared,
    pending,
    unreadable,
    builds,
    runs,
    actions,
    finished,
    merged,
    in_flight,
    live,
):
    covered = sum(
        1
        for package in dashboard
        if package["riscv64_wheel"]
        or package["rise_registry"]
        or package["css_class"] == "pure-py"
    )
    percent = 100 * covered / len(dashboard)
    versions = sum(len(versions) for versions in declared.values())
    unpublished = sum(
        waits for versions in declared.values() for waits in versions.values()
    )
    done = 100 * (versions - unpublished) / versions if versions else 100
    pending_jobs = sum(sum(queued.values()) for queued in pending.values())
    backfilling = {
        key for key, entry in backfills.items() if entry["status"] == "backfilling"
    }
    lines = [
        "## Pipeline",
        "",
        # The backslash is a line break: both figures stay in one paragraph.
        f"**{percent:.1f} %** of packages ported\\",
        f"**{done:.2f} %** of declared versions published",
        "",
        "<details><summary>Details</summary>",
        "",
        f"- {covered} of {len(dashboard)} packages ported",
        f"- {versions - unpublished} of {versions} declared versions published",
        f"- {sum(map(len, pending.values()))} versions of {len(pending)} packages pending, which would queue {pending_jobs} riscv64 jobs",
        "",
        "State files:",
        "",
        *counts([*ports.values(), *backfills.values()]),
        "",
        "</details>",
        "",
        "| Package:Version | Status | Jobs | Build | Worker | Pull Request | This tick |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    # One row per port and per version being backfilled. A row sorts by its
    # status, then by its package and its version, after the rows of what the
    # tick finished. Among the packages of one status, one that only waits
    # for a place in the port flow comes last.
    rows = []

    def order(key, status, only_waits, pkg, version):
        if key in finished:
            rank = -1
        elif status in REPORT_ORDER:
            rank = REPORT_ORDER.index(status)
        else:
            rank = len(REPORT_ORDER)
        return rank, only_waits, pkg, version

    # A package that was triaged again and found to need no port is not listed.
    porting = {
        pkg
        for pkg, entry in ports.items()
        if entry["status"] == "porting" and (pkg in in_flight or pkg in prs)
    }
    waiting = {
        pkg
        for pkg, entry in ports.items()
        if entry["status"] == "triaged" and pkg not in in_flight
    }
    port_workers = {pkg for pkg, run in workers.items() if run["version"] is None}
    acted = {key for key in actions if isinstance(key, str)}
    for pkg in porting | waiting | in_flight | set(prs) | port_workers | acted:
        # The version of a port is the one of its state file, which a
        # merge deleted.
        version = merged.get(pkg) or ports.get(pkg, {}).get("version") or ""
        build = ""
        if run := builds.get(pkg):
            build = f"[{run.get('conclusion') or run['status']}]({run['html_url']})"
        cells = [
            package_link(pkg, version, state.path(pkg) if pkg in ports else None),
            ports.get(pkg, {}).get("status", ""),
            live.get((run or {}).get("id"), ""),
            build,
            worker_link(workers[pkg]) if pkg in port_workers else "",
            f"[#{prs[pkg]['number']}]({prs[pkg]['html_url']})" if pkg in prs else "",
            actions.get(pkg, ""),
        ]
        only_waits = pkg in waiting and pkg not in set(prs) | port_workers | acted
        rows.append((order(pkg, cells[1], only_waits, pkg, version), cells))

    repaired = {(pkg, run["version"]) for pkg, run in workers.items() if run["version"]}
    acted = {key for key in actions if isinstance(key, tuple)}
    for key in backfilling | repaired | acted:
        pkg, version = key
        entry = backfills.get(key, {})
        build = ""
        if entry.get("run"):
            url = f"https://github.com/{REPO}/actions/runs/{entry['run']}"
            result = runs.get(key, {}).get("conclusion") or runs.get(key, {}).get(
                "status"
            )
            build = f"[{result or 'run'}]({url})"
        cells = [
            package_link(pkg, version, state.path(*key) if entry else None),
            entry.get("status", ""),
            live.get(entry.get("run"), ""),
            build,
            worker_link(workers[pkg]) if key in repaired else "",
            "",
            actions.get(key, ""),
        ]
        rows.append((order(key, cells[1], False, pkg, version), cells))
    lines += [
        f"| {' | '.join(map(str, cells))} |"
        for _, cells in sorted(rows, key=lambda row: row[0])
    ]
    jobless = [
        f"- {pkg} {version}"
        for pkg, versions in sorted(pending.items())
        for version, jobs in versions.items()
        if not jobs
    ]
    if jobless:
        lines += [
            "",
            "### Pending versions that no build can finish",
            "",
            "Every target without a published file is below the CPython floor, or the build has no job.",
            "",
            *jobless,
        ]
    if unreadable:
        lines += [
            "",
            "### Package files that cannot be read",
            "",
            *(f"- `docs/packages/{name}.yaml`" for name in unreadable),
        ]
    return "\n".join(lines) + "\n"
