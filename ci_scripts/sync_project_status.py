#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Set the "Python Wheels" project Status of open "<pkg> riscv64 support" issues.

The first rule that matches wins:

1. the package's latest version on pypi.org has a riscv64 wheel:
   "Available Upstream"
2. docs/packages/<pkg>.yaml has at least one version with a published
   release: "Available in RISE PyPI"
3. otherwise: "Todo"

Covers every open issue; closed ones keep their status, and so does an issue
whose pypi.org lookup fails, until the next run.

The website workflow runs this after each deploy. It compares state rather than
reacting to one push, so a skipped or failed run is caught up by the next one.

Needs a token with the ``project`` scope (the GitHub App: organization
"Projects: read and write"):

    gh auth refresh -h github.com -s project
    ci_scripts/sync_project_status.py --dry-run
"""

import argparse
import json
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from github_issues import (
    STATUS_RISE,
    STATUS_TODO,
    STATUS_UPSTREAM,
    TITLE_RE,
    fetch_issues,
    normalize_name,
    project_status,
    set_issue_status,
)

DOCS_DIR = Path(__file__).resolve().parent.parent / "docs" / "packages"

# Each update is two mutations. Usually only a package or two change per run,
# but a backlog would otherwise trip GitHub's secondary rate limit.
PAUSE_SECONDS = 1.5

# The "Package name (on PyPI)" answer of the package-request issue form.
PYPI_NAME_RE = re.compile(
    r"^### Package name \(on PyPI\)\s+([A-Za-z0-9][A-Za-z0-9._-]*)[ \t]*\r?$", re.MULTILINE)


def package_name(issue):
    """The PyPI name given in the form, else the one in the title, which is not
    always the PyPI name (squawk is squawk-cli)."""
    m = PYPI_NAME_RE.search(issue.get("body") or "")
    return normalize_name(m.group(1) if m else TITLE_RE.match(issue["title"]).group(1))


def has_upstream_riscv64(package, retries=3):
    """Whether the latest version on pypi.org has a riscv64 wheel. None when
    pypi.org could not be queried; False when it does not know the package."""
    if not re.fullmatch(r"[a-z0-9-]+", package):
        return False
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(f"https://pypi.org/pypi/{package}/json", timeout=30) as r:
                files = json.load(r)["urls"]
            return any(f["filename"].endswith(".whl") and "riscv64" in f["filename"]
                       for f in files)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return False
        except (OSError, ValueError):
            pass
        if attempt < retries - 1:
            time.sleep(2 ** attempt)
    return None


def has_release(text):
    """Whether a package YAML has at least one version with a published release.

    A version is released once the publish job gave it a `tag` and at least
    one of its `files` a `filename`. A package file can be on main before
    anything is built: it then promises nothing to install. The file is read
    as text, as this script runs without PyYAML.
    """
    versions = re.split(r"^- version:", text, flags=re.MULTILINE)[1:]
    return any(
        re.search(r"^  tag:", version, re.MULTILINE)
        and re.search(r"^    filename:", version, re.MULTILINE)
        for version in versions
    )


def wanted_status(upstream, released):
    if upstream:
        return STATUS_UPSTREAM
    return STATUS_RISE if released else STATUS_TODO


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true",
                        help="Print the issues that would change, change nothing")
    args = parser.parse_args()

    try:
        by_name = fetch_issues(strict=True)
    except RuntimeError as e:
        sys.exit(str(e))

    issues = [(package_name(issue), issue) for group in by_name.values() for issue in group
              if issue["state"] == "OPEN"]
    files = sorted(DOCS_DIR.glob("*.yaml"))
    ours = {normalize_name(path.stem) for path in files}
    released = {normalize_name(path.stem) for path in files if has_release(path.read_text())}
    packages = sorted({package for package, _ in issues})
    with ThreadPoolExecutor(8) as pool:
        upstream = dict(zip(packages, pool.map(has_upstream_riscv64, packages)))

    failed, changed = [], 0
    for package, issue in issues:
        if upstream[package] is None:
            print(f"::warning::{package} #{issue['number']}: pypi.org lookup failed, status kept")
            failed.append(package)
            continue
        status = project_status(issue)
        wanted = wanted_status(upstream[package], package in released)
        if status == wanted:
            continue
        prefix = "[dry-run] would set" if args.dry_run else "[+] set"
        print(f"{prefix} {package} #{issue['number']}: {status} -> {wanted}")
        if args.dry_run:
            changed += 1
            continue
        try:
            set_issue_status(issue["url"], wanted)
            changed += 1
            time.sleep(PAUSE_SECONDS)
        except subprocess.CalledProcessError as e:
            print(f"::warning::{package} #{issue['number']}: {e.stderr.strip()}")
            failed.append(package)

    # Every package we build should have an issue to track it.
    no_issue = sorted(ours - {normalize_name(n) for n in by_name} - set(packages))
    print(f"{changed} issue(s) {'to update' if args.dry_run else 'updated'}, "
          f"{len(failed)} failed, {len(no_issue)} package(s) without an issue")
    if no_issue:
        print("::group::Packages without a '<pkg> riscv64 support' issue")
        print("\n".join(no_issue))
        print("::endgroup::")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
