#!/usr/bin/env python3
"""Decide whether a package iteration can skip the runner-load gate.

Usage: ci-settled.py <package>

Prints one JSON object {"settled": bool, "reason": str}. It is read-only. An
iteration may skip the gate only when the package PR is open, has check runs,
none of them failed, and nobody has commented or reviewed since the head
commit, so the iteration has nothing to repair, push or dispatch. Anything
else, including every error, prints settled=false and the gate stays.
"""
import json
import subprocess
import sys

REPO = "riseproject-dev/python-wheels"
GOOD = {"success", "neutral", "skipped"}


def gh(path):
    """Return the list of pages for a paginated GET."""
    out = subprocess.run(["gh", "api", "--paginate", "--slurp", path], capture_output=True, text=True, check=True)
    return json.loads(out.stdout)


def decide(package):
    prs = [p for page in gh(f"repos/{REPO}/pulls?state=open&head=riseproject-dev:package/{package}") for p in page]
    if len(prs) != 1:
        return False, f"{len(prs)} open package PRs"
    sha = prs[0]["head"]["sha"]
    number = prs[0]["number"]
    runs = [r for page in gh(f"repos/{REPO}/commits/{sha}/check-runs?per_page=100") for r in page["check_runs"]]
    if not runs:
        return False, "no check runs on the head commit"
    bad = [r["name"] for r in runs if r["status"] == "completed" and r["conclusion"] not in GOOD]
    if bad:
        return False, f"failed check runs: {', '.join(bad[:3])}"
    since = subprocess.run(
        ["gh", "api", f"repos/{REPO}/commits/{sha}", "-q", ".commit.committer.date"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    if not since:
        return False, "head commit date unreadable"
    for kind in ("issues", "pulls"):
        for item in (i for page in gh(f"repos/{REPO}/{kind}/{number}/comments?per_page=100") for i in page):
            if item["created_at"] > since and item["user"]["type"] != "Bot":
                return False, "comment since the head commit"
    for item in (i for page in gh(f"repos/{REPO}/pulls/{number}/reviews?per_page=100") for i in page):
        if item.get("submitted_at", "") > since and item["user"]["type"] != "Bot":
            return False, "review since the head commit"
    return True, "PR open, no failed checks, no new feedback"


try:
    ok, reason = decide(sys.argv[1])
except Exception as exc:  # fail closed on any error
    ok, reason = False, f"pre-check error: {exc}"
print(json.dumps({"settled": ok, "reason": reason}))
