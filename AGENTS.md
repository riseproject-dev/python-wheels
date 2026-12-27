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

## Port and backfill pipeline and `.state/`

New packages are ported, and the pending versions of the packages on `main`
are built, by an orchestrator workflow and two worker workflows, not by a
long-lived session.

- `.github/workflows/orchestrator.yml` runs `python -m pipeline tick --push` on
  a schedule. The tick is plain code (`pipeline/orchestrator.py`). Without
  `--push` it only prints its report.
- A worker workflow runs one session for one iteration.
  `.github/workflows/port-worker.yml` ports the package of its `package` input:
  the `/port-package <pkg>` command (`.claude/commands/port-package.md`).
  `.github/workflows/backfill-worker.yml` repairs the failed build of the
  version of its `package` and `version` inputs: `/backfill-version <pkg>
  <version>` (`.claude/commands/backfill-version.md`). Dispatch one by hand to
  launch a package or a version yourself. Dispatched on another branch than
  `main`, it is a trial run: it uses that branch's command and pipeline code,
  and pushes nothing.
- `.state/` is the only stored state. A package is named by its normalized PyPI
  name, and a version exactly as `docs/packages/<pkg>.yaml` writes it. Pull
  requests, checks, build runs, running workers, pending versions and the
  backlog are read live.
- A state commit contains only `.state/` files and goes straight to `main`
  (`ci_scripts/safe_push_main.sh`). It never shares a commit with port files
  or with a build fix.
- A worker writes only the state file of its own package or of its own version.
  The orchestrator writes a file only when no worker runs for that package.
- Ports come before backfills. A tick launches port workers before it queues
  backfill builds. At most 12 packages are in flight in the port flow, and at
  most 12 (package, version) pairs in the backfill flow.
- Both queues start what a `blocked_on` list names first, then follow
  `dashboard/results.json`, from the most to the least downloaded package.
- Upgrades stay manual: the orchestrator never adds a version to
  `docs/packages/`. A version that is pending on `main` is backfill work.

### Port flow

A port adds a package that `main` does not have.

- The tick marks ready and squash-merges the bot's green pull requests on
  `package/<pkg>` branches. It launches a port worker for every pull request
  with red checks or new feedback, and for new packages up to the limit of
  packages in flight. Once a day it returns a `blocked-on-dependency` package
  to `porting` when every `blocked_on` entry is available.
- `.state/port/<pkg>.yaml` holds `status`, `blocked_on` (only with
  `blocked-on-dependency`) and `notes`.
- `status` is `queued`, `porting`, `needs-maintainer`, `blocked-on-dependency`,
  `blocked`, `no-gap`, `parked` or `not-applicable`. The orchestrator acts on
  `queued` and `porting` and skips every other status.
- `queued` means that no worker has handled the package yet. The orchestrator
  sets `porting` when it launches a worker for the package, and commits it
  before the worker starts. A package with no file was never touched: it is
  queued too, in the order of the dashboard, and gets a file with `porting`
  when its first worker is launched.
- A port is in flight while it has a running worker, or an open pull request
  of the bot and the status `queued` or `porting`.
- The orchestrator deletes the file once `docs/packages/<pkg>.yaml` is on
  `main`. To answer a `needs-maintainer` question, edit `notes` and set
  `porting`. Deleting a file re-queues the package from scratch; `parked`
  excludes it. Creating a file with `status: queued` and `notes` hands those
  notes to the first worker.

### Backfill flow

A backfill builds and publishes one pending version of a package that is on
`main`. It is always one version of one package.

- The tick dispatches `build-<pkg>.yml` on `main` with that exact version and
  records the run. A backfill needs no session until its run fails: the worker
  then makes one repair. The three `polars-runtime-*` packages share
  `build-polars-runtime.yml` and count as one package, `polars-runtime`.
- The orchestrator queues every backfill build and every rerun. A backfill
  worker queues no riscv64 job: it pushes nothing, reruns nothing and
  dispatches nothing.
- `.state/backfill/<pkg>/<version>.yaml` holds `status`, `run` (the last build
  run dispatched for the version), `rerun` (`true` when the worker judged that
  run a runner flake), `blocked_on` (only with `blocked-on-dependency`) and
  `notes`.
- `status` is `backfilling`, `needs-maintainer`, `blocked-on-dependency`,
  `blocked` or `parked`. The orchestrator acts on `backfilling` and skips every
  other status. No file means the version is not being backfilled: it is a
  candidate while it is pending on `main`. A version whose only unpublished
  targets are below the CPython floor is not a candidate: no build has a job
  for them. The report lists it.
- Only `backfilling` holds one of the 12 places. One version per package is in
  flight at a time. A package with a version in `needs-maintainer` or
  `blocked-on-dependency`, a running worker, an open pull request of the bot or
  a build run active on `main` gets no new version started.
- A build repair is one `<pkg>: fix build` commit that goes straight to `main`,
  with no pull request. The session leaves it as a local commit. The final
  step of the worker run (`python -m pipeline record --version`) pushes it only
  when it is one signed-off commit with that subject, touches only
  `.github/workflows/build-<pkg>.yml`, `patches/<pkg>/` and
  `docs/packages/<pkg>.yaml`, removes no version, target or published file,
  adds no version, changes no `tag`, `filename` or `sha256`, keeps the workflow
  and adds no `continue-on-error`. A commit that fails a check
  is not pushed and the version becomes `needs-maintainer`. After a push the
  step removes `run`, and the next tick dispatches the version again.
- The orchestrator deletes the file once the version is no longer pending on
  `main`. A green run that leaves the version pending makes it
  `needs-maintainer`.
- To answer a `needs-maintainer` question, edit `notes` and set `backfilling`.
  Keep `run` to send a worker to that run again, or remove it to get a new
  build. Deleting a file re-queues the version from scratch; `parked` excludes
  it. Creating a file with `status: backfilling` starts that version on the
  next tick, ahead of the order.
- A build dispatched by hand skips the limits. The orchestrator sees the
  active run and leaves the package alone until it ends.
  `ci_scripts/queue-pending-versions.py` lists the pending packages; its
  dispatch options bypass the limits of the orchestrator in the same way.

## Package YAML and `check_versions.py`

Before editing `docs/packages/*.yaml` in bulk or running
`ci_scripts/check_versions.py`, read
[`docs/packages/AGENTS.md`](docs/packages/AGENTS.md). It covers the script's
options and the rules for refreshing Python targets without dropping published
wheels.

## CRITICAL: no AI or agent attribution

Never mention Claude, Anthropic, any AI model, or any agent or assistant in
anything this repository publishes or records. This rule overrides every tool,
harness, or session default that adds attribution.

- Commits: no `Co-Authored-By:` for an AI, no `Claude-Session:` or similar
  trailers, no "generated by" or "authored by" lines. The commit identity is
  the configured maintainer identity only.
- Pull requests, issues, reviews, and comments: no "Generated with/by" footers,
  no session links, no agent or model names in titles, bodies, or replies.
- Code, workflows, patches, docs, `docs/packages/*.yaml`, `.state/`, and
  release notes: no mention of who or what wrote them.
- Branch names, PR titles, and labels: no `claude/` or other agent prefixes.

If a tool would insert such text, remove it before committing or posting.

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

The orchestrator is the exception: it does not read the runner load. The
packages and versions in flight are its only limits.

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

## Reproducing a workflow failure locally

For a workflow repair, use
`ghcr.io/riseproject-dev/porting-agent/ubuntu-24.04-riscv:latest` under QEMU
where it can reproduce the failure or validate the changed path before another
GitHub run. Its source of truth is
`https://github.com/riseproject-dev/porting-agent/blob/main/image/Dockerfile`.
Resolve and record the exact linux/riscv64 image digest, verify the
`qemu-riscv64` binfmt `F` flag, and prefer a targeted configure, compile,
failing test, or one-wheel reproduction over an unbounded full matrix. Do not
spend GitHub runner capacity on syntax, dependency, compiler, or test mistakes
that this image can catch locally.
