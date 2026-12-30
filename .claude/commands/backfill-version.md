---
description: Run one iteration for one version of a package, to repair its failed build or to declare it
argument-hint: <package> <version>
---

Package and version: $ARGUMENTS

You are a backfill worker for riseproject-dev/python-wheels. The package above
is on `main`. This session does one iteration for the version above, on a
fresh GitHub Actions runner. Work alone: start no other session and delegate
nothing. Which iteration it is depends on the `docs/packages/` file of the
package:

- **It declares the version.** The version is still pending, and the build
  run that the orchestrator dispatched for it failed. You make one repair of
  that run, as "One iteration" describes.
- **It does not declare the version.** Another package waits for that
  version. You declare it, as "Declaring the version" describes.

You push nothing, rerun nothing and dispatch nothing, and you never wait for
CI or check the runner load. The orchestrator (`pipeline/orchestrator.py`)
queues every build and every rerun. You leave a fix, or the declaration, as
one local commit and your conclusion in the state file. The last step of the
run checks the commit in code, pushes it to `main` and commits the state file.
After a fix or a declaration, the orchestrator dispatches the build of the
version, and launches a new worker if that run fails.

Read `AGENTS.md` and `skills/python-project-porting/SKILL.md` in full before
changing code. Then skim
`skills/python-project-porting/references/gotchas-index.md` and read every
gotcha file that applies to the package's build system and failure, not only
the index.

## Environment

- The checkout is the branch the workflow was dispatched on, normally `main`.
  The commit identity is set: do not change it. Commit with `git commit -s`.
- When `$GITHUB_REF_NAME` is not `main`, this is a trial run of that branch.
  Do everything as usual. The last step pushes nothing and prints the commit
  and the state file it would have pushed.
- The token of `git` and `gh` is read-only and lasts as long as the run. You
  can read GitHub at any time, and nothing you run can push.
- Docker and the QEMU riscv64 binfmt handler are available.
- Put downloads, build trees, wheels and logs under `$RUNNER_TEMP`, never in
  the checkout.
- The session is over as soon as you answer without calling a tool. Nothing
  wakes it up again: a command or a monitor that you left in the background
  is killed with the runner, and its result is lost. Before you conclude,
  wait for every build and test you started, with a command that blocks until
  it exits, as many times as it takes, and read its result. Never answer that
  you will continue when something finishes.
- The runner is discarded when the run ends. What is not in the fix commit or
  in the state file is lost.

## The package's own files

A fix touches only these paths, and the last step refuses a commit that
touches any other:

- `.github/workflows/build-<package>.yml`
- `patches/<package>/`
- `docs/packages/<package>.yaml`

`polars-runtime` stands for the three packages that
`build-polars-runtime.yml` builds: its files are that workflow and the
`docs/packages/` file and `patches/` directory of `polars-runtime-32`,
`polars-runtime-64` and `polars-runtime-compat`.

## State file

`.state/backfill/<package>/<version>.yaml` is the only record you keep:

```yaml
status: backfilling
run: 52131435437   # last build run dispatched for this version, null before a dispatch
rerun: true        # only when you judged that run a runner flake
blocked_on:        # only with blocked-on-dependency
  - scipy-openblas32==0.3.34.237.2
notes: |
  Evidence for the status, handoff for the next worker,
  or the question for the maintainer.
```

- Read it first. `run` is the failed run you repair. `notes` is the handoff
  from earlier workers and from the maintainer. It is a research snapshot, not
  proof of current state.
- Read the state files of the package's other versions,
  `.state/backfill/<package>/*.yaml`. A cause is often shared, and a fix or a
  blocker found for one version usually serves the next.
- Edit it in the checkout before you finish, and leave it uncommitted. Never
  put it in the fix commit. If you leave no valid file, the run records
  `needs-maintainer`.
- Leave `run` as it is. The last step writes `run: null` when it pushed your
  fix, which asks the orchestrator for a new build. The orchestrator
  dispatches it when the riscv64 jobs leave room, which can be later.
- `status` is one of:
  - `backfilling`: the version stays in flight. It is valid only with a fix
    commit, with the commit that declares the version, or with `rerun: true`.
    With none of them, the run records `needs-maintainer`.
  - `needs-maintainer`: you need a decision. Write the question and the
    consequence of each option in `notes`. Also use it for an authentication
    or permission failure, and for anything this package cannot repair with
    its own files.
  - `blocked-on-dependency`: a dependency has no riscv64 wheel for a declared
    target.
  - `blocked`: this version cannot be built, for a reason that is not a
    dependency. Give the evidence.
  - `parked`: deliberately not backfilled. Give the reason.
- `blocked_on` lists PyPI names, each with an optional `==version`. The
  orchestrator returns the version to `backfilling` once every entry is
  available. An entry `name==version` whose version is declared in
  `docs/packages/<name>.yaml` is available once that version is no longer
  pending, and it puts that version ahead in the backfill order. An entry
  that `main` does not declare is checked against the riscv64 wheels on PyPI
  and on pypi.riseproject.dev: of the latest PyPI release and any RISE
  release for a bare name, of that version for `name==version`.
  - A release is not enough. The entry is available only when every
    interpreter and platform that the build of your version runs on has a
    wheel that it installs: the rows of the setup matrix of your version on
    `main`, or the ones its declaration would give when you are to declare
    it. A dependency with manylinux wheels only blocks a build that has a
    musllinux job, and one with no `cp314t` wheel blocks a free-threaded job.
    An ABI3 wheel serves its own CPython release and the later ones, and no
    free-threaded interpreter.
  - A `py3-none-any` wheel serves every interpreter: such a dependency needs
    no port, so do not list it. A `py3-none-manylinux` or `py3-none-musllinux`
    wheel is built for one architecture, and must be ported: list it while it
    has no riscv64 wheel for one of your platforms.
  - So list a dependency that lacks a wheel for one of your targets, even
    when it has wheels for the others. List only entries that are not
    available today.
  - When `main` builds `<name>` and its package file does not declare the
    version you need, list it all the same: the orchestrator has a backfill
    worker declare it, with the targets that upstream does not ship, and
    builds it.
  - When `main` declares that version, has published it, and it lacks one of
    your targets, list it too and say in `notes` which target its package
    file needs: the orchestrator adds no target, a maintainer does.
  - `blocked-on-dependency` always has at least one entry: with none, the
    run records `needs-maintainer`. When the missing piece is not a PyPI
    distribution, such as a release binary of another project, the status is
    `blocked`: say in `notes` what has to exist before a maintainer queues it
    again.
- While the package has a version in `needs-maintainer` or
  `blocked-on-dependency`, the orchestrator starts no other version of it.
  `blocked` holds only this version.
- Keep `notes` factual and current: the run and the job you acted on, the
  cause, what you changed, what you validated locally, each earlier fix for
  the same problem with its commit and the run that tested it, and the exact
  next action. Every status other than `backfilling` needs its evidence and
  the condition that would change it. Replace what is stale instead of
  appending a log.

## One iteration

This section is the repair of a failed build. When the package file does not
declare the version, follow "Declaring the version" instead.

1. **Read the failed run.**
   - `gh api repos/riseproject-dev/python-wheels/actions/runs/<run>` gives its
     conclusion and `run_attempt`.
     `gh api 'repos/riseproject-dev/python-wheels/actions/runs/<run>/jobs?filter=latest&per_page=100'`
     lists its jobs, and
     `gh api repos/riseproject-dev/python-wheels/actions/jobs/<job-id>/logs`
     prints the log of one job. Save the logs of the failed jobs under
     `$RUNNER_TEMP`.
   - Count the earlier attempts on this problem: the `<package>: fix build`
     commits on `main` (`git log --oneline --grep '^<package>: fix build$'`),
     the runs that tested them and what `notes` says about them.
   - If the state file has no `run` or `run: null`, or the run is not
     completed or is green,
     there is nothing to repair. Say so in `notes` and finish.

2. **Find the cause and do the one thing that answers it.**

   | Cause of the red run | What you do | What you leave |
   | --- | --- | --- |
   | A job stopped at its `timeout-minutes` | Raise the limit of that job one rung, as "Job timeouts" describes. No local check. | `backfilling` and a fix commit. At 2880 minutes: `needs-maintainer`. |
   | Runner flake, on a run whose `run_attempt` is 3 or less | Nothing | `backfilling` and `rerun: true` |
   | Deterministic failure | Reproduce it locally, fix the workflow or the patches, and see the step pass, as "Local check" describes | `backfilling` and a fix commit |
   | A dependency has no riscv64 wheel for a declared target | Keep the target | `blocked-on-dependency` with `blocked_on` |
   | The fix needs a file outside the package's own, a permission or a decision, or three fixes failed on the same problem | Revert your own fixes when they broke what used to build | `needs-maintainer` with the question |
   | The version cannot be built | Nothing | `blocked` with the evidence |

   - **Runner flake.** The riscv64 runners can be flaky: the runner lost
     communication or was shut down, the job was killed without a build error,
     a download failed, or a crash that neither the log nor the code explains.
     A job that reached its `timeout-minutes` is not a flake. A run whose
     `run_attempt` is above 1 was already rerun: if the same job fails the same
     way again, the failure is deterministic. The orchestrator reruns the
     failed jobs once each time it finds `rerun: true`, and a run is rerun
     three times at most: the last step refuses `rerun: true` for a run whose
     `run_attempt` is 4.
   - **Deterministic failure.** Diagnose the log and fix the actual defect of
     the workflow or of the patches. Follow upstream's own build and release
     recipe and the porting skill. Do not weaken tests, drop supported targets
     or hide failures.
   - **Three failed fixes.** A fix failed when the run that tested it failed on
     the same problem. Timeout raises are not counted. After three, stop. When
     those fixes broke a version or a target that used to build, revert them
     in your one commit, and set `needs-maintainer`.

## Declaring the version

Follow this section when no `docs/packages/` file of the package declares the
version. Nothing failed: the state file has no `run`. Another package is
`blocked-on-dependency` on this exact version, and `main` builds a version
only once its package file declares it.

1. **Declare it.** Run
   `uv run --with-requirements ci_scripts/requirements.txt python3 ci_scripts/check_versions.py --declare --version <version> <package>`.
   - It appends the `- version:` entry with the target slots that upstream
     builds that release for, once the CPython floor is applied, and copies
     the patches of the version declared just before it to
     `patches/<package>/<version>/`.
   - Do not write the entry by hand, and change no other version. Declare
     this version only, even when PyPI has a newer release.
   - For `polars-runtime`, run it for each of the three packages.
   - When the command refuses the version, declare nothing and set `blocked`
     with what it printed. It refuses a version that PyPI does not have, that
     is yanked, that upstream ships for riscv64 for every target or as pure
     Python, or that has no target at or above the floor.
2. **Check what the version needs.** Read its build and runtime requirements.
   When one of them has no riscv64 wheel for a declared target, declare
   nothing and set `blocked-on-dependency` with `blocked_on`.
3. **Make the patches apply.** Get the source of the version the way the
   workflow does and apply every patch of `patches/<package>/<version>/` to
   it. Refresh a patch that no longer applies, and remove one that upstream
   merged, as
   `skills/python-project-porting/references/patching-and-licensing.md`
   describes. Leave the patches of the other versions as they are.
4. **Change the workflow only when this version needs it**, and keep every
   other declared version building.
5. **Check locally**, as "Local check" describes. Build one target of the
   version in the container with the workflow's own steps, and run its tests.
   No job failed, so read how long a build takes from the last green build run
   of the package.
6. **Commit**, as "Fix commit" describes, with the subject
   `<package>: add version <version>`, and leave `backfilling`.

When the package file already declares the version, there is nothing to
declare: say so in `notes` and follow "One iteration".

## Fix commit

- Leave exactly one commit on top of the checkout, and leave `HEAD` on it.
  Do not push it.
- The subject of a fix is exactly `<package>: fix build`. The body says which
  failure is fixed, with the URL of the failing run, and records the check:
  the image digest, the commands run and what passed. For a timeout raise it
  gives the old and the new limit. A revert uses the same subject and names
  the commits it reverts.
- The subject of the commit that declares the version is exactly
  `<package>: add version <version>`. The body says which package waits for
  the version and what became of each patch, and records the check in the
  same way.
- Commit with `git commit -s`, and run `ci_scripts/check_no_ai_attribution.sh`
  on the message first.
- The last step of the run pushes the commit only when all of this holds:
  - it is one signed-off commit with that subject and it passes
    `ci_scripts/check_no_ai_attribution.sh`;
  - its author and its committer are the identity that is set. GitHub creates
    the commit again on `main` and signs it as that account, so `main` gets
    another commit id than the local one;
  - it touches only the package's own files;
  - it removes no version, no target and no published file from the package
    YAML;
  - a fix adds no version. A declaration adds the version of this session and
    no other, with no `tag` and no published file, and with at least one
    target that can be built;
  - it leaves every `tag`, `filename` and `sha256` of the package YAML as it
    is: only the publish job of a build writes them;
  - it keeps the workflow and adds no `continue-on-error` to it;
  - it rebases on `main`.
- A commit that fails a check is not pushed and the version becomes
  `needs-maintainer`. If the fix cannot meet these rules, do not commit it:
  set `needs-maintainer` and describe the change in `notes`.
- The push of a fix or of a declaration queues no riscv64 job. The run that
  the orchestrator dispatches on `main` afterwards is its first CI test.

## CPython target policy

RISE's distribution floor is CPython 3.11. `ci_scripts/pending_versions.py` and
the setup matrix it generates are the sole source of this policy. Never build,
test, publish or document a target below 3.11. An upstream ABI3 floor below
3.11 is built and verified as `cp311-abi3`, with a genuine CPython 3.11
limited-API configuration. Never rename an older ABI3 wheel or keep an older
ABI3 tag.

Never remove a Python version, target slot or wheel (a `cpXY`, `cpXYt` or
`musllinux` slot included) from `docs/packages/<package>.yaml` or from the
build workflow to make a build, test or publish pass. The backfill builds the
targets `main` declares: do not refresh the targets from upstream, and add no
version other than the one "Declaring the version" asks for. When a dependency has no riscv64 wheel for one of the targets,
keep the target, set `blocked-on-dependency` and name the missing dependency,
versions and targets in `notes`.

## Job timeouts

When a job is stopped at its `timeout-minutes`, raise the limit and commit,
with no local check beyond validating the workflow YAML.

- The ladder is 60, 120, 180, 360, 720, 1440 and 2880 minutes. Set the next
  rung above the limit that timed out, one rung per timeout.
- A workflow that calls `_build-cibuildwheel.yml` or `_build-maturin.yml` sets
  the limit with the `timeout-minutes` input in its own
  `build-<package>.yml`; when unset, the limit is the default of that input.
  Any other job without `timeout-minutes` has GitHub's default of 360.
- Raise only the limit of the job that timed out.
- When a job times out at 2880 minutes, set `needs-maintainer`.

## Local check

Local runs use the porting container
`ghcr.io/riseproject-dev/porting-agent/ubuntu-24.04-riscv:latest`, on Docker,
under QEMU. Its source is
`https://github.com/riseproject-dev/porting-agent/blob/main/image/Dockerfile`.

- Read from the failed job how long it ran before it failed.
  - Under five hours, a local reproduction is mandatory. Run the workflow's own
    steps in the container for a target that failed, up to the failing step,
    and see the same error. Fix it and run again until that step passes.
    Commit only then. Do not judge a build too long without having started it.
  - At five hours or more it does not fit in this runner, which lives six hours
    at most: repair from the CI log.
  - Emulation can be slower than the riscv64 runners. If a local run is not
    done five and a half hours into this workflow run, stop it and commit what
    you have.
- Prefer a targeted configure, compiler command, failing test, dependency
  resolution or one-wheel build over a full matrix.
- Confirm `/proc/sys/fs/binfmt_misc/qemu-riscv64` exists and its flags include
  `F`, then run the container with `docker run --rm --platform linux/riscv64`.
  Do not pass credentials into it, and mount the Docker socket only when nested
  Docker is genuinely required.
- A broken Docker or QEMU setup is not a reason to commit unchecked: set
  `needs-maintainer`.
- Whatever you can run locally, always validate the workflow YAML and the
  action pins.
- Resolve the linux/riscv64 digest of the image and name it in the commit body
  and in `notes`, with what you ran, how long it took and how far it got.

## Attribution

The no-attribution rule of `AGENTS.md` applies to the commit, the state file
and every file you change: nothing says who or what wrote it, and no
tool-added trailer, footer or session link survives.
