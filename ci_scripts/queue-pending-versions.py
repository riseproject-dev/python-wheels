#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
# /// script
# requires-python = ">=3.10"
# dependencies = ["pyyaml"]
# ///
"""List packages with pending versions and optionally dispatch a batch.

A version is pending when it has no release tag or when any expected file has
no filename, matching ci_scripts/pending_versions.py and _setup.yml.

Without --batch or --package, this command only prints package names. With
--batch N, it dispatches up to N corresponding build workflows on main. Each
--package limits the operation to that package and, when --batch is omitted,
dispatches every named package that has pending versions. The workflow's empty
version input selects all pending versions. Packages whose build-<package>.yml
workflow is absent are listed but cannot be dispatched.

The orchestrator (pipeline/orchestrator.py) backfills the pending versions, one
version of a package at a time and at most 12 versions in flight. Use this
command to list the pending packages by hand. Its dispatch options bypass the
limits of the orchestrator: the caller checks the runner load.

Examples:

    uv run ci_scripts/queue-pending-versions.py
    uv run ci_scripts/queue-pending-versions.py --batch 10
    uv run ci_scripts/queue-pending-versions.py --package numpy
    uv run ci_scripts/queue-pending-versions.py --package numpy --package scipy
    uv run ci_scripts/queue-pending-versions.py --package numpy --dry-run
"""

import argparse
import os
import subprocess
import sys
from pathlib import Path

from pending_versions import declares_port, is_pending, load_versions, python_matrix

REPO_ROOT = Path(__file__).resolve().parent.parent
DOCS_DIR = REPO_ROOT / "docs" / "packages"
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
DEFAULT_REPOSITORY = "riseproject-dev/python-wheels"


def positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def pending_packages(focused: list[str] | None = None) -> list[str]:
    if focused:
        packages = list(dict.fromkeys(focused))
        missing = [package for package in packages if not (DOCS_DIR / f"{package}.yaml").is_file()]
        if missing:
            raise SystemExit(
                "unknown package(s): " + ", ".join(missing)
                + "; expected docs/packages/<package>.yaml"
            )
    else:
        # A package that is still being ported has no workflow to dispatch.
        packages = [
            path.stem
            for path in sorted(DOCS_DIR.glob("*.yaml"))
            if not declares_port(path.stem)
        ]
    return [
        package
        for package in packages
        if any(is_pending(entry) for entry in load_versions(package))
    ]


def workflow_path(package: str) -> Path:
    return WORKFLOWS_DIR / f"build-{package}.yml"


def pending_job_count(package: str) -> int:
    entries = load_versions(package)
    selected = {str(entry["version"]) for entry in entries if is_pending(entry)}
    matrix, _ = python_matrix(package, entries, selected)
    return len(matrix)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--batch",
        type=positive_int,
        metavar="N",
        help="dispatch up to N pending package workflows; without --package, omit to only list packages",
    )
    parser.add_argument(
        "--package",
        action="append",
        default=[],
        metavar="PACKAGE",
        help="focus on this package and dispatch it if pending; repeat for multiple packages",
    )
    parser.add_argument(
        "--repo",
        default=os.environ.get("GITHUB_REPOSITORY", DEFAULT_REPOSITORY),
        help="GitHub repository to dispatch in (default: %(default)s)",
    )
    parser.add_argument(
        "--ref", default="main", help="git ref to dispatch (default: %(default)s)"
    )
    parser.add_argument(
        "--cancel-in-progress",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="allow dispatched workflows to cancel an in-progress run in the same "
        "concurrency group (default: false)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="show which workflows would be dispatched without dispatching them",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    packages = pending_packages(args.package)
    for package in packages:
        print(package)

    if not packages:
        return 0

    if args.batch is None and not args.package:
        return 0

    dispatchable = [package for package in packages if workflow_path(package).is_file()]
    missing = [package for package in packages if not workflow_path(package).is_file()]
    for package in missing:
        print(
            f"warning: {package}: {workflow_path(package).relative_to(REPO_ROOT)} is missing; "
            "cannot dispatch",
            file=sys.stderr,
        )

    selected = dispatchable[: args.batch] if args.batch is not None else dispatchable
    failures = 0
    dispatched = 0
    for package in selected:
        workflow = workflow_path(package).name
        job_count = pending_job_count(package)
        if not job_count:
            print(f"warning: {package}: no buildable pending riscv64 jobs; skipping", file=sys.stderr)
            continue
        command = [
            "gh",
            "workflow",
            "run",
            workflow,
            "--repo",
            args.repo,
            "--ref",
            args.ref,
            "--field",
            f"cancel-in-progress={str(args.cancel_in_progress).lower()}",
        ]
        if args.dry_run:
            print(
                f"would dispatch {workflow} on {args.repo}@{args.ref} "
                f"with cancel-in-progress={str(args.cancel_in_progress).lower()} "
                f"({job_count} riscv64 jobs)",
                file=sys.stderr,
            )
            dispatched += 1
            continue
        result = subprocess.run(command, cwd=REPO_ROOT, check=False)
        if result.returncode:
            failures += 1
            print(f"error: could not dispatch {workflow}", file=sys.stderr)
        else:
            dispatched += 1
            print(f"dispatched {workflow} ({job_count} riscv64 jobs)", file=sys.stderr)

    action = "would dispatch" if args.dry_run else "dispatched"
    successful = dispatched
    print(
        f"{action} {successful} of {len(packages)} pending package workflows",
        file=sys.stderr,
    )
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
