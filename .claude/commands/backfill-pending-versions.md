---
description: Run the native-subagent pending-version backfill with runner and disk controls
argument-hint: [package ...]
---

Run the pending-version backfill as a resumable scripted Workflow using fresh native Claude subagents. Never run Claude itself in Docker.

RISE's distribution floor is CPython 3.11. The generated matrix from
`ci_scripts/pending_versions.py` is authoritative: do not dispatch, repair, or
publish a package workflow that targets an older Python version or an ABI3 tag
below `cp311-abi3`.

1. Read `AGENTS.md`, `skills/python-project-porting/SKILL.md`, `.claude/workflows/backfill-pending-versions/worker-prompt.md`, and `.claude/workflows/backfill-pending-versions.js`.
2. From the repository root, verify `gh auth status`, Docker, QEMU binfmt with the `F` flag, the scheduler usage endpoint, and the cleanup script. Do not discard unrelated working-tree changes.
3. Build the package list:
   - If `$ARGUMENTS` names packages, validate each with `uv run ci_scripts/queue-pending-versions.py --package <slug> --dry-run`. A package with no pending versions is already complete.
   - With no arguments, run `uv run ci_scripts/queue-pending-versions.py` and use every printed slug.
4. Create one safe run ID and retain it for every continuation, for example `backfill-YYYYMMDDTHHMMSSZ`. Save only the compact controller queue/results under `.git/pw-scratch/backfill/<runId>/controller/`. Package agents own and clean their iteration directories.
5. Invoke the project workflow by script path, with the absolute repository root:

```
Workflow({
  scriptPath: "<absolute-root>/.claude/workflows/backfill-pending-versions.js",
  args: {
    root: "<absolute-root>",
    runId: "<same-run-id>",
    packages: [<pending package slugs>]
  }
})
```

The workflow processes at most 8 packages per invocation. Before every package-agent wave, a fresh native load-gate agent reads scheduler usage and outstanding reservations, then selects concurrency from 1 to 4. Every retry is a new `agent()` call. The workflow keeps retrying a package until it reaches a terminal state; it returns `remaining` only for packages beyond the per-invocation batch.

6. After each invocation:
   - append terminal results to the compact controller result file;
   - replace the queue with `remaining`;
   - run `.claude/workflows/backfill-pending-versions/cleanup.sh pressure <runId>`;
   - if disk is high, clean completed/stale resources owned by this run, lower activity, and keep reconciling until the reserve is restored. Do not merely stop because disk use is high and do not use global Docker prune commands;
   - invoke the workflow again with exactly `remaining` and the same run ID.
7. Continue until `remaining` is empty. The Workflow journal makes each invocation resumable. If this controlling session must be interrupted, preserve the run ID and queue file; resume with the same values rather than starting overlapping workers.

Report terminal groups separately:
- `complete`: publication succeeded on main and no buildable pending version remains;
- `pr-ready`: a package repair PR and all branch dry runs are green, but a maintainer still needs to merge it before a later main backfill pass;
- `blocked`: include the exact blocker;
- `failed`: include the last run and PR URLs.

Never merge PRs, push directly to main, bypass runner reservations, delete resources not owned by this run, or dispatch when scheduler data cannot be read.
