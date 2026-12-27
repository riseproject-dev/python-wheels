# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""One tick of the package porting pipeline.

A tick observes GitHub, the runner scheduler and the dashboard, then merges
the green package pull requests of the bot, clears the dependency blocks that
are resolved, launches port workers, pushes the state changes and reports.
It keeps nothing between runs: what is not in `.state/` is read live.

`gh` must be authenticated as the riseproject-dev App: a merge or a push made
with GITHUB_TOKEN raises no events, so CI and publishing would not start.
"""

import json
import re
import subprocess
import urllib.request
from collections import Counter
from pathlib import Path

from . import state

REPO = "riseproject-dev/python-wheels"
BOT = "riseproject-dev[bot]"
WORKER_WORKFLOW = "port-worker.yml"
MAX_WORKERS = 4
# Runner load limits of AGENTS.md, in riseproject-dev jobs.
MAX_RUNNING = 40
MAX_ACTIVE = 50
COVERAGE_TARGET = 80
USAGE_URL = "https://riseriscvrunnerappqdvknz9s-scheduler.functions.fnc.fr-par.scw.cloud/usage.json"
DASHBOARD_URL = f"https://raw.githubusercontent.com/{REPO}/refs/heads/gh-pages/dashboard/results.json"
RISE_INDEX = "https://pypi.riseproject.dev/simple"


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


def is_port(pkg):
    """Whether pkg is still to be ported: main has no docs/packages file for it."""
    return not Path(f"docs/packages/{pkg}.yaml").exists()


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
    """The worker runs that have not completed, by package (the run name)."""
    runs = gh(f"repos/{REPO}/actions/workflows/{WORKER_WORKFLOW}/runs?per_page=100")
    return {
        run["display_title"]: run
        for run in runs["workflow_runs"]
        if run["status"] != "completed"
    }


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


def available(requirement):
    """Whether a blocked_on entry has a riscv64 wheel on PyPI or on the RISE registry.

    The entry is a PyPI name with an optional `==version`. A name alone asks
    for the latest PyPI release or any release on the RISE registry.
    """
    name, _, version = (part.strip() for part in requirement.partition("=="))
    name = state.normalize(name)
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


def dispatch(pkg):
    gh(
        "--method",
        "POST",
        f"repos/{REPO}/actions/workflows/{WORKER_WORKFLOW}/dispatches",
        "-f",
        "ref=main",
        "-f",
        f"inputs[package]={pkg}",
    )


def tick(push, unblock):
    """Run one tick and return its report. Without push, change nothing."""
    # 1. Observe
    load = runner_load()
    workers = active_workers()
    prs = bot_prs()
    states = state.read_all()
    dashboard = json.loads(fetch(DASHBOARD_URL))["data"]

    checks = {}  # package -> check state of its pull request, when it was read
    actions = {}  # package -> what this tick did, for the report
    wants = []  # packages that want a worker, in launch order

    # 2. Pull requests, first match wins
    for pkg, pr in prs.items():
        port = is_port(pkg)
        if pkg in workers:
            continue
        if port and pkg in states and states[pkg]["status"] != "porting":
            continue
        checks[pkg] = check_state(pr["head"]["sha"])
        if checks[pkg] == "running":
            continue
        if port and (checks[pkg] == "red" or has_new_feedback(pr)):
            wants.append(pkg)
        elif checks[pkg] == "green":
            if not push:
                actions[pkg] = "would merge"
            elif merge(pr):
                actions[pkg] = "merged"
                if states.pop(pkg, None):
                    state.path(pkg).unlink()
            else:
                actions[pkg] = "merge rejected"

    # 3. State files with no open pull request, first match wins
    for pkg in list(states):
        if pkg in prs or pkg in workers:
            continue
        if not is_port(pkg):
            del states[pkg]
            actions[pkg] = "ported, state file deleted"
            if push:
                state.path(pkg).unlink()
        elif states[pkg]["status"] == "porting":
            wants.append(pkg)

    # 4. Unblock
    if unblock:
        for pkg, entry in states.items():
            if (
                entry["status"] == "blocked-on-dependency"
                and entry.get("blocked_on")
                and pkg not in workers
                and all(available(requirement) for requirement in entry["blocked_on"])
            ):
                cleared = ", ".join(entry["blocked_on"])
                notes = f"{entry.get('notes', '').rstrip()}\n\nUnblocked by the orchestrator: {cleared} now available.\n"
                states[pkg] = {"status": "porting", "notes": notes.lstrip()}
                wants.append(pkg)
                if push:
                    state.write(pkg, states[pkg])

    # 5. Launch
    if load is not None and load[0] < MAX_RUNNING and sum(load) < MAX_ACTIVE:
        blockers = {
            state.normalize(requirement.partition("==")[0].strip())
            for entry in states.values()
            for requirement in entry.get("blocked_on") or []
        }
        uncovered = [
            state.normalize(package["name"])
            for package in dashboard
            if not package["riscv64_wheel"]
            and not package["rise_registry"]
            and package["css_class"] != "pure-py"
        ]
        backlog = [
            pkg
            for pkg in uncovered
            if is_port(pkg)
            and pkg not in states
            and pkg not in prs
            and pkg not in workers
        ]
        # Packages that block others first; the sort keeps the dashboard order.
        backlog.sort(key=lambda pkg: pkg not in blockers)
        for pkg in (wants + backlog)[: max(0, MAX_WORKERS - len(workers))]:
            actions[pkg] = "worker launched" if push else "would launch a worker"
            if push:
                dispatch(pkg)

    # 6. Persist and report
    if push:
        state.push("state: orchestrator tick")
    return report(load, workers, prs, states, dashboard, checks, actions)


def report(load, workers, prs, states, dashboard, checks, actions):
    covered = sum(
        1
        for package in dashboard
        if package["riscv64_wheel"]
        or package["rise_registry"]
        or package["css_class"] == "pure-py"
    )
    percent = 100 * covered / len(dashboard)
    if load is None:
        load_line = "Runner load: unreadable, nothing launched."
    else:
        load_line = f"Runner load: {load[0]} running, {load[1]} pending."
    counts = Counter(entry["status"] for entry in states.values()).most_common()
    lines = [
        "## Port pipeline",
        "",
        f"Coverage: {covered} of {len(dashboard)} packages ({percent:.1f} %, target {COVERAGE_TARGET} %).",
        "",
        load_line,
        "",
        "State files: "
        + ", ".join(f"{count} {status}" for status, count in counts)
        + ".",
        "",
        "| Package | Status | Pull request | Checks | Worker | This tick |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    porting = {pkg for pkg, entry in states.items() if entry["status"] == "porting"}
    for pkg in sorted(porting | set(prs) | set(workers) | set(actions)):
        status = states.get(pkg, {}).get("status", "")
        pr = f"#{prs[pkg]['number']}" if pkg in prs else ""
        worker = f"[run]({workers[pkg]['html_url']})" if pkg in workers else ""
        lines.append(
            f"| {pkg} | {status} | {pr} | {checks.get(pkg, '')} | {worker} | {actions.get(pkg, '')} |"
        )
    questions = [
        f"- **{pkg}**: {' '.join(entry.get('notes', '').split())}"
        for pkg, entry in states.items()
        if entry["status"] == "needs-maintainer"
    ]
    if questions:
        lines += ["", "### Needs maintainer", "", *questions]
    return "\n".join(lines) + "\n"
