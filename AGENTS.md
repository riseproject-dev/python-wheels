# AGENTS.md - python-wheels

## Porting a package to riscv64

To add a package's riscv64 wheel build to this repository, published to
`pypi.riseproject.dev`, use the **`python-project-porting` skill**. It contains
the working loop, hard rules, the anatomy of `build-<pkg>.yml`, gotchas, and
the patching, licensing, and PR steps.

- Start at [`skills/python-project-porting/SKILL.md`](skills/python-project-porting/SKILL.md).
  The skill is also available at `.claude/skills/python-project-porting/` for
  auto-discovery. Read its navigator before porting a package.
- Detailed references are in `skills/python-project-porting/references/`:
  - `gotchas-index.md` and `gotchas/` contain the numbered, topic-organized
    gotchas. Skim the index before a port to find the applicable guidance.
  - `workflow-anatomy.md` explains `build-<pkg>.yml`.
  - `patching-and-licensing.md` covers patches and `Upstream-Status:` types.
  - `pr-and-publishing.md` covers post-merge publishing, issues, projects, and
    PR conventions.
  - `environment-and-auth.md` covers file locations, commit identity, and token
    scopes.

Gotchas are cited throughout the repository, including workflow comments, as
**"gotcha N"** and sometimes **"CLAUDE.md gotcha N"**. Resolve them through
the number-to-file table in
`skills/python-project-porting/references/gotchas-index.md`, then run
`grep -n '^N\. ' skills/python-project-porting/references/gotchas/<file>` or
search the entire `gotchas/` directory.

## CRITICAL: CPython distribution floor

RISE supports **CPython 3.11 and newer**. This is a distribution floor, not a
claim that every package supports every newer CPython release. A package that
only supports 3.12 or later must start at 3.12; a package that supports an
older CPython release must still never cause RISE to build, test, publish, or
document a target below 3.11.

`ci_scripts/pending_versions.py` is the single source of truth for this policy.
Its generated setup matrix is authoritative. Do not add a package-local Python
floor, hard-code an older interpreter, or duplicate the floor in another
script or workflow.

- Omit ordinary CPython targets below 3.11.
- Clamp an upstream ABI3 target below the floor to `cp311-abi3`. For example,
  do not build or publish `cp39-abi3` or `cp310-abi3`.
- An ABI3 tag is an installation promise. Configure the project to genuinely
  compile against the CPython 3.11 limited API and verify the emitted wheel tag.
  Renaming an older ABI3 wheel is prohibited.
- Free-threaded CPython is a distinct ABI. Build it only when the package and
  the central matrix declare a supported free-threaded target.
- Preserve old published metadata unless deliberately rebuilding that release;
  all newly built and republished wheels must meet this floor.

## CRITICAL: riscv64 runner load

Any workflow, script, or agent loop that triggers a large number of CI builds
(bulk `gh workflow run`, mass rebuilds, backfills, nightly upgrade rollouts,
opening or updating many PRs at once) **MUST** check the load on the riscv64
runners before every dispatch for the `riseproject-dev` entity, and keep
checking while it runs:

    https://riseriscvrunnerappqdvknz9s-scheduler.functions.fnc.fr-par.scw.cloud/usage.json

Count the entries of `jobs[]` whose `entity_name` is `riseproject-dev`. These
include jobs from every repository of the organization, not only this one.

- Do not schedule a new package when `pending` + `running` jobs for
  `riseproject-dev` is already 50 or more.
- Do not schedule a new package when `running` jobs for `riseproject-dev` is
  already 40 or more. A dispatch may temporarily take the queue over 50 after
  its matrix expands; that short overshoot is acceptable.

Rules that follow from this:

- Budget by **jobs**, not workflow runs. One dispatch of `build-<pkg>.yml`
  queues one riscv64 job per matrix entry (`pending_versions.py --python-matrix`),
  which can be hundreds. Use one version per dispatch for exceptionally large
  matrices so an acceptable short overshoot does not become an enormous queue.
- Count jobs you dispatched that do not appear in `usage.json` yet: GitHub
  queues the riscv64 jobs of a run only after its `setup` job ends.
- If `usage.json` is unreachable or cannot be parsed, stop dispatching. Never
  assume capacity is free.

## CRITICAL: long-running agent disk discipline

Bulk backfills and build-repair loops can run for weeks. The coordinating agent
and every native Claude subagent **MUST** treat disk space as a bounded shared
resource.

- Launch a fresh native Claude subagent for every package iteration. An agent
  that inspects one CI result or makes one repair must return; the next iteration
  gets a new agent. Do not run Claude itself in Docker.
- Give every writing agent a package-specific worktree under
  `.claude/worktrees/backfill/<run>/<package>/<iteration>/`. Put every build
  tree, wheel, downloaded archive, log, and cache for that iteration under
  `.git/pw-scratch/backfill/<run>/<package>/<iteration>/`. Never use `/tmp`, the
  home directory, an anonymous Docker volume, or an untracked cache elsewhere.
- Record the worktree, scratch directory, Docker container names/IDs, image IDs,
  and any named volumes in the iteration manifest before expensive work.
  Cleanup must be idempotent and driven from manifests and backfill labels, not
  from broad global prune commands.
- Check free bytes, the sizes of backfill worktrees/scratch directories, and
  `docker system df` before every agent wave and after every iteration. At 85%
  filesystem use or less than 100 GiB free, **clean up instead of stopping**:
  remove completed/stale backfill worktrees and scratch directories, stopped
  labeled containers, run-owned volumes and derived images, then remeasure.
  Lower concurrency and continue cleanup/retry until the reserve is restored.
  Never delete resources not owned by the current backfill run.
- On success, failure, cancellation, or timeout: remove the iteration's labeled
  containers, named volumes and derived images, remove its worktree with
  `git worktree remove --force`, run `git worktree prune`, then remove its scratch
  directory. On startup and under disk pressure, reconcile stale resources from
  this backfill run before launching more agents.
- Shared input images are the exception to per-iteration deletion. Track their
  immutable image IDs and reference counts in the run manifest. Delete a shared
  image at final shutdown only if this run pulled it and no active iteration
  uses it. Never run `docker system prune`, `docker image prune -a`, or an
  equivalent host-wide cleanup.
- Cap concurrent native subagents initially at 4. Lower the cap when measured
  per-iteration peak usage would threaten the 100 GiB reserve. Keep a
  per-package peak byte count so later waves reserve realistic space.

For a workflow repair, use
`ghcr.io/riseproject-dev/porting-agent/ubuntu-24.04-riscv:latest` under QEMU
where it can reproduce the failure or validate the changed path before another
GitHub run. Its source of truth is
`https://github.com/riseproject-dev/porting-agent/blob/main/image/Dockerfile`.
Resolve and record the exact linux/riscv64 image digest, verify the
`qemu-riscv64` binfmt `F` flag, and prefer a targeted configure, compile,
failing test, or one-wheel reproduction over an unbounded full matrix. Do not
spend GitHub runner capacity on syntax, dependency, compiler, or test mistakes
that this image can catch locally. Clean its containers and package-specific
artifacts at the end of every iteration.
