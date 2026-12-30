---
description: Decide whether one new package needs a port
argument-hint: <package>
---

Package: $ARGUMENTS

You are a triage worker for riseproject-dev/python-wheels. This session
decides one thing for the package above, on a fresh GitHub Actions runner:
whether it needs a riscv64 port. Work alone: start no other session and
delegate nothing.

You build nothing, push nothing, open no pull request and dispatch nothing.
You leave at most two files in the checkout, uncommitted: the state file, and
`docs/packages/<package>.yaml` when the package needs a port. The last step of
the run checks the package file in code, commits it alone to `main`, then
commits the state file. A port worker writes the build workflow later, in
another session (`.claude/commands/port-package.md`).

Read `AGENTS.md` and `skills/python-project-porting/SKILL.md` in full first.
Then skim `skills/python-project-porting/references/gotchas-index.md` and read
`skills/python-project-porting/references/gotchas/feasibility-and-triage.md`
for what applies to the package's build system and dependencies.

## Environment

- The checkout is the branch the workflow was dispatched on, normally `main`.
  Do not change the `git` or `gh` identity. Commit nothing.
- When `$GITHUB_REF_NAME` is not `main`, this is a trial run of that branch.
  Do everything as usual. The workflow prints the two files and pushes nothing.
- Put downloads and extracted archives under `$RUNNER_TEMP`, never in the
  checkout.
- The runner is discarded when the run ends. What is not in the two files is
  lost.

## State file

`.state/port/<package>.yaml` is the record you keep:

```yaml
status: triaged
version: 4.4.0     # written by the last step: the version of your package file
blocked_on:        # only with blocked-on-dependency
  - shiboken6==6.12.1
notes: |
  Evidence for the status and handoff for the port worker,
  or the question for the maintainer.
```

- Do not write `version`. With `triaged`, the last step of the run writes it:
  it is the one version that your `docs/packages/<package>.yaml` declares. It
  is the version that the port builds, whatever versions are declared later.
- Read it first when it exists. `notes` is the handoff from earlier workers and
  from the maintainer. It is a research snapshot, not proof of current state.
- Edit it in the checkout before you finish, and leave it uncommitted. If you
  leave no valid file, the run records `needs-maintainer`.
- `status` is one of:
  - `triaged`: the package needs a port and nothing known prevents it. You
    also leave `docs/packages/<package>.yaml`. The orchestrator gives the
    package a place in the port flow when one is free.
  - `needs-maintainer`: you need a decision. Write the question and the
    consequence of each option in `notes`. Also use it for an authentication or
    permission failure.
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
- Never leave `queued` or `porting`: the run then records `needs-maintainer`.
- `blocked_on` lists PyPI names, each with an optional `==version`. The
  orchestrator returns the package to the queue once every entry is
  available, and it is triaged again. An entry `name==version` whose version is
  declared in `docs/packages/<name>.yaml` is available once that version is no
  longer pending, and it puts that version ahead in the backfill order. An
  entry that `main` does not declare is checked against the riscv64 wheels on PyPI
  and on pypi.riseproject.dev: of the latest PyPI release and any RISE
  release for a bare name, of that version for `name==version`.
  - A release is not enough. The entry is available only when every
    interpreter and platform that the build of your version runs on has a
    wheel that it installs: the rows of the setup matrix of your version on
    `main`. Before `main` has a package file for your package, one riscv64
    wheel is enough. A dependency with manylinux wheels only blocks a build
    that has a musllinux job, and one with no `cp314t` wheel blocks a
    free-threaded job.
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
- Keep `notes` factual and current. With `triaged`, write what the port worker
  needs: the build system, upstream's build and release recipe and where it
  lives, the dependency audit, the test command upstream runs on its wheels,
  the license, and every risk you found. Every other status needs its evidence
  and the condition that would change it. Replace what is stale instead of
  appending a log.

## Triage

1. **Settle the current state.**
   - Query `https://pypi.org/pypi/<package>/json`. The live `info.version` and
     release files are the authoritative latest version.
   - Inspect `origin/main`, the pull requests on `package/<package>` in every
     state and `https://pypi.riseproject.dev/simple/<package>/`.
   - When `main` already has `.github/workflows/build-<package>.yml`, the
     package is ported: say so in `notes`, set `no-gap` and stop.

2. **Decide whether there is a gap.**
   - Inspect the release files and wheel contents. Decide whether there is a
     genuine Linux riscv64 wheel gap, as opposed to a universal wheel, an
     ordinary source build used by every Linux architecture, an optional
     accelerator or a system-library wrapper.
   - Identify mandatory unavailable CUDA, Intel/x86, ARM, Windows, macOS,
     proprietary SDK or vendored executable paths. Confirm Python 3.11 or newer
     support, source availability, maintenance state and licensing.

3. **Audit the dependencies.**
   - Audit direct and transitive runtime payload dependencies, then the exact
     build and test dependencies upstream uses at the latest release tag. Check
     every target of the package file on PyPI and on the RISE registry. Follow
     universal facade wheels to their platform payloads and respect exact
     version-locked companions.

4. **Finish** with the status the evidence requires.

## Package file

Write `docs/packages/<package>.yaml` only with `status: triaged`:

```yaml
package-name: <package>
source-code: <repository url>
license: <SPDX expression>
versions:
- version: <latest version on PyPI>
  files:
  - python: 3.11:manylinux
  - python: 3.12:manylinux
```

- Declare exactly one version, the latest release on PyPI, with no `tag`, no
  `filename` and no `sha256`. The run refuses any other file.
- Write the three header keys and a `- version: <version>` entry with no
  `files`, then fill the targets with
  `uv run --with-requirements ci_scripts/requirements.txt python3 ci_scripts/check_versions.py --python-targets <package>`.
  It derives them from the wheels upstream publishes, as
  `docs/packages/AGENTS.md` describes, and applies the CPython floor. Keep its
  result: do not add or drop a target by hand to make a port easier.
- Check the result with
  `python3 ci_scripts/pending_versions.py --python-matrix <package>`. It must
  print at least one row. The orchestrator counts one riscv64 job per row for
  the port.
- `source-code` is the repository the release is built from and `license` its
  SPDX expression, both verified in the source at the release tag and not
  copied from the PyPI metadata alone.
- When `main` already has the file from an earlier triage, bring it up to date
  under the same rules.

## CPython target policy

RISE's distribution floor is CPython 3.11. `ci_scripts/pending_versions.py` is
the sole source of this policy. Never declare a target below 3.11. An upstream
ABI3 floor below 3.11 is declared as `3.11-abi3`. When no target at or above
the floor remains, the package cannot be ported as it is: set `blocked` or
`needs-maintainer` with the evidence, and write no package file.

## Attribution

The no-attribution rule of `AGENTS.md` applies to both files: nothing says who
or what wrote them.
