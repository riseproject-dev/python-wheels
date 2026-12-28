# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Command line of the package porting pipeline. Run it from the repository root."""

import argparse
import logging
import os
import sys

from . import github, migrate, orchestrator, worker


def main():
    parser = argparse.ArgumentParser(prog="python -m pipeline", description=__doc__)
    parser.add_argument(
        "--log-level",
        choices=("debug", "info", "warning", "error"),
        default="warning",
        help="what the pipeline logs on stderr; `debug` logs every HTTP request with its answer",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    tick = commands.add_parser(
        "tick", help="run one orchestrator tick and print its report"
    )
    tick.add_argument(
        "--push",
        action="store_true",
        help="merge, launch workers and push state changes; without it, change nothing",
    )

    record = commands.add_parser(
        "record",
        help="push the package file, the package branch or the fix commit, and the state file, that a worker session left",
    )
    record.add_argument("package")
    record.add_argument(
        "--triage",
        action="store_true",
        help="the session triaged the package: push its package file when it is `triaged`",
    )
    record.add_argument(
        "--version", help="the version a backfill session repaired; none for a port"
    )
    record.add_argument(
        "--description",
        help="the file in which a port session left the description of the pull request",
    )
    record.add_argument("--run-url", required=True, help="link to the worker run")
    record.add_argument(
        "--failed", action="store_true", help="the session did not succeed"
    )
    record.add_argument(
        "--dry-run",
        action="store_true",
        help="push nothing and print what would be pushed",
    )

    commands.add_parser(
        "migrate", help="one-time split of .queue.yml into .state/port/"
    )

    args = parser.parse_args()
    # The level is the one of the pipeline alone: the libraries it uses log
    # every connection and every cache lookup at the DEBUG level.
    logging.basicConfig(format="%(message)s")
    logging.getLogger(__package__).setLevel(args.log_level.upper())
    if args.command == "tick":
        try:
            report = orchestrator.tick(args.push)
        finally:
            print(github.usage(), file=sys.stderr)
        print(report)
        if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(summary, "a") as stream:
                stream.write(report)
    elif args.command == "record":
        worker.record(
            args.package,
            args.version,
            args.run_url,
            args.failed,
            args.dry_run,
            args.triage,
            args.description,
        )
    else:
        migrate.migrate()


if __name__ == "__main__":
    main()
