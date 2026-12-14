---
description: Run native-subagent new-package ports with runner and disk controls
argument-hint: [package ...]
---

Run new-package porting as resumable scripted Workflows using fresh native
Claude subagents. Never run Claude itself in Docker.

RISE's distribution floor is CPython 3.11. The generated matrix from
`ci_scripts/pending_versions.py` is authoritative: do not build, test, dispatch
or publish a package workflow that targets an older Python version or an ABI3
tag below `cp311-abi3`.

1. Read `AGENTS.md`, `skills/python-project-porting/SKILL.md`,
   `.claude/workflows/port-package/worker-prompt.md`, and
   `.claude/workflows/port-package.js`.
2. From the repository root, verify `gh auth status`, Docker, QEMU riscv64
   binfmt with the `F` flag, the scheduler usage endpoint, and the cleanup
   script. If QEMU is absent, set it up with a privileged binfmt registration
   container. Do not discard unrelated working-tree changes.
3. Build the package list:
   - Fetch
     `https://raw.githubusercontent.com/riseproject-dev/python-wheels/refs/heads/gh-pages/dashboard/results.json`.
     A candidate must have both `riscv64_wheel == false` and
     `rise_registry == false`. Preserve dashboard order because it is
     highest-download first.
   - If `$ARGUMENTS` names packages, normalize and deduplicate them, preserve
     their supplied order, and verify that every package meets the dashboard
     predicate.
   - With no arguments, use the earliest candidates whose known dependency
     closure is available and which have no recorded fundamental blocker.
     Reconcile `.queue.yml` against `origin/main`, all PR states and the RISE
     registry before treating an old entry as current.
   - Query `https://pypi.org/pypi/<pkg>/json` before launch to confirm the
     project has a current release. The package agent must use live
     `info.version` and release files for the authoritative version.
4. Create one safe batch run ID and retain it for every continuation, for
   example `port-YYYYMMDDTHHMMSSZ`. Save only compact controller results under
   `.git/pw-scratch/backfill/<runId>/controller/`. Package agents own and clean
   their iteration directories.
5. Invoke one project workflow per package by script path, with the absolute
   repository root and the same batch run ID:

```
Workflow({
  scriptPath: "<absolute-root>/.claude/workflows/port-package.js",
  args: {
    root: "<absolute-root>",
    runId: "<same-batch-run-id>",
    package: "<one-package-slug>"
  }
})
```

For `/port-package pkg1 pkg2 pkg3`, launch three workflow calls, one per
package. Run at most 12 package workflows concurrently. If more packages are
requested, launch later waves as slots finish. Every package workflow runs only
one package agent at a time, and every retry is a new `agent()` call.

6. After each workflow invocation:
   - append its compact result to the controller result file;
   - retain the package and batch run ID when another invocation is required;
   - run `.claude/scripts/cleanup.sh pressure <runId>`;
   - if disk is high, clean completed or stale resources owned by this run,
     lower activity, and keep reconciling until usage is below 85% with at
     least 100 GiB free. Do not merely stop because disk use is high and do not
     use global Docker prune commands;
   - fill the free workflow slot with the next package, or relaunch the same
     package with the same run ID when its result requires continuation.
7. Continue until every requested package reaches a terminal state or a
   maintainer-owned `pr-ready` or `publishing` state. If this controlling
   session must be interrupted, preserve the batch run ID and compact result
   file; resume with the same values rather than starting overlapping workers.

Report terminal groups separately:
- `published`: publication succeeded and the RISE registry artifact is live;
- `pr-ready`: the package PR and all branch dry runs are green, but a
  maintainer still needs to merge it;
- `publishing`: the PR merged and publication verification remains;
- `blocked-on-dependency`, `blocked`, `no-gap`, `parked`, or `not-applicable`:
  include the exact evidence and unblock or reconsideration condition;
- `failed`: include the last run and PR URLs.

The workflow gates each package iteration on runner load, except an iteration
that a read-only check (`.claude/scripts/ci-settled.py`) finds has nothing to
push or dispatch; the first iteration is always gated.

Never merge PRs, push package changes directly to main, bypass runner
reservations, delete resources not owned by this run, dispatch when scheduler
data cannot be read, or run two workflows for the same package.
