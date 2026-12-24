---
description: Run the native-subagent pending-version backfill with runner and disk controls
argument-hint: [package ...] [versions=<ver>,...]
---

Run the pending-version backfill as a resumable scripted Workflow using fresh native Claude subagents. Never run Claude itself in Docker.

RISE's distribution floor is CPython 3.11. The generated matrix from
`ci_scripts/pending_versions.py` is authoritative: do not dispatch, repair, or
publish a package workflow that targets an older Python version or an ABI3 tag
below `cp311-abi3`.

1. Read `AGENTS.md`, `skills/python-project-porting/SKILL.md`, `.claude/workflows/backfill-pending-versions/worker-prompt.md`, and `.claude/workflows/backfill-pending-versions.js`.
2. From the repository root, verify `gh auth status`, Docker, QEMU binfmt with the `F` flag, the scheduler usage endpoint, and the cleanup script. Do not discard unrelated working-tree changes.
3. Build the package list:
   - If `$ARGUMENTS` names packages, validate each with `uv run ci_scripts/queue-pending-versions.py --package <slug> --dry-run`. A package with no pending versions and no open `<slug>: fix build` or `<slug>: add versions` PR is already complete.
   - With no arguments, run `uv run ci_scripts/queue-pending-versions.py` and use every printed slug.
4. Create one safe run ID and retain it for every continuation, for example `backfill-YYYYMMDDTHHMMSSZ`. Save only the compact controller queue/results under `.git/pw-scratch/backfill/<runId>/controller/`. Package agents own and clean their iteration directories.
5. Invoke one project workflow per package by script path, with the absolute
   repository root and the same batch run ID. Pass a singleton `packages`
   array to every workflow. A workflow handles exactly one package and the
   script rejects any other count:

```
Workflow({
  scriptPath: "<absolute-root>/.claude/workflows/backfill-pending-versions.js",
  args: {
    root: "<absolute-root>",
    runId: "<same-batch-run-id>",
    packages: ["<one-pending-package-slug>"]
  }
})
```

A version upgrade adds the optional `versions` arg to the singleton workflow
(`versions: ["<exact-version>", ...]`, one package only). The package agent
declares those versions, with any patches or licensing files they need, and pushes
the `<pkg>: add versions` commit straight to main, with no PR, after the same
local QEMU check as a repair, then monitors and repairs through the usual flow.

A package agent pushes a `<pkg>: fix build` repair straight to main, with no PR, after a local QEMU check; a job timeout is raised one rung and pushed with no check (see the worker prompt). It also pushes an open `fix build` or `add versions` PR that meets that check and has no maintainer review or comment other than a plain approval, closes it and deletes its branch, so include a package named for that reason even when nothing is pending. The backfill opens no PRs and leaves no `package/<pkg>` branches behind; report any branch whose deletion was refused.

For `/backfill-pending-versions pkg1 pkg2 pkg3`, launch three workflow calls,
one per package. Run at most 12 package workflows concurrently. If more
packages are pending, launch later waves as slots finish. Each workflow has one
package agent active at a time. Before every package-agent iteration, its fresh
load-gate agent reads scheduler usage and outstanding reservations. Every retry
is a new `agent()` call.

6. After each package workflow invocation:
   - append its terminal result to the compact controller result file;
   - retain that package and the batch run ID when another invocation is
     required;
   - run `.claude/scripts/cleanup.sh pressure <runId>`;
   - if disk is high, clean completed or stale resources owned by this run,
     lower activity, and keep reconciling until usage is below 85% with at
     least 100 GiB free. Do not merely stop because disk use is high and do not
     use global Docker prune commands;
   - fill the free workflow slot with the next package, or relaunch the same
     package with a singleton `packages` array and the same run ID when its
     result requires continuation.
7. Continue until every package reaches a terminal state. The Workflow journal
   makes each invocation resumable. If this controlling session must be
   interrupted, preserve the batch run ID and compact per-package results;
   resume with the same values rather than starting overlapping workers.

Report terminal groups separately:
- `complete`: publication succeeded on main and no buildable pending version remains;
- `pr-ready`: a package PR left for the maintainer (a `fix build` or `add versions` PR with a review or comment, or touching other files) and all its branch dry runs are green, but it needs a merge before a later main backfill pass;
- `blocked`: include the exact blocker;
- `failed`: include the last run and PR URLs.

Never merge PRs, push directly to main (except the package agent's `add versions` and `fix build` pushes), bypass runner reservations, delete resources not owned by this run, or dispatch when scheduler data cannot be read.
