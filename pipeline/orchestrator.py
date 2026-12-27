# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""One tick of the package porting pipeline.

A tick observes GitHub, the runner scheduler, the dashboard and the versions
that main declares. It then merges the green package pull requests of the bot,
follows the build of every version being backfilled, clears the dependency
blocks that are resolved, launches workers, queues backfill builds, pushes the
state changes and reports. It keeps nothing between runs: what is not in
`.state/` is read live.

There are two flows. A port adds a package that main does not have: a worker
session develops it on `package/<pkg>`. A backfill builds one pending version
of a package that main has: the tick dispatches its build workflow, and a
worker session runs only when that build fails.

`gh` must be authenticated as the riseproject-dev App: a merge, a push or a
dispatch made with GITHUB_TOKEN raises no events, so CI and publishing would
not start.
"""

import json
import re
import subprocess
import sys
import urllib.request
from collections import Counter
from pathlib import Path

import yaml
from packaging.version import InvalidVersion, Version

from . import state

sys.path.append(str(Path(__file__).resolve().parent.parent / "ci_scripts"))
import pending_versions

REPO = "riseproject-dev/python-wheels"
BOT = "riseproject-dev[bot]"
PORT_WORKFLOW = "port-worker.yml"
BACKFILL_WORKFLOW = "backfill-worker.yml"
# Port packages in flight, and (package, version) pairs being backfilled.
MAX_PORTS = 12
MAX_BACKFILLS = 12
# Runner load limits of AGENTS.md, in riseproject-dev jobs.
MAX_RUNNING = 40
MAX_ACTIVE = 50
COVERAGE_TARGET = 80
USAGE_URL = "https://riseriscvrunnerappqdvknz9s-scheduler.functions.fnc.fr-par.scw.cloud/usage.json"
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
# A package holds its other versions back while one of them has such a status.
HOLDING = ("backfilling", "needs-maintainer", "blocked-on-dependency")


def gh(*args):
    """Call the GitHub API with `gh api` and return the decoded response."""
    out = subprocess.run(
        ["gh", "api", *args], check=True, stdout=subprocess.PIPE, text=True
    ).stdout
    return json.loads(out) if out.strip() else None


def gh_list(path, key=None):
    """Every item of a paginated list. `key` names the list in a wrapped response."""
    pages = gh("--paginate", "--slurp", path)
    return [item for page in pages for item in (page[key] if key else page)]


def fetch(url):
    with urllib.request.urlopen(url, timeout=30) as response:
        return response.read().decode()


def members(pkg):
    """The docs/packages names that the build workflow of pkg builds."""
    return SHARED_WORKFLOWS.get(pkg, (pkg,))


def build_package(name):
    """The package whose build workflow builds the docs/packages name."""
    for pkg, names in SHARED_WORKFLOWS.items():
        if name in names:
            return pkg
    return name


def is_port(pkg):
    """Whether pkg is still to be ported: main has no docs/packages file for it."""
    return not any(Path(f"docs/packages/{name}.yaml").exists() for name in members(pkg))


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


def pending_on_main(pkg, version):
    """Whether version is pending on main as it is now, which can be ahead of the checkout."""
    subprocess.run(["git", "fetch", "--quiet", "origin", "main"], check=True)
    for name in members(pkg):
        shown = subprocess.run(
            ["git", "show", f"FETCH_HEAD:docs/packages/{name}.yaml"],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        for entry in (yaml.safe_load(shown.stdout) or {}).get("versions") or []:
            if str(entry.get("version")) == version and pending_versions.is_pending(
                entry
            ):
                return True
    return False


def runner_load():
    """(running, pending) riseproject-dev jobs of every repository, or None when unreadable."""
    try:
        jobs = json.loads(fetch(USAGE_URL))["jobs"]
        statuses = [
            job["status"] for job in jobs if job["entity_name"] == "riseproject-dev"
        ]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return statuses.count("running"), statuses.count("pending")


def active_workers():
    """The worker runs that have not completed, by package.

    The run name is `<pkg>` for a port worker and `<pkg> <version>` for a
    backfill worker. Each run gets a `version` key, which is None for a port.
    """
    workers = {}
    for workflow in (PORT_WORKFLOW, BACKFILL_WORKFLOW):
        runs = gh(f"repos/{REPO}/actions/workflows/{workflow}/runs?per_page=100")
        for run in runs["workflow_runs"]:
            if run["status"] != "completed":
                pkg, _, version = run["display_title"].partition(" ")
                workers[pkg] = {**run, "version": version or None}
    return workers


def bot_prs():
    """The open pull requests of the bot on package/<pkg> branches of this repository, by package."""
    return {
        pr["head"]["ref"].removeprefix("package/"): pr
        for pr in gh_list(f"repos/{REPO}/pulls?state=open&per_page=100")
        if pr["user"]["login"] == BOT
        and pr["head"]["ref"].startswith("package/")
        # head.repo is null once the fork a pull request came from is deleted.
        and (pr["head"]["repo"] or {}).get("full_name") == REPO
    }


def check_state(sha):
    """`green`, `red` or `running`, from the newest run of each workflow on sha."""
    newest = {}
    for run in gh_list(
        f"repos/{REPO}/actions/runs?head_sha={sha}&per_page=100", "workflow_runs"
    ):
        previous = newest.get(run["workflow_id"])
        if previous is None or run["id"] > previous["id"]:
            newest[run["workflow_id"]] = run
    # GitHub records a failed run with no jobs for a workflow that does not
    # apply to the pull request. It is not a check.
    runs = [
        run
        for run in newest.values()
        if run["status"] != "completed"
        or gh(f"repos/{REPO}/actions/runs/{run['id']}/jobs?per_page=1")["total_count"]
    ]
    if not runs or any(run["status"] != "completed" for run in runs):
        return "running"
    if all(run["conclusion"] in ("success", "skipped") for run in runs):
        return "green"
    return "red"


def has_new_feedback(pr):
    """Whether a non-bot user commented or reviewed after the head commit."""
    number = pr["number"]
    commit = gh(f"repos/{REPO}/commits/{pr['head']['sha']}")["commit"]
    since = commit["committer"]["date"]
    for path, date in (
        (f"issues/{number}/comments", "created_at"),
        (f"pulls/{number}/comments", "created_at"),
        (f"pulls/{number}/reviews", "submitted_at"),
    ):
        for item in gh_list(f"repos/{REPO}/{path}?per_page=100"):
            # A pending review has no submitted_at.
            if item["user"]["type"] != "Bot" and (item.get(date) or "") > since:
                return True
    return False


def merge(pr):
    """Mark the pull request ready and squash-merge the head its checks ran on.

    Returns False when GitHub rejects it; the next tick tries again. The
    repository deletes the head branch of a merged pull request by itself.
    """
    number = str(pr["number"])
    try:
        if pr["draft"]:
            subprocess.run(["gh", "pr", "ready", number, "--repo", REPO], check=True)
        gh(
            "--method",
            "PUT",
            f"repos/{REPO}/pulls/{number}/merge",
            "-f",
            "merge_method=squash",
            "-f",
            f"sha={pr['head']['sha']}",
        )
    except subprocess.CalledProcessError:
        return False
    return True


def requirement(entry):
    """The normalized name and the version, or None, of a blocked_on entry."""
    name, _, version = (part.strip() for part in entry.partition("=="))
    return state.normalize(name), version or None


def available(entry, declared):
    """Whether a blocked_on entry no longer blocks.

    The entry is a PyPI name with an optional `==version`. When main declares
    that version of that package, it is available once it is no longer
    pending. Any other entry is available with a riscv64 wheel on PyPI or on
    the RISE registry: a name alone asks for the latest PyPI release or any
    release on the RISE registry.
    """
    name, version = requirement(entry)
    if version in declared.get(name, {}):
        return not declared[name][version]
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
    return any(
        file.endswith("riscv64.whl") and (not version or file.split("-")[1] == version)
        for file in files
    )


def launch_worker(pkg, version=None):
    """Dispatch a worker: the port of pkg, or the repair of one of its versions."""
    workflow, inputs = PORT_WORKFLOW, ["-f", f"inputs[package]={pkg}"]
    if version:
        workflow = BACKFILL_WORKFLOW
        inputs += ["-f", f"inputs[version]={version}"]
    gh(
        "--method",
        "POST",
        f"repos/{REPO}/actions/workflows/{workflow}/dispatches",
        "-f",
        "ref=main",
        *inputs,
    )


def dispatch_build(pkg, version):
    """Dispatch the build of one exact version on main and return the id of the run.

    Returns None when GitHub accepted the dispatch and its response has no run
    id. GitHub answers with the id only when the request asks for it.
    """
    response = gh(
        "--method",
        "POST",
        f"repos/{REPO}/actions/workflows/build-{pkg}.yml/dispatches",
        "-f",
        "ref=main",
        "-f",
        f"inputs[version]={version}",
        "-f",
        "inputs[cancel-in-progress]=false",
        "-F",
        "return_run_details=true",
    )
    run = response.get("workflow_run_id") if isinstance(response, dict) else None
    return run if type(run) is int else None


def build_run(run):
    """The build run with that id, or None when GitHub does not return it."""
    try:
        return gh(f"repos/{REPO}/actions/runs/{run}")
    except subprocess.CalledProcessError:
        return None


def build_active(pkg):
    """Whether a run of the build workflow of pkg is queued or in progress on main."""
    runs = gh(
        f"repos/{REPO}/actions/workflows/build-{pkg}.yml/runs?branch=main&per_page=20"
    )
    return any(run["status"] != "completed" for run in runs["workflow_runs"])


def rerun_failed_jobs(run):
    gh("--method", "POST", f"repos/{REPO}/actions/runs/{run}/rerun-failed-jobs")


def failed_jobs(run):
    """How many jobs a rerun of the failed jobs of that run queues."""
    jobs = gh_list(
        f"repos/{REPO}/actions/runs/{run}/jobs?filter=latest&per_page=100", "jobs"
    )
    return sum(job["conclusion"] not in ("success", "skipped") for job in jobs)


def tick(push, unblock):
    """Run one tick and return its report. Without push, change nothing."""
    # 1. Observe
    load = runner_load()
    workers = active_workers()
    prs = bot_prs()
    ports = state.read_ports()
    backfills = state.read_backfills()
    dashboard = json.loads(fetch(DASHBOARD_URL))["data"]
    declared, pending, unreadable = tracked_versions()

    checks = {}  # package -> check state of its pull request, when it was read
    runs = {}  # (package, version) -> its build run, when it was read
    actions = {}  # package or (package, version) -> what this tick did, for the report
    repairs = []  # port packages in flight that want a worker
    fixes = []  # versions that want a worker
    reruns = []  # versions that want a rerun of the failed jobs of their run
    dispatches = []  # versions that want a dispatch of their build
    queued = 0  # riscv64 jobs this tick queued, which the scheduler does not show yet

    def gate_open():
        return (
            load is not None
            and load[0] < MAX_RUNNING
            and sum(load) + queued < MAX_ACTIVE
        )

    def save(key, entry):
        backfills[key] = entry
        if push:
            state.write(key[0], entry, key[1])

    def forget(key, action):
        del backfills[key]
        actions[key] = action
        if push:
            state.delete(*key)

    def launch(pkg, version=None):
        actions[(pkg, version) if version else pkg] = (
            "worker launched" if push else "would launch a worker"
        )
        if push:
            launch_worker(pkg, version)

    def start(key):
        """Dispatch the build of a version and record the run in its state file.

        Returns False when GitHub refuses the dispatch; the next tick tries again.
        A dispatch that GitHub accepted counts even when its response has no
        run id: the version is in flight and its jobs are queued. Its state
        file then has no `run`, so a later tick dispatches the version again
        once no build run of the package is active on main.
        """
        nonlocal queued
        entry = {"status": "backfilling"} | backfills.get(key, {})
        entry.pop("rerun", None)
        actions[key] = "build dispatched" if push else "would dispatch the build"
        if push:
            try:
                run = dispatch_build(*key)
            except subprocess.CalledProcessError:
                actions[key] = "dispatch failed"
                return False
            if run is None:
                actions[key] = "build dispatched, GitHub returned no run id"
            else:
                entry["run"] = run
            save(key, entry)
        backfills[key] = entry
        queued += pending[key[0]][key[1]]
        return True

    def follow(key, entry):
        """Step 4 for one backfill state file, first match wins."""
        pkg, version = key
        if version not in pending.get(pkg, {}):
            forget(key, "no longer pending, state file deleted")
        elif entry["status"] != "backfilling":
            pass
        elif "run" not in entry:
            dispatches.append(key)
        elif (run := build_run(entry["run"])) is None:
            actions[key] = "build run unreadable"
        elif run["status"] != "completed":
            runs[key] = run
        elif run["conclusion"] != "success":
            runs[key] = run
            if entry.get("rerun") and run["run_attempt"] == 1:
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
        # 2. Pull requests, first match wins
        for pkg, pr in prs.items():
            port = is_port(pkg)
            if build_package(pkg) in workers:
                continue
            if port and pkg in ports and ports[pkg]["status"] != "porting":
                continue
            checks[pkg] = check_state(pr["head"]["sha"])
            if checks[pkg] == "running":
                continue
            if port and (checks[pkg] == "red" or has_new_feedback(pr)):
                repairs.append(pkg)
            elif checks[pkg] == "green":
                if not push:
                    actions[pkg] = "would merge"
                elif merge(pr):
                    actions[pkg] = "merged"
                    if ports.pop(pkg, None):
                        state.delete(pkg)
                else:
                    actions[pkg] = "merge rejected"

        # 3. Port state files with no open pull request, first match wins. One
        # that stays `porting` is a port candidate of step 6.
        for pkg in list(ports):
            if pkg in prs or pkg in workers:
                continue
            if not is_port(pkg):
                del ports[pkg]
                actions[pkg] = "ported, state file deleted"
                if push:
                    state.delete(pkg)

        # 4. Backfill state files, first match wins
        unread = {build_package(name) for name in unreadable}
        for key, entry in list(backfills.items()):
            if key[0] not in workers and key[0] not in unread:
                follow(key, entry)

        # 5. Unblock
        if unblock:
            for pkg, entry in ports.items():
                if (
                    entry["status"] == "blocked-on-dependency"
                    and entry.get("blocked_on")
                    and pkg not in workers
                    and all(available(item, declared) for item in entry["blocked_on"])
                ):
                    ports[pkg] = {"status": "porting", "notes": unblocked(entry)}
                    if push:
                        state.write(pkg, ports[pkg])
            for key, entry in backfills.items():
                if (
                    entry["status"] == "blocked-on-dependency"
                    and entry.get("blocked_on")
                    and key[0] not in workers
                    and key[1] in pending.get(key[0], {})
                    and all(available(item, declared) for item in entry["blocked_on"])
                ):
                    # No run: the version gets a new build.
                    save(key, {"status": "backfilling", "notes": unblocked(entry)})
                    dispatches.append(key)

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

        # 6. Launch workers. A repair queues no riscv64 job, so the versions get
        # theirs whatever the runner load.
        for key in fixes:
            launch(*key)
        if gate_open():
            for pkg in repairs:
                launch(pkg)
            in_flight = {
                pkg
                for pkg, run in workers.items()
                if run["version"] is None and is_port(pkg)
            } | {
                pkg
                for pkg in prs
                if is_port(pkg)
                and ports.get(pkg, {}).get("status", "porting") == "porting"
            }
            uncovered = [
                state.normalize(package["name"])
                for package in dashboard
                if not package["riscv64_wheel"]
                and not package["rise_registry"]
                and package["css_class"] != "pure-py"
            ]
            candidates = {
                pkg for pkg, entry in ports.items() if entry["status"] == "porting"
            } | {pkg for pkg in uncovered if pkg not in ports}
            for pkg in sorted(candidates, key=port_order):
                if len(in_flight) >= MAX_PORTS:
                    break
                if pkg in prs or pkg in workers or not is_port(pkg):
                    continue
                launch(pkg)
                in_flight.add(pkg)

        # 7. Queue backfill builds, each one only while the gate is open
        for key in reruns:
            if not gate_open():
                actions[key] = "rerun waits for the runners"
                continue
            entry = dict(backfills[key])
            jobs = failed_jobs(entry["run"])
            if push:
                try:
                    rerun_failed_jobs(entry["run"])
                except subprocess.CalledProcessError:
                    actions[key] = "rerun refused"
                    continue
                del entry["rerun"]
                save(key, entry)
            actions[key] = (
                "failed jobs rerun" if push else "would rerun the failed jobs"
            )
            queued += jobs
        for key in sorted(dispatches, key=backfill_order):
            if not gate_open():
                actions[key] = "build waits for the runners"
            # A build someone dispatched by hand: wait for it to end.
            elif build_active(key[0]):
                actions[key] = "build waits for the run active on main"
            else:
                start(key)
        # A package gets no new version while one of its versions holds it, a
        # worker runs for it or the bot has a pull request open for it.
        held = (
            {pkg for (pkg, _), entry in backfills.items() if entry["status"] in HOLDING}
            | set(workers)
            | {build_package(pkg) for pkg in prs}
        )
        in_flight = sum(
            entry["status"] == "backfilling" for entry in backfills.values()
        )
        candidates = [
            (pkg, version)
            for pkg, versions in pending.items()
            if pkg not in held
            for version, jobs in versions.items()
            if jobs and (pkg, version) not in backfills
        ]
        for key in sorted(candidates, key=backfill_order):
            if in_flight >= MAX_BACKFILLS or not gate_open():
                break
            if key[0] in held:
                continue
            # One version per package at a time, and none next to a build
            # dispatched by hand.
            held.add(key[0])
            if not build_active(key[0]):
                in_flight += start(key)
    finally:
        # 8. Persist and report. A run that a failed tick dispatched stays recorded.
        if push:
            state.push("state: orchestrator tick")
    return report(
        load=load,
        workers=workers,
        prs=prs,
        ports=ports,
        backfills=backfills,
        dashboard=dashboard,
        declared=declared,
        pending=pending,
        unreadable=unreadable,
        checks=checks,
        runs=runs,
        actions=actions,
    )


def unblocked(entry):
    """The notes of a state file whose dependency block the orchestrator cleared."""
    cleared = ", ".join(entry["blocked_on"])
    notes = f"{entry.get('notes', '').rstrip()}\n\nUnblocked by the orchestrator: {cleared} now available.\n"
    return notes.lstrip()


def questions(entries):
    """One line per needs-maintainer state file, with its notes."""
    return [
        f"- **{name}**: {' '.join(entry.get('notes', '').split())}"
        for name, entry in entries
        if entry["status"] == "needs-maintainer"
    ]


def counts(entries):
    by_status = Counter(entry["status"] for entry in entries).most_common()
    return ", ".join(f"{count} {status}" for status, count in by_status) or "none"


def report(
    load,
    workers,
    prs,
    ports,
    backfills,
    dashboard,
    declared,
    pending,
    unreadable,
    checks,
    runs,
    actions,
):
    covered = sum(
        1
        for package in dashboard
        if package["riscv64_wheel"]
        or package["rise_registry"]
        or package["css_class"] == "pure-py"
    )
    percent = 100 * covered / len(dashboard)
    if load is None:
        load_line = (
            "Runner load: unreadable, no port worker launched and no build queued."
        )
    else:
        load_line = f"Runner load: {load[0]} running, {load[1]} pending."
    lines = [
        "## Port pipeline",
        "",
        f"Coverage: {covered} of {len(dashboard)} packages ({percent:.1f} %, target {COVERAGE_TARGET} %).",
        "",
        load_line,
        "",
        f"State files: {counts(ports.values())}.",
        "",
        "| Package | Status | Pull request | Checks | Worker | This tick |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    porting = {pkg for pkg, entry in ports.items() if entry["status"] == "porting"}
    port_workers = {pkg for pkg, run in workers.items() if run["version"] is None}
    acted = {key for key in actions if isinstance(key, str)}
    for pkg in sorted(porting | set(prs) | port_workers | acted):
        status = ports.get(pkg, {}).get("status", "")
        pr = f"#{prs[pkg]['number']}" if pkg in prs else ""
        worker = f"[run]({workers[pkg]['html_url']})" if pkg in port_workers else ""
        lines.append(
            f"| {pkg} | {status} | {pr} | {checks.get(pkg, '')} | {worker} | {actions.get(pkg, '')} |"
        )
    if asked := questions(ports.items()):
        lines += ["", "### Needs maintainer", "", *asked]

    total = sum(len(versions) for versions in declared.values())
    waiting = sum(
        waits for versions in declared.values() for waits in versions.values()
    )
    done = 100 * (total - waiting) / total if total else 100
    versions = sum(map(len, pending.values()))
    jobs = sum(sum(queued.values()) for queued in pending.values())
    lines += [
        "",
        "## Backfill",
        "",
        f"Completion: {total - waiting} of {total} declared versions published ({done:.1f} %).",
        "",
        f"Pending: {versions} versions of {len(pending)} packages, which would queue {jobs} riscv64 jobs.",
        "",
        f"State files: {counts(backfills.values())}.",
        "",
        "| Package | Version | Status | Build | Worker | This tick |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    backfilling = {
        key for key, entry in backfills.items() if entry["status"] == "backfilling"
    }
    repaired = {(pkg, run["version"]) for pkg, run in workers.items() if run["version"]}
    acted = {key for key in actions if isinstance(key, tuple)}
    for key in sorted(backfilling | repaired | acted):
        pkg, version = key
        entry = backfills.get(key, {})
        build = ""
        if "run" in entry:
            url = f"https://github.com/{REPO}/actions/runs/{entry['run']}"
            result = runs.get(key, {}).get("conclusion") or runs.get(key, {}).get(
                "status"
            )
            build = f"[{result or 'run'}]({url})"
        worker = f"[run]({workers[pkg]['html_url']})" if key in repaired else ""
        lines.append(
            f"| {pkg} | {version} | {entry.get('status', '')} | {build} | {worker} | {actions.get(key, '')} |"
        )
    asked = questions((" ".join(key), entry) for key, entry in backfills.items())
    if asked:
        lines += ["", "### Needs maintainer", "", *asked]
    # A blocked_on entry that names a version main does not declare asks for
    # an upgrade, which is made by hand.
    undeclared = sorted(
        {
            f"- `{item}`, which blocks {blocked}"
            for blocked, entry in [
                *ports.items(),
                *((" ".join(key), entry) for key, entry in backfills.items()),
            ]
            for item in entry.get("blocked_on") or []
            for name, version in [requirement(item)]
            if version and name in declared and version not in declared[name]
        }
    )
    if undeclared:
        lines += ["", "### Versions to declare", "", *undeclared]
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
