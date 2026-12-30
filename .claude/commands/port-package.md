---
description: Run one port iteration for one new package
argument-hint: <package>
---

Package: $ARGUMENTS

You are a port worker for riseproject-dev/python-wheels. This session does one
iteration on the package above, on a fresh GitHub Actions runner. Work alone:
start no other session and delegate nothing.

A triage worker already decided that the package needs a port, and left
`docs/packages/<package>.yaml` on `main` with the one version to build
(`.claude/commands/triage-package.md`). That version is the `version` of the
state file. You write the build workflow for it.

You push nothing, you open and edit no pull request, and you rerun nothing.
You leave your commits on a local `package/<package>` branch, the description
of the pull request in a file and your conclusion in the state file. The last
step of the run checks the commits in code, pushes the branch, opens the draft
pull request or corrects the open one, and commits the state file.

You never wait for CI, never dispatch a build, never mark a pull request
ready, never merge and never check the runner load. The orchestrator
(`pipeline/orchestrator.py`) reads GitHub on its next tick. The run that the
pull request raises builds nothing, because `main` already declares the
version: the orchestrator dispatches the build of that one version on the
branch of the pull request. It launches a new worker when that build or a
check is red or a maintainer left feedback. It merges when the checks and that
build are green, and then builds and publishes the version on `main`.

Read `AGENTS.md` and `skills/python-project-porting/SKILL.md` in full before
changing code. Then skim
`skills/python-project-porting/references/gotchas-index.md` and read every
gotcha file that applies to the package's build system and failure, not only
the index.

## Environment

- The checkout is the branch the workflow was dispatched on, normally `main`.
  The commit identity is set: do not change it. Commit with `git commit -s`.
- The token of `git` and `gh` is read-only and lasts as long as the run. You
  can read GitHub at any time. A push, a pull request edit or a rerun fails,
  whenever you try it: the last step of the run makes them with its own token.
- When `$GITHUB_REF_NAME` is not `main`, this is a trial run of that branch.
  Do everything as usual. The last step pushes nothing and prints the
  commits, the description and the state file it would have pushed.
- Docker and the QEMU riscv64 binfmt handler are available.
- Put downloads, build trees, wheels and logs under `$RUNNER_TEMP`, never in
  the checkout.
- The session is over as soon as you answer without calling a tool. Nothing
  wakes it up again: a command or a monitor that you left in the background
  is killed with the runner, and its result is lost. Before you conclude,
  wait for every build and test you started, with a command that blocks until
  it exits, as many times as it takes, and read its result. Never answer that
  you will continue when something finishes.
- The runner is discarded when the run ends. What is not in a commit on the
  local `package/<package>`, in the description file or in the state file is
  lost.

## State file

`.state/port/<package>.yaml` is the only record you keep:

```yaml
status: porting
version: 4.4.0     # the version to port, which you never change
run: 52163354861   # the build dispatched on the branch, null before a dispatch
rerun: true        # only when you judged the red runs a runner flake
blocked_on:        # only with blocked-on-dependency
  - shiboken6==6.12.1
notes: |
  Evidence for the status, handoff for the next worker,
  or the question for the maintainer.
```

- Read it first when it exists. `notes` is the handoff from earlier workers and
  from the maintainer. It is a research snapshot, not proof of current state.
- Edit it in the checkout before you finish, and leave it uncommitted. The last
  step of the run commits it alone to `main`. Never add it to the package
  branch. If you leave no valid file, the run records `needs-maintainer`.
- `status` is one of:
  - `porting`: work is in flight. Use it whenever a pull request is open or the
    next worker should continue. Never leave `queued` or `triaged`, which are
    the statuses of a package before its port worker. The last step pushes
    the branch and opens or corrects the pull request only with `porting`.
    It then expects a new commit on the branch or `rerun: true`: with
    neither, the run records `needs-maintainer`.
  - `needs-maintainer`: you need a decision. Write the question and the
    consequence of each option in `notes`. Also use it for an authentication or
    permission failure, and for anything this package cannot repair by itself.
  - `blocked-on-dependency`: a genuine gap exists but a runtime, build or test
    dependency is unavailable.
  - `blocked`: a genuine gap exists but a non-dependency technical, legal or
    infrastructure constraint prevents a valid port.
  - `no-gap`: riscv64 users already have equivalent support, such as a
    universal wheel or the source build every Linux architecture uses.
  - `parked`: real but deliberately deferred, for example obsolete, superseded
    or unverifiable.
  - `not-applicable`: not a distinct porting target, such as a demo, a
    placeholder or a non-package artifact.
- With any other status than `porting` the last step commits only the state
  file. Commits you left on the branch are lost: put what the next worker
  needs in `notes`.
- Leave `run` as it is. The last step writes `run: null` when it pushed your
  commits, which asks the orchestrator for the build of the new head commit.
  The orchestrator dispatches it when the riscv64 jobs leave room, which can
  be later.
- Leave `version` as it is. It is the version that the port builds: the
  orchestrator dispatches the build of the pull request with it, and
  backfills it once the pull request is merged. The last step of the triage
  wrote it, and only the maintainer changes it. Whatever you write, the last
  step keeps the one that `main` has.
- `rerun: true` asks the orchestrator to rerun the failed jobs of the red runs
  of the pull request, once. A run is rerun three times at most. See
  "Repair". Remove a `rerun` that an earlier worker left.
- `blocked_on` lists PyPI names, each with an optional `==version`. The
  orchestrator returns the package to the port flow once every entry is
  available. An entry `name==version` whose version is declared in
  `docs/packages/<name>.yaml` is available once that version is no longer
  pending, and it puts that version ahead in the backfill order. An entry
  that `main` does not declare is checked against the riscv64 wheels on PyPI
  and on pypi.riseproject.dev: of the latest PyPI release and any RISE
  release for a bare name, of that version for `name==version`.
  - A release is not enough. The entry is available only when every
    interpreter and platform that the build of your version runs on has a
    wheel that it installs: the rows of the setup matrix of your version on
    `main`. A dependency with manylinux wheels only blocks a build that has a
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
- Keep `notes` factual and current: the evidence for the status, the dependency
  and blocker checks, what was validated locally, the pull request and run you
  acted on, and the exact next action. Every status other than `porting` needs
  its evidence and the condition that would change it. Replace what is stale
  instead of appending a log.

## One iteration

Settle the current state first, then do exactly one phase.

1. **Settle the current state.**
   - Query `https://pypi.org/pypi/<package>/json`. The live `info.version` and
     release files are the authoritative latest version.
   - Inspect `origin/main`, the pull requests on `package/<package>` in every
     state, the newest relevant Actions runs and
     `https://pypi.riseproject.dev/simple/<package>/`.
   - Run `git fetch origin
     "+refs/heads/package/<package>:refs/remotes/origin/package/<package>"`:
     the checkout holds only `main`. When the branch exists, check it out as
     the local branch `package/<package>` and work on top of its commits,
     whoever wrote them. Never start an existing branch again from `main`.
     Create it from the current `origin/main` only when it does not exist.
   - Rebase an existing branch on `main` only when its base is stale. The last
     step pushes a rebased branch only when it was rebased from the commit you
     fetched. A rebase makes every commit of the branch a new one: never
     rebase a branch that has a commit of another author, which the last step
     cannot sign in the name of that author.
   - Read the conversation comments, submitted reviews and inline comments of
     the pull request. Every unresolved maintainer request is required unless it
     conflicts with a hard repository rule. Do not reply on GitHub.

2. **Check the triage**, when no pull request is open.
   - `docs/packages/<package>.yaml` must be on `main` and declare the
     `version` of the state file. When it does not, set `needs-maintainer` and
     say what you found. Do the same when the state file has no `version`:
     a port must have one, and you do not choose it.
   - Port that version, even when PyPI has a newer release by now or the
     package file declares other versions: say so in `notes`. The orchestrator
     declares the versions that upstream released since the triage, and they
     are built on `main` once the package is ported.
   - The triage in `notes` is a snapshot. When what you find contradicts it (no
     genuine riscv64 wheel gap, a dependency without a riscv64 wheel, a
     constraint that prevents a valid port), finish with the status the
     evidence requires and write the evidence in `notes`.
   - Otherwise continue with the next phase in this session.

3. **Implement**, when the triage holds and no pull request is open.
   - Follow the porting skill and upstream's own build and release recipe.
     Where the skill has a port add `docs/packages/<package>.yaml` in its pull
     request, or says that the run of the pull request builds the pending
     versions, this command takes precedence.
   - A port adds files only under `.github/workflows/build-<package>.yml` and
     `patches/<package>/<version>/`. Never add a helper script, Dockerfile,
     fixture or new top-level path. Write transient files from workflow
     heredocs.
   - `docs/packages/<package>.yaml` is already on `main`. Change it in the pull
     request only to correct `source-code` or `license`, or to add a key the
     port needs on its version, such as `patched` or `license`. Never add,
     remove or rename a version or a target in it: the orchestrator counts the
     riscv64 jobs of the port from the file on `main`.
   - Derive interpreters and wheel tags from the setup matrix; never hard-code
     them. Compare `python3 ci_scripts/pending_versions.py --python-matrix
     <package>` (rows `version, python, python-version, wheel-tag, abi3-floor,
     target, platform`) with the workflow. Build jobs take
     `include: ${{ fromJSON(needs.setup.outputs.matrix) }}`; `cibw-build` is
     `${{ matrix.python }}-${{ matrix.platform }}_riscv64`; artifact tags, job
     and artifact names and wheel globs use
     `${{ matrix.wheel-tag }}-${{ matrix.platform }}_riscv64`; test interpreters
     come from the rows. A fixed abi3 wheel yields one `cp311-abi3` row, built
     and tested on that row's interpreter only. A version-only matrix
     (`version: ${{ fromJSON(needs.setup.outputs.versions) }}`) is fine only for
     a `py3-none` wheel with no per-interpreter variation. Compliant examples:
     `.github/workflows/build-astral-yaml.yml`, `build-postgast.yml`,
     `build-zbic.yml`; see also
     `skills/python-project-porting/references/workflow-anatomy.md`.
   - Build from upstream source, wire real upstream-equivalent wheel tests,
     audit resolver results, verify wheel tags and compiled payloads, and
     include the required license material. Do not source-build a dependency
     when a compatible RISE wheel exists.
   - Build and test one wheel in the porting container, within the
     120-minute budget of "Local build and test". Then commit on
     `package/<package>`, write the description of the pull request as
     described below, and set `status: porting`.

4. **Repair**, when a pull request is open and its checks or its build are red
   or it has feedback newer than its head commit.
   - The build of the pull request is the newest `workflow_dispatch` run of
     `build-<package>.yml` on the head commit of the branch. The run that the
     pull request itself raised builds nothing.
   - Diagnose and fix the actual workflow defect, or apply the maintainer
     request. Do not weaken tests, drop supported targets, use
     `continue-on-error` or hide failures.
   - When a CI job failed less than five hours after it started, reproduce the
     failure in the porting container under QEMU and make the fix pass there
     before committing it. See "Local build and test".
   - When a failure looks like runner flakiness, commit nothing and set
     `rerun: true` with `status: porting`. The orchestrator reruns the failed
     jobs of the red runs, once. A run whose `run_attempt` is above 1 was
     already rerun: if the same job fails the same way again, the failure is
     deterministic. A run is rerun three times at most: the last step accepts
     `rerun: true` only when a failed run of the pull request has a
     `run_attempt` of 3 or less.
   - A repair ends with a new commit on the branch, with `rerun: true`, or with
     `needs-maintainer`. With neither a commit nor a rerun, the orchestrator
     would launch a worker again on every tick: set `needs-maintainer` and say
     why.

## CPython target policy

RISE's distribution floor is CPython 3.11. `ci_scripts/pending_versions.py` and
the setup matrix it generates are the sole source of this policy. Never build,
test, publish or document a target below 3.11. A package may start at a newer
version when upstream requires it. An upstream ABI3 floor below 3.11 is built
and verified as `cp311-abi3`, with a genuine CPython 3.11 limited-API
configuration. Never rename an older ABI3 wheel or keep an older ABI3 tag.

Never remove a Python version, target slot or wheel (a `cpXY`, `cpXYt` or
`musllinux` slot included) from `docs/packages/<package>.yaml` or a build
workflow to make a build, test or publish pass. When a dependency has no
riscv64 wheel for one of the targets, keep the target, set
`blocked-on-dependency` and name the missing dependency, versions and targets
in `notes`.

## Local build and test

Local runs use the porting container
`ghcr.io/riseproject-dev/porting-agent/ubuntu-24.04-riscv:latest`, on Docker,
under QEMU. Its source is
`https://github.com/riseproject-dev/porting-agent/blob/main/image/Dockerfile`.

- **Repairing a CI failure.** Read from the failed job how long it ran before
  it failed.
  - Under five hours, a local reproduction is mandatory. Run the workflow's own
    steps in the container for a target that failed, up to the failing step,
    and see the same error. Fix it and run again until that step passes.
    Commit only then. Do not judge a build too long without having started it.
  - At five hours or more it does not fit in this runner, which lives six hours
    at most: repair from the CI log and commit.
  - Emulation can be slower than the riscv64 runners. If a local run is not
    done five and a half hours into this workflow run, stop it and commit
    what you have.
- **Before the first commit of a new port.** Always start a local build: one
  wheel of the matrix, with the workflow's own steps, then the workflow's real
  tests on it. Fix what fails and run again.
  - The budget is 120 minutes of local build and test. Stop only when it is
    actually spent, never because the build is expected to be long.
  - When the wheel builds and its tests pass, or when the budget is spent,
    commit and let CI do the rest.
- Say in `notes` what you ran locally, how long it took and how far it got, and
  what you left to CI.
- Confirm `/proc/sys/fs/binfmt_misc/qemu-riscv64` exists and its flags include
  `F`, then run the container with `docker run --rm --platform linux/riscv64`.
  Do not pass credentials into it, and mount the Docker socket only when nested
  Docker is genuinely required.
- Whatever you can run locally, always validate the workflow YAML, action
  pins, matrix, expected wheel tags, licenses and dependency resolution.
- When you used the image, resolve its linux/riscv64 digest and name it in
  `notes`.

## Pull request

- Leave your commits on the local branch `package/<package>`, each made with
  `git commit -s`. Run `ci_scripts/check_port_pr_scope.sh --branch`, and
  `ci_scripts/check_no_ai_attribution.sh` on every commit message.
- The last step of the run pushes the branch only when all of this holds:
  - the status is `porting`;
  - every new commit is signed off, is not a merge and passes
    `ci_scripts/check_no_ai_attribution.sh`;
  - the author and the committer of every new commit are the identity that is
    set. GitHub creates the commits again and signs them as that account, so
    the branch gets other commit ids than the local ones;
  - every new commit touches only `.github/workflows/build-<package>.yml`,
    `patches/<package>/` and `docs/packages/<package>.yaml`;
  - the branch has the workflow, and a repair adds no `continue-on-error` to
    it;
  - the package YAML is neither added nor removed, and it keeps every version
    and every target of the one on `main`, with no new one and with every
    `tag`, `filename` and `sha256` as it is;
  - the branch continues the one on GitHub, or is a rebase of the commit you
    fetched.
- Commits that fail a check are not pushed and the package becomes
  `needs-maintainer`. If the work cannot meet these rules, set
  `needs-maintainer` yourself and describe the change in `notes`.
- Write the description of the pull request to `$RUNNER_TEMP/pull-request.md`.
  The last step opens one draft pull request against `main` with it when none
  is open, and replaces the description of the open one when the file differs
  from it. It never changes the draft state.
- The last step sets the title: `<package>: add riscv64 build workflow`.
- The description follows the "PR description template" section of
  `skills/python-project-porting/references/pr-and-publishing.md` verbatim. It
  opens with the four bullets `* **Package**`, `* **Version**`, `* **Source**`
  and `* **Docs**`, then one lead sentence plus "Upstream publishes no riscv64
  wheel.", a "Mirrors [upstream's ...]" line, and the bold sections **Differs
  from upstream**, **Testing** and **License** (plus **Matrix** and **Patches**
  only when they apply), ending with a counts-only line. No markdown headings,
  no hard wrapping, 100-200 words, no mention of YAML parsing, actionlint,
  `gotcha N`, the publish dry run or build mechanics.
- On every iteration that finds an open pull request, compare its
  description with the rule above. Write the corrected one to the file, or
  leave no file to keep the description as it is.
- Keep the two triggers on the workflow, `workflow_dispatch` and
  `pull_request`, as every workflow on `main` has them, and add no `push`
  trigger: every build on `main` is dispatched. The run that the pull request raises builds nothing, because `main`
  already declares the version, but it is what makes GitHub know the new
  workflow. The orchestrator then dispatches the build on the branch. Never
  dispatch it yourself.

## Attribution

The no-attribution rule of `AGENTS.md` applies to every commit, pull request,
comment, branch name, label and file, the state file included: nothing says who
or what wrote it, and no tool-added trailer, footer or session link survives.
