---
title: Workflows Reference
layout: default
nav_order: 8
---

# Workflows

This page describes the complete lifecycle of a package in `python-wheels`: the
first contribution, automated upgrades, publication, documentation, and eventual
deprecation. For build implementation details, see the [development
guide](development).

## Lifecycle at a glance

A package normally moves through these states:

1. A contributor opens a PR containing `.github/workflows/build-<pkg>.yml` and
   `docs/packages/<pkg>.yaml`. The YAML contains a **pending** version.
2. The PR builds and tests that version. Its `publish` job calls
   `_publish-wheel.yml` in dry-run mode; no release or automated PR is created.
3. Merging the PR builds nothing: the version is then pending on `main`. The
   orchestrator dispatches the package workflow on `main` when the riscv64
   runners have room, or a maintainer dispatches it by hand. The wheels are
   built again and published in a new immutable GitHub Release.
4. The publish job commits the release metadata directly to `main`, making the
   release visible in the generated Simple API and triggering website deployment.
5. Once a day, a tick of the orchestrator compares each tracked package with
   PyPI. It commits a yanked release or a deprecation directly to `main`.
6. Merging an upgrade PR, which a maintainer opens, returns to step 3. A
   deprecation instead retires the package when PyPI provides an upstream
   riscv64 or universal wheel.

Publication and the PyPI checks of a tick both update `main` directly. They
are serialized by the `publish-wheel` concurrency group, which prevents the
two automation sources from overwriting one another.

## 1. Adding a package

### Files in the first PR

A new package contribution contains at least:

- `.github/workflows/build-<pkg>.yml`;
- `docs/packages/<pkg>.yaml`.

It may also contain versioned patches under `patches/<pkg>/<version>/`. A patch
must contain a valid `Upstream-Status:` header. The package YAML itself registers
the package for publication and maintenance.

The package YAML is the source of truth for versions:

```yaml
package-name: <pkg>
source-code: <upstream repository URL>
license: <SPDX identifier>
versions:
- version: <wheel version>
```

The version is the value that will appear in the wheel's `METADATA`, which is
not necessarily identical to the upstream git tag. An entry with neither `tag`
nor `files` is **pending**. A released entry has both keys. A partial entry with
only one of them is invalid.

### Required package-workflow triggers

Every `build-<pkg>.yml` must have both triggers, with both the workflow and
package YAML in the `pull_request` path filter, and no `push` trigger:

```yaml
on:
  workflow_dispatch:
    inputs:
      version:
        description: 'Version glob to (re)build; empty builds every version of docs/packages/<pkg>.yaml not released yet'
        required: false
        default: ''
      cancel-in-progress:
        description: Cancel an in-progress run in the same concurrency group.
        required: false
        type: boolean
        default: true
  pull_request:
    branches: [main]
    paths:
      - '.github/workflows/build-<pkg>.yml'
      - 'docs/packages/<pkg>.yaml'

concurrency:
  group: ${{ github.workflow }}-${{ github.head_ref || github.ref }}
  cancel-in-progress: ${{ case(github.event_name == 'pull_request', true, github.event_name == 'workflow_dispatch', inputs['cancel-in-progress'], false) }}
```

The concurrency key serializes runs of the same workflow and branch. Pull request and
manual runs cancel an existing run by default. Set `cancel-in-progress` to `false` when
queueing a rebuild that must wait for the active run. GitHub retains at most one pending run
in a concurrency group, so another dispatch can replace that pending run even when the
active run is preserved.

They have distinct purposes:

- `pull_request` registers a brand-new workflow with GitHub and validates the
  pending versions before merge;
- `workflow_dispatch` on `main` performs the post-merge build and
  publication. The orchestrator dispatches it for each pending version, within
  its limit on riscv64 jobs (see `AGENTS.md`). A manual dispatch, selected
  with a version glob, is for an intentional build or rebuild.

No build workflow has a `push` trigger: a push to `main` builds nothing, so
that every riscv64 build on `main` is one that was dispatched.

A new workflow cannot be usefully dispatched before GitHub has registered it.
The first PR run provides that registration. Do not remove the PR trigger to
avoid a duplicate build: the PR run validates, while the `main` run publishes.

### Setup and version selection

The first job calls `/.github/workflows/_setup.yml`:

```yaml
setup:
  uses: $/.github/workflows/_setup.yml
  with:
    package: <pkg>
    version: ${{ inputs.version }}
```

`_setup.yml` runs `ci_scripts/pending_versions.py` and returns a JSON version
list:

- without a dispatch glob, every pending version is returned, except that on a
  pull request from a `package/<pkg>` branch only the versions the PR adds to
  `docs/packages/<pkg>.yaml` on top of the base branch are returned, so linking
  a release does not rebuild versions already merged but not yet released;
- with a dispatch glob, every matching declared version is returned, including
  versions already released;
- if nothing is pending, it returns `[]`.

Every matrix job must guard against the empty list with
`if: needs.setup.outputs.versions != '[]'`. Build and test jobs consume the
selected versions as `matrix.version`, create wheel artifacts, and should mirror
upstream's Linux build and tests as closely as possible.

The `matrix` output is the only source of Python target policy for package
workflows. RISE's CPython floor is 3.11: a package may start later when upstream
does, but no workflow may build, test, publish, or document a target below that
floor. In particular, an upstream `cp39-abi3` target is represented and built
as `cp311-abi3`, not merely renamed. Use `needs.setup.outputs.matrix` for
interpreter rows and expected wheel tags, and configure the project to compile
against the selected ABI3 floor. The standard target matrix and implementation
patterns are documented in [Development guidelines](development).

### The publish caller

Every package workflow ends with a matrix job that calls the reusable publish
workflow:

```yaml
publish:
  name: Publish <pkg> ${{ matrix.version }}
  needs: [setup, build_wheels]
  if: needs.setup.outputs.versions != '[]'
  strategy:
    fail-fast: false
    matrix:
      version: ${{ fromJSON(needs.setup.outputs.versions) }}
  permissions:
    contents: write
  uses: $/.github/workflows/_publish-wheel.yml
  with:
    package: <pkg>
    version: ${{ matrix.version }}
  secrets:
    app-private-key: ${{ secrets.RISEPROJECT_APP_PRIVATE_KEY }}
```

`_publish-wheel.yml` downloads the artifacts named
`<package>-<version>-*_riscv64`; they must contain wheels for exactly one
normalized package and one version. If GPL source correspondence is required, the caller also supplies
`gpl-sources-artifact` and `gpl-sources-description`; the source tarball is then
published beside the wheels and recorded in the package YAML.

### What happens on the first PR

The PR's package workflow builds and tests every pending version. The publish
job downloads and inspects the selected wheels, verifies that their normalized
project names and versions agree, computes the prospective release tag, and
prints a dry-run summary. `python -m pipeline publish --dry-run` also prints the
YAML diff it would push to `main`.

Because the ref is not `main`, a PR run does **not** create a GitHub Release or
push package metadata. Reviewers should verify:

- the workflow follows upstream's build and test process;
- all expected Python/platform wheels exist and no unrelated artifact matched;
- wheel metadata contains the declared package name and version;
- tests exercised the installed wheel rather than the source checkout;
- package and third-party licenses are present;
- corresponding GPL sources are configured when required;
- the publish dry run shows the expected release and files;
- `pr-checks.yml` accepts the package YAML, workflow association, commits, and
  any patch headers.

## 2. Publishing after merge

Merging the first contribution or an upgrade PR places a pending version on
`main`. The merge itself builds nothing: the orchestrator dispatches the
package workflow on `main` for that version when the riscv64 runners have
room, or a maintainer dispatches it by hand. That run builds and tests the
version again. This second build is intentional: only reviewed code from
`main` may publish.

For each selected version, `_publish-wheel.yml`:

1. downloads the matching artifacts and rejects an empty or mixed package/version
   set;
2. creates a draft GitHub Release targeting the triggering commit;
3. uses release title `<normalized-package>-v<version>` and tag
   `<normalized-package>-v<version>-<UTC timestamp>`;
4. uploads all wheels and, when configured, `gpl-sources.tar`;
5. publishes the release and verifies that repository immutable releases froze
   it;
6. runs `python -m pipeline publish` to record the publication.

Every successful `main` publication creates a new immutable release. A manual
rebuild therefore creates a new timestamped release rather than editing an old
one. Publication fails if no wheels match, wheels contain mixed names or
versions, the wheel version is undeclared, GPL sources are missing, or the
resulting release is not immutable.

A rebuild leaves the previous release behind: the YAML entry moves to the new
tag, so the old release is linked from nowhere. `gc-releases.yml` (manual
dispatch, dry run by default) runs `ci_scripts/gc-releases.py`, which deletes
every release named `<package>-v<version>-<timestamp>` whose tag is not the
`tag` of a version entry in `docs/packages/*.yaml` on `main`. A tag recorded by the YAML of an open `package/<pkg>` pull request is also kept,
because a declaration and publication may race before publication can
push the metadata to `main`.
The script refuses to run if it finds no tag at all or would delete more than
half of the releases. It shares the `publish-wheel` concurrency group so no
publication is in flight, and the git tag of a deleted release stays, as an
immutable release's tag cannot be removed.

### The publication commit

`python -m pipeline publish` (`pipeline/publish.py`) fetches the latest `main`
and commits the publication metadata locally. The commit is not pushed with
git: GitHub creates it again on `main` through its Git Data API and signs it
(`pipeline/signed_push.py`). If another push wins the race, the local commit is
rebased and the push is made again. The publication commit fills the declared
version entry with:

- the immutable release `tag`;
- every wheel's `filename` and SHA-256 digest;
- `requires-python` when present in wheel metadata;
- GPL source asset metadata when configured;
- `patched: true` when a matching patch directory exists;
- a per-version license only when wheel metadata identifies a meaningful change
  from the package's top-level license.

On a package's first publication, the package YAML makes it eligible for the
PyPI checks of the tick without a separate package list.

### Serialization

The `publish` job in `_publish-wheel.yml` and the `tick` job in
`orchestrator.yml` use the same repository-wide concurrency group:

```yaml
concurrency:
  group: publish-wheel
  cancel-in-progress: false
  queue: max
```

Only one of these jobs mutates package metadata at a time. `queue: max` retains
waiting jobs instead of replacing an older pending job, and
`cancel-in-progress: false` lets the active publication or tick finish.
This is deliberately job-level concurrency: package builds may proceed in
parallel, but package metadata mutation is serialized.

## 3. Completing publication

The publication workflow validates the complete wheel set before committing
metadata. It verifies:

1. top-level `license` is a short valid identifier (preferably SPDX), not a file
   path or full license text;
2. every expected wheel is listed exactly once with the correct filename,
   SHA-256 digest, and `requires-python` value;
3. the tag names the expected immutable GitHub Release and its assets match the
   YAML;
4. `gpl-sources` is present when the wheel requires corresponding GPL sources;
5. `patched: true` and any `comment:` or `warning:` accurately describe carried
   changes;
6. no unrelated package files were changed.

Pushing the publication commit places `tag` and `files` on `main`, so the
version is no longer pending. That push raises no package build, because the
build workflows have no `push` trigger. It has one effect:

- `website.yml` regenerates package pages and the static PEP 503/691 Simple API,
  builds the Jekyll site, and deploys it to `pypi.riseproject.dev`. Its
  `sync-project-status` job then runs `ci_scripts/sync_project_status.py`, which
  sets the Python Wheels project Status of each open `<pkg> riscv64 support` issue:
  *Available Upstream* when the latest version on pypi.org has a riscv64 wheel,
  else *Available in RISE PyPI* when `docs/packages/<pkg>.yaml` exists, else
  *Todo*. The issue stays open; only a deprecation closes it.

The GitHub Release exists before this push, but pip cannot discover it through
the RISE index until the website deployment completes. Publication is therefore
not complete until the publication commit reaches `main` and the site deploy
succeeds.

## 4. Yanked versions, deprecations and upgrades

No nightly workflow compares the packages with PyPI: the tick of the
orchestrator does (`pipeline/upstream.py`). See "Yanked versions and
deprecations" in `AGENTS.md`.

Every tick checks every package that has a `docs/packages/` file. PyPI is
asked through the HTTP cache of the pipeline: it lets an answer be used for a
quarter of an hour, then replies `304 Not Modified` until the package changes.
For each package the tick can detect:

- versions that upstream released and the package YAML does not declare;
- released versions that PyPI has yanked;
- a point where upstream starts shipping a riscv64 wheel;
- a point where upstream switches to a universal pure-Python wheel, making a
  separate RISE binary build unnecessary.

### Deprecation and yanks

When upstream supplies riscv64 wheels for every target of its latest release
(a compatible `abi3` wheel counts for the interpreters it serves) or only
universal pure-Python wheels, the tick deprecates the package: the package YAML
is marked with `deprecated:`. A release with riscv64 wheels for some targets
only, such as manylinux without musllinux, deprecates nothing: RISE still
builds the targets that are left.

RISE builds only what upstream does not ship. The tick drops from the package
YAML the empty slots of the targets that upstream now ships for riscv64, and
a version that is left with no file. A published entry stays. Once upstream
ships every target of its latest release, the package gets no new version,
whether or not the YAML declares that release.

Deprecation waits until all already-declared versions have been published, so
a pending build is not silently abandoned. A package with a new version to
declare is not deprecated either, even when upstream now ships a later release
for riscv64: the versions before that release are still to build.

Versions yanked on PyPI are marked `yanked: true` in the package YAML. The
Simple API renders this using the corresponding package-index yank metadata.

Each change is one commit that changes only `docs/packages/<pkg>.yaml`, and
`patches/<pkg>/<version>/` for a version that it declares. The
tick puts it straight on `main` through the GitHub API, which signs it. There
is no branch and no pull request, and the commit builds nothing. The message of
a deprecation explains it and names the `<pkg> riscv64 support` issue with
`Fixes #<issue>`. GitHub links the commit to the issue and leaves it open: the
App has only read access to issues, so a maintainer closes it.

### Upgrades

A tick declares the stable releases that upstream made since 2026-09-15 and
that the package YAML does not declare, in a `<pkg>: declare <versions>`
commit: it does what `check_versions.py --declare --since 2026-09-15` does.
Each version gets the empty slots of the targets that upstream does not ship
for riscv64, and a copy of the patches of the version before it. The backfill
flow then builds it like any pending version. A tick makes 200 commits at
most, and the next one goes on.

To keep a version out, create `.state/backfill/<pkg>/<version>.yaml` with
`status: parked`: without it, a version that is removed from the YAML is
declared again by the next tick.

An older release is declared by hand. To see the stable PyPI releases that
the package YAML does not declare, whatever their date, run:

```sh
uv run --with-requirements ci_scripts/requirements.txt python3 ci_scripts/check_versions.py --summary
```

To declare them, run the script with `--declare` and the package names, and
open a pull request with the result. A release already supplied upstream as
riscv64 or pure Python is not added as a new RISE build.

When `--declare` adds a version of a package, it copies the patch directory of
the version declared immediately before it to `patches/<pkg>/<new-version>/`
(keeping a local suffix such as `+cpu`); several new versions chain in order.
If that preceding version has no patches, none are copied, since they may have
been upstreamed. The build shows whether the copied patches still apply.

## 5. Manual rebuilds and failure recovery

Use `workflow_dispatch` only when intentionally rebuilding a declared version:

```sh
gh workflow run build-<pkg>.yml --ref main -f version='<glob>'
```

To preserve an active run and wait behind it, disable cancellation:

```sh
gh workflow run build-<pkg>.yml --ref main -f version='<glob>' -f cancel-in-progress=false
```

Pending versions are normally built by the orchestrator (`pipeline/orchestrator.py`), which
dispatches one exact version of a package at a time, and no
new version once 70 riscv64 jobs of the repository are queued or in progress, and
launches a repair worker when a build fails. A build dispatched by hand skips those limits;
the orchestrator leaves the package alone until that run ends.

To list or dispatch pending versions across multiple packages by hand, the queue helper
disables cancellation by default and limits the number of dispatches made by one invocation:

```sh
uv run ci_scripts/queue-pending-versions.py --batch 10
```

Repeat `--package` to focus on specific packages. Naming packages also enables dispatch,
even without `--batch`; each selected workflow receives an empty version input and therefore
builds every pending version. A package with nothing pending is a no-op.

```sh
uv run ci_scripts/queue-pending-versions.py --package numpy --package scipy
```

The caller is responsible for checking shared riscv64 scheduler capacity before invoking
the helper. The helper reports each selected package's estimated riscv64 matrix size but
does not enforce organization-wide limits itself. Because one package workflow can expand
into more jobs than the available budget, long backfills may need to dispatch exact
versions one at a time.

A glob can select released versions as well as pending ones. On `main`, each
match creates a new immutable release and updates its YAML entry to the newest
release. On a non-`main` ref, publication remains a dry run.

Important failure boundaries:

- If build or tests fail, no release is created.
- If release creation/upload succeeds but documentation update fails, the
  immutable release may already exist; rerunning creates another release.
- If another push reaches `main` first, the documentation updater rebases and
  retries. A real conflict fails publication and requires inspection.
- Do not dispatch a rebuild merely because the normal post-merge run is not
  dispatched yet, or is still queued or running.

## 6. Automation credentials

GitHub restricts recursive workflow triggering from the repository's default
`GITHUB_TOKEN`; depending on the event, runs are suppressed or require manual
approval. `orchestrator.yml` and `_publish-wheel.yml` therefore use an
installation token for the `riseproject-dev` GitHub App so the pushes and
the merges of the tick and publication metadata pushes trigger follow-up
workflows normally. `_publish-wheel.yml` falls back to `GITHUB_TOKEN` when App
credentials are unavailable, including untrusted pull-request contexts.

Required repository configuration:

- variable `RISEPROJECT_APP_CLIENT_ID`;
- secret `RISEPROJECT_APP_PRIVATE_KEY`;
- App installation access to the repository, with write access to contents and
  pull requests and read access to issues.

Because `_publish-wheel.yml` is reusable, each package workflow must explicitly
pass the private key as `app-private-key`. Token permissions can only be
maintained or reduced across a reusable-workflow call, so the caller's publish
job must grant `contents: write`. Existing callers also grant
`pull-requests: write`, which publication does not need.

## 7. Related workflows

- `_setup.yml` selects pending or explicitly requested package versions.
- `_publish-wheel.yml` inspects artifacts, creates immutable releases, and
  pushes publication metadata to `main`.
- `orchestrator.yml` runs the tick, which also records yanks and
  deprecations.
- `pr-checks.yml` checks commit/PR policy, validates package YAML/workflow
  pairing, and validates patch `Upstream-Status` headers.
- `website.yml` turns `docs/packages/*.yaml` into package documentation and the
  Simple API, deploys GitHub Pages, then marks newly published packages'
  issues *Available in RISE PyPI* in the Python Wheels project.

## The RISC-V Wheels Dashboard

RISE maintains the [RISC-V Wheels]({{ '/dashboard/' | relative_url }}) dashboard,
which tracks riscv64 compatibility across the most-downloaded binary Python
wheels, including wheels available in the RISE index but not upstream. Consult
it before deciding whether a package still needs a `python-wheels` build.

The dashboard is regenerated during website deployment. Its generator is
vendored in `ci_scripts/dashboard/` from
[riseproject-dev/python-wheels-dashboard](https://github.com/riseproject-dev/python-wheels-dashboard),
which remains its upstream source of truth.
