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

New packages are ported, the versions that upstream releases are declared,
the pending versions of the packages on `main` are built, and what PyPI yanked
or upstream now ships is recorded, by an orchestrator workflow and three worker workflows, not by a long-lived session.

- `.github/workflows/orchestrator.yml` runs `python -m pipeline tick --push` on
  a schedule and on every push to `main`. The tick is plain code
  (`pipeline/orchestrator.py`). Without `--push` it only prints its report.
- One tick runs at a time and is never cancelled mid-run. A tick that has to
  wait takes the place of an older one that is still waiting.
- A tick with `--push` leaves its report in `.state/summary.md` and pushes it
  to `main` with the state files it changed. The file has what the
  orchestrator workflow shows as the summary of its run. A tick that fails
  leaves the report of the tick before.
- A tick that changes no state file pushes only that report, and a push that
  changes nothing but the report raises no tick
  (`paths-ignore` in `orchestrator.yml`). A tick raises another one only with
  the push of a state file, so a chain of ticks ends with the first one that
  has no state to record.
- A worker workflow runs one session for one iteration.
  `.github/workflows/triage-worker.yml` decides whether the package of its
  `package` input needs a port: the `/triage-package <pkg>` command
  (`.claude/commands/triage-package.md`).
  `.github/workflows/port-worker.yml` ports the package of its `package` input:
  the `/port-package <pkg>` command (`.claude/commands/port-package.md`).
  `.github/workflows/backfill-worker.yml` repairs the failed build of the
  version of its `package` and `version` inputs: `/backfill-version <pkg>
  <version>` (`.claude/commands/backfill-version.md`). Dispatch one by hand to
  launch a package or a version yourself. Dispatched on another branch than
  `main`, it is a trial run: it uses that branch's command and pipeline code,
  and pushes nothing.
- No session pushes. A session leaves its work in the checkout, and the final
  step of the worker run (`python -m pipeline record`) checks it in code and
  pushes it, with a token of the App that is created once the session is
  over. A token of the App lives one hour, which a session can outlast.
- Every commit of the automation is signed by GitHub. Nothing is pushed with
  `git push`: a tick, the final step of a worker run and the publish job of
  a build (`python -m pipeline publish`) make their commits locally, and
  `pipeline/signed_push.py` creates each of them again through the Git Data
  API, with the same message and the same content, then moves the branch.
  GitHub signs a commit that its API creates for the App, or for GitHub
  Actions, when the request names no author and no committer.
  - The branch gets other commits than the local ones: the author and the
    committer are the account of the token, the dates are the time of the
    push, and so the ids differ. The local commit is never on GitHub.
  - A commit is created again only when its author and its committer are the
    identity that `ci_scripts/git-identity.sh` set, which is the account of
    the token. It has one parent. GitHub has to answer with the id of the
    local tree, and with a signed commit, or the branch is not moved.
  - The branch moves only when it is still where the push found it. A push to
    `main` that lost a race is rebased and made again.
  - The website job is the exception: it pushes the built site to `gh-pages`
    with git, and that commit is not signed.
- `.state/` is the only stored state. A package is named by its normalized PyPI
  name, and a version exactly as `docs/packages/<pkg>.yaml` writes it. Pull
  requests, checks, build runs, pending versions and the
  backlog are read live. `.state/summary.md` is no state: nothing reads it
  back, and only a tick writes it.
- A tick and the final step of a worker run call the GitHub API from Python
  (`pipeline/github.py`), with the token of `GH_TOKEN`, and never through `gh`.
  Every GET goes through an HTTP cache and is revalidated: it carries the ETag
  of the answer that is kept, and its `Last-Modified` date when it has one, and
  GitHub replies `304 Not Modified` when nothing changed, which does not count
  against the rate limit. The orchestrator workflow keeps that cache,
  `http-cache.sqlite`, from one tick to the next. A request that changes
  something waits one second after the one before, and after a rate limit
  error nothing is sent before the time GitHub gives. With `--log-level debug`
  before the command, which the orchestrator workflow passes, every HTTP
  request is logged with its answer.
- A state commit contains only `.state/` files and goes straight to `main`
  (`state.push()` in `pipeline/state.py`). It never shares a commit with port
  files or with a build fix. `ci_scripts/safe_push_main.sh` is for a commit
  that is pushed by hand.
- A worker writes only the state file of its own package or of its own version.
  The orchestrator writes a file only when no worker runs for that package.
  It still creates the file of a version that has none, which no worker
  writes.
- Both queues start what a `blocked_on` list names first, then follow
  `dashboard/results.json`, from the most to the least downloaded package.
- Upgrades are automatic: a tick declares in `docs/packages/` the versions
  that upstream released since 2026-09-15, in a commit to `main`: see "New
  versions, yanked versions and deprecations". A version that is pending on
  `main` is backfill work. An older version is declared by a maintainer, or
  because a blocked package waits for it: see "Versions to declare".

### Worker runs

A tick must know which packages have a worker, so that it launches no second
one. It knows it from the state files alone: it never lists the worker runs
on GitHub, and never tells the package of a run from its name.

- A tick that launches a worker writes the id of its run, which GitHub
  returns for the dispatch, as `worker` in the state file of the package, or
  of the version for a backfill worker. A package with no state file gets
  one for its triage worker, with the status `queued`. The tick pushes these
  files right after the launches.
- When GitHub returns no run id for a launch, the package, or the version,
  becomes `needs-maintainer`: nothing names its worker.
- The package has that worker for as long as the run has not completed. A
  tick asks GitHub for each of these runs by its id. The tick that finds the
  run completed, or no longer on GitHub, removes `worker` from the file.
- A run that has not started 5 minutes after its launch was not started by
  GitHub. The package, or the version, loses `worker` and keeps its status:
  the tick launches another worker for it, as for any package that has none.
  The tick asks GitHub to cancel the run and goes on whatever the answer. A
  run that waits for its turn in its concurrency group, which GitHub lists as
  `pending`, is not given up.
- The final step of a worker run never writes `worker`.
- The final step of a worker run records nothing, and pushes nothing of its
  session, when another worker has the package: when the state file of
  `main` names another run as `worker`, or names none and is no longer the
  file of the commit the run was dispatched on. A run that was given up and
  starts later all the same therefore changes nothing.
- A worker that no state file names, such as one dispatched by hand, is not
  seen: a tick can launch a worker for its package, or write the state file
  that the worker is about to write. To have it seen, write its run id as
  `worker` in the state file.

### Limits

New work is limited by the riscv64 jobs of this repository that are queued or
in progress. The aim is to keep 55 of them on the runners.

- A tick reads them from GitHub: the jobs on a riscv64 runner that have not
  completed, in every run of the repository that has not completed. A build
  dispatched by hand counts too.
- A build that ended counts nothing, whatever its result. Neither does a port
  or a version that waits for a worker, for a maintainer or for a merge.
- A build that the pipeline dispatched has no riscv64 job until its `setup`
  job ends. Until then it counts as the setup matrix of its version: one job
  per row, as `pending_versions.python_matrix()` gives it from
  `docs/packages/<pkg>.yaml` on `main`, with no interpreter excluded.
- Only a tick dispatches a build or reruns failed jobs, and only while the
  total is below 55. The last build it dispatches can take the total over 55.
  Nothing that runs is ever stopped for the limit.
- A push to `main` raises no build: no `build-<pkg>.yml` has a `push` trigger.
  A version that reaches `main` is pending until a tick dispatches its build,
  or until someone dispatches it by hand.
- Whatever the automation puts on `main` that wants a build leaves a state
  file with `run: null`: the merge of a pull request, a build repair and a
  declared version. A version that a maintainer pushes or merges has no state
  file. It has its turn among the new pending versions, unless its file is
  created by hand: see "Backfill flow".
- A build that is wanted and not dispatched yet has `run: null` in its state
  file, and a file with no `run` says the same. The fixes can be on the
  branch, or on `main`, with no build running: a later tick dispatches the
  build once there is room, and writes the id of the run.
- A tick dispatches in this order: the builds of the pull requests of the
  port flow, the versions of the backfill flow that have a state file, with
  the version of a port it just merged first, then new pending versions.
- A place in the port flow does not depend on the total: a port worker
  queues no riscv64 job, and the build of its pull request waits for room
  like any other build.
- At most 8 packages are in flight in the port flow. The backfill flow has
  no limit of its own: a tick starts versions until 55 riscv64 jobs are queued
  or in progress.
- Ports come before backfills. A tick gives places to packages before it
  queues backfill builds.
- A repair worker is never held back: it queues no riscv64 job.
- At most 50 triage workers are queued or running at a time: a tick launches
  only as many as the ones that have not completed leave room for. One of
  them runs at a time, and the others wait for their turn. Triage is outside
  the other limits.

### Port flow

A port adds a package that `main` does not build. It has three stages.

1. **Triage.** A triage worker decides whether the package needs a port. When
   it does, the session leaves `docs/packages/<pkg>.yaml` with the latest
   version on PyPI, and the status `triaged`. The final step of the worker run
   (`python -m pipeline record --triage`) pushes that file alone to `main`,
   before the state file, only when it declares exactly one version, publishes
   nothing, has `package-name`, `source-code` and `license`, has at least one
   target that can be built, and `main` has no workflow for the package. A
   file that fails a check is not pushed and the package becomes
   `needs-maintainer`. The step writes the version that the file declares as
   `version` in the state file: it is the version that the port builds.
2. **Port.** When the package gets a place, the orchestrator sets `porting` and
   launches a port worker. The session adds
   `.github/workflows/build-<pkg>.yml` and its patches in commits on a local
   `package/<pkg>`, and leaves the description of the pull request in a file.
   It adds no version and no target to the package file. The final step of
   the worker run (`python -m pipeline record`) pushes the branch and opens the
   draft pull request: see "What the final step pushes" below.
3. **Build and merge.** The run that the pull request raises builds nothing:
   `main` already declares the version. Once the checks are green, a tick
   dispatches `build-<pkg>.yml` on the branch of the pull request, with the
   `version` of the state file and no other, when the
   riscv64 jobs leave room for it: see "Limits". It marks ready and
   squash-merges the pull request only when the checks are green and a
   dispatched build succeeded on its head commit. A new head commit gets a
   new build. A merge builds nothing either, so the tick that merges writes
   `.state/backfill/<pkg>/<version>.yaml` with `run: null`, and that version
   is the first one a tick dispatches on `main`: see "Backfill flow". It is
   the `version` of the port and never another one: the version that the
   port was made on. Nothing is written when `main`, as the merge left it,
   does not have that version pending.

- The tick launches a port worker for every pull request with red checks, a
  red build or new feedback. The session of a repair works like the first
  one: it leaves commits on the local `package/<pkg>`, which the final step
  pushes. When it judges the red runs a runner flake, it leaves `rerun: true`
  instead, and the next tick reruns the failed jobs of the red runs, once. A
  run is rerun three times at most. Every tick clears a `blocked-on-dependency`
  package when every `blocked_on` entry is available: it becomes `porting`
  with an open pull request, `triaged` with its package file on `main`, and
  `queued` otherwise.
- `.state/port/<pkg>.yaml` holds `status`, `version` (the one version that
  the port builds), `run` (the build dispatched on the
  head commit of the pull request, `null` until a tick dispatches it; the
  final step of a worker run writes `null` when it pushed commits), `worker`
  (the run of the worker that was launched: see "Worker runs"), `rerun`
  (`true` when the worker
  judged the red runs of the pull request a runner flake), `blocked_on` (only
  with `blocked-on-dependency`) and `notes`.
- `version` settles what the pull request builds, whatever versions `main`
  declares for the package afterwards. The final step of the triage writes
  it, and a port session never changes it: the final step of its run keeps
  the one of `main`. A package that was never triaged has none.
  - To port another version, edit `version` by hand. `main` has to declare it
    in `docs/packages/<pkg>.yaml`, and so has the branch of the pull request,
    which builds from its own copy of that file. Quote a version that YAML
    would read as a number: `version: '1.17'`.
  - A port must have a `version`, and nothing stands in for one that is
    missing. A port becomes `needs-maintainer`, with the reason in `notes`,
    when its state file has no `version`, when `main` does not have its
    package file, or when that file does not declare its `version`.
  - A tick checks it before it launches a worker, dispatches a build or
    merges, for every port that is `triaged` or `porting`, and for one that
    is `queued` with a pull request open. An open pull request with no state
    file gets one, with `needs-maintainer`. A port is left alone while a
    worker runs for it: the orchestrator writes no file then.
  - The merge needs a green build that was dispatched on the head commit. It
    does not check which version that build was dispatched with: after a
    change of `version`, a build that was green before still counts.
- `status` is `queued`, `triaged`, `porting`, `needs-maintainer`,
  `blocked-on-dependency`, `blocked`, `no-gap`, `parked` or `not-applicable`.
  The orchestrator acts on `queued`, `triaged` and `porting` and skips every
  other status.
- A port that is `blocked`, `blocked-on-dependency` or `needs-maintainer`
  while its pull request is open has the label of that name on the pull request. Every tick gives
  the label to the pull requests that lack it, and removes it once the port
  has another status. Only a port is labelled: a triage has no pull request
  yet, and a backfill has none.
- `queued` means that no triage worker has handled the package yet. A package
  with no file was never touched: it is queued too, in the order of the
  dashboard. A package that a `blocked_on` entry names, that `main` does not
  build, that has no state file and that is not available to what waits for
  it, gets a state file with `queued`, even when the dashboard does not list
  it: its `notes` name what waits for it, and it is triaged ahead of the
  order of the dashboard. A package that has a state file is left alone,
  whatever its status: `parked`, `blocked` and `no-gap` stay as they are.
  `triaged` means that its package file is on `main` and that it
  waits for a place. The orchestrator sets `porting` when it launches the
  first port worker for the package, and commits it before the worker starts.
  A package that is `triaged` or `porting` with no package file on `main`
  becomes `needs-maintainer`, with or without a pull request.
- A port is in flight while it has a running port worker, an open pull request
  of the bot and the status `queued`, `triaged` or `porting`, or the status
  `porting` and its package file on `main`.
- A pull request of the bot that brings its own package file, because `main`
  does not have it, is not built and not merged: its port becomes
  `needs-maintainer`, like any port with no package file on `main`.
- The orchestrator deletes the state file once `build-<pkg>.yml` is on `main`.
- A package file reaches `main` only with the status `triaged`. A triage that
  ends with any other status pushes no package file, even when the session
  left one. The orchestrator never removes a package file: when a port worker
  or the maintainer later gives another status to a package that was
  `triaged`, its file stays on `main` and holds nothing.
- To answer a `needs-maintainer` question, edit `notes` and set `triaged` when
  the package file is on `main`, or `queued` to have the package triaged
  again. Setting `porting` instead skips the limits. Deleting a file re-queues
  the package from scratch; `parked` excludes it. Creating a file with
  `status: queued` and `notes` hands those notes to the triage worker.
- Only the orchestrator tells the package file of a port from the others. No
  script in `ci_scripts/` does.

What the final step pushes for a port:

- It pushes only when the session succeeded and left the status `porting`.
  With any other status, or after a failed session, it commits only the state
  file and the local commits are lost.
- It pushes `package/<pkg>` only when every new commit is signed off, is not a
  merge, passes `ci_scripts/check_no_ai_attribution.sh` and touches only
  `.github/workflows/build-<pkg>.yml`, `patches/<pkg>/` and
  `docs/packages/<pkg>.yaml`. The author and the committer of every new
  commit are the configured identity: GitHub signs the commits as that
  account. A branch that was rebased with the commit of another author on it
  is refused for that reason. The branch must have the workflow, and a repair
  adds no `continue-on-error` to it. The package file is neither added nor
  removed, keeps every version and every target with no new one, and changes
  no `tag`, `filename` or `sha256`.
- It keeps the `version` that the state file has on `main`, whatever the
  session wrote in it.
- The push never drops a commit that the session did not see. A branch that
  no longer continues the one on GitHub, because the session rebased it, is
  pushed only when it was rebased from the commit the session fetched, and
  only while GitHub still has that commit.
- It opens the draft pull request when none is open, with the title
  `<pkg>: add riscv64 build workflow` and the description the session left. On
  an open pull request of the bot it corrects the title, and the description
  when the session left one. It never changes the draft state.
- Commits that fail a check are not pushed and the package becomes
  `needs-maintainer`, with the reason in `notes`. So does a package whose
  push or pull request GitHub refused.
- A session that leaves `porting` with neither a new commit nor `rerun: true`
  makes the package `needs-maintainer`: the tick would launch a worker for it
  again every time. So does `rerun: true` when the pull request has no failed
  run that was rerun less than three times.
- A trial run prints the commits, the description and the state file that a
  run on `main` would have pushed.

### Backfill flow

A backfill builds and publishes one pending version of a package that is on
`main`. It is always one version of one package.

- A tick dispatches `build-<pkg>.yml` on `main` with that exact version, when
  the riscv64 jobs leave room for it, and records the run. A backfill needs no session until its run fails: the worker
  then makes one repair. The three `polars-runtime-*` packages share
  `build-polars-runtime.yml` and count as one package, `polars-runtime`.
- The tick that merges the pull request of a port writes the state file of
  its version, with `run: null`. That version is dispatched before any other
  one, by that tick or by the first one that has room. So does the tick that
  merges a pull request of the bot for a package that `main` already builds,
  for the newest version that the pull request added.
- A package that `main` builds and that has no published version is not
  available yet: no version of its `docs/packages/` file has a `tag`, and
  the dashboard counts it as missing. Every tick writes the state file of its
  newest version that a build can finish, with `run: null`, when the package
  has no backfill state file, no running worker and no open pull request of
  the bot. That version is dispatched with the versions that have a state
  file, before the new pending versions of the packages that are available.
- A pending version that a blocked package waits for gets a state file too,
  with `run: null`: a `blocked_on` entry of a `blocked-on-dependency` file
  names it exactly, and a build can finish it. It is then dispatched with
  the versions that have a state file, ahead of the ones that block nothing,
  and no longer waits behind them as a new pending version. It gets its
  file whatever other version of its package is in flight, and so does every
  version of the package that is waited for: what waits would wait for ever
  behind a version that is itself blocked. The file only says that the
  version is wanted: what runs for the package is checked when its build is
  dispatched.
- The orchestrator queues every backfill build and every rerun. A backfill
  worker queues no riscv64 job: it pushes nothing, reruns nothing and
  dispatches nothing. When it judges the failed run a runner flake, it
  leaves `rerun: true`, and the next tick reruns the failed jobs of that run,
  once. A run is rerun three times at most: `rerun: true` for a run that was
  already rerun three times makes the version `needs-maintainer`.
- `.state/backfill/<pkg>/<version>.yaml` holds `status`, `run` (the last build
  run dispatched for the version, `null` while its build is not dispatched
  yet), `worker` (the run of the worker that was launched: see "Worker
  runs"), `rerun` (`true` when the worker judged that
  run a runner flake), `blocked_on` (only with `blocked-on-dependency`) and
  `notes`.
- `status` is `backfilling`, `needs-maintainer`, `blocked-on-dependency`,
  `blocked` or `parked`. The orchestrator acts on `backfilling` and skips every
  other status. No file means the version is not being backfilled: it is a
  candidate while it is pending on `main`. A version whose only unpublished
  targets are below the CPython floor is not a candidate: no build has a job
  for them. The report lists it.
- One version per package is in flight at a time. A package with a version in
  `needs-maintainer` or `blocked-on-dependency`, a running worker, an open
  pull request of the bot or a build run active on `main` gets no new version
  started. A version that a blocked package waits for is the exception: it
  gets its state file next to the others, whether it is pending or to
  declare, and whatever runs for the package. Its build still waits for the
  end of a build run of the package that is active on `main`.
- A package has one worker at a time. When several of its versions want one,
  the others get theirs on a later tick.
- A build repair is one `<pkg>: fix build` commit that goes straight to `main`,
  with no pull request. The session leaves it as a local commit. The final
  step of the worker run (`python -m pipeline record --version`) pushes it only
  when it is one signed-off commit with that subject, touches only
  `.github/workflows/build-<pkg>.yml`, `patches/<pkg>/` and
  `docs/packages/<pkg>.yaml`, removes no version, target or published file,
  adds no version, changes no `tag`, `filename` or `sha256`, keeps the workflow
  and adds no `continue-on-error`. A commit that fails a check
  is not pushed and the version becomes `needs-maintainer`. After a push the
  step writes `run: null`, and a tick dispatches the version again when there
  is room.
- The orchestrator deletes the file once the version is no longer pending on
  `main`. A green run that leaves the version pending makes it
  `needs-maintainer`. The file of a version that `main` does not declare is
  deleted too, unless it is a version to declare or its status is `parked`:
  a tick never declares a version whose file is `parked`.
- To answer a `needs-maintainer` question, edit `notes` and set `backfilling`.
  Keep `run` to send a worker to that run again, or set `run: null` to get a
  new build. Deleting a file re-queues the version from scratch; `parked` excludes
  it. Creating a file with `status: backfilling` starts that version on the
  next tick, ahead of the order.
- A build dispatched by hand skips the limits. The orchestrator sees the
  active run and leaves the package alone until it ends.
  `ci_scripts/queue-pending-versions.py` lists the pending packages; its
  dispatch options bypass the limits of the orchestrator in the same way.

#### Versions to declare

A package can wait for a version that `main` does not declare: its state file
is `blocked-on-dependency`, and a `blocked_on` entry names `<name>==<version>`
of a package that `main` builds. The backfill flow declares that version and
builds it. It is how a version from before 2026-09-15 is declared without a
maintainer: a tick declares the later ones by itself.

- A version is to declare while such an entry names it, no `docs/packages/`
  file of its package declares it, and the entry is not available to the
  package that waits: see "Available dependencies".
- The tick that finds it writes `.state/backfill/<pkg>/<version>.yaml` with
  `backfilling`, with no exception: whatever the riscv64 jobs, and whatever
  runs or is in flight for its package. The file says that the version is
  wanted.
- The worker that declares it is launched whatever the riscv64 jobs: it
  queues none. It waits, with the file in place, while the package has a
  running worker or an open pull request of the bot, and while a build run
  of the package is active on `main`, which publishes into the package file.
- The session adds the version to the package file, with its target slots and
  the patches it needs, and leaves one commit `<pkg>: add version <version>`.
  `ci_scripts/check_versions.py --declare --version <version> <pkg>` writes
  the entry and copies the patches of the version before it.
- The final step pushes that commit under the rules of a build repair, with
  two differences: the subject, and the version of the worker is the one
  version the commit adds, and must add. That version has no `tag`, no
  published file, and at least one target that can be built.
- The push builds nothing. The final step writes `run: null`, and a tick
  dispatches the build of the version when there is room. From there the
  version is followed like any other: a red run gets a repair worker.
- The version has no riscv64 job until a tick dispatches its build.
- While `main` does not declare the version, a tick launches a worker for its
  `backfilling` file whenever none runs. A session that cannot declare it
  leaves another status with the reason, and that file stays as long as the
  version is to declare, so that it is not started again on every tick. A
  `blocked-on-dependency` file returns to `backfilling`, and gets a worker,
  once its own `blocked_on` entries are available.

#### Available dependencies

A `blocked-on-dependency` file is cleared once every `blocked_on` entry is
available. An entry is a PyPI name, with an optional `==version`.

- A version that `main` declares is not available while it is pending.
- Otherwise the entry is checked against the riscv64 wheels of PyPI and of
  the RISE registry: of that version, or, for a name alone, of the latest
  PyPI release and of any RISE release.
- A release is not enough: every interpreter that the build of the waiting
  version runs on must have a wheel that it installs. They are the rows of
  the setup matrix of that version, as `docs/packages/<pkg>.yaml` on `main`
  gives them: the `version` of a port, or the version of a backfill. A
  dependency with manylinux wheels only is not available to a build with a
  musllinux job, and one with no `cp314t` wheel is not available to a
  free-threaded job.
- An ABI3 wheel serves its own CPython release and the later ones, and no
  free-threaded interpreter.
- A `py3-none-any` wheel serves every interpreter and needs no port: an entry
  that has one is available. A `py3-none-manylinux` or `py3-none-musllinux`
  wheel is built for one architecture: the dependency must have a riscv64
  one for each platform of the build.
- A version to declare has the interpreters that its declaration would give
  it: the targets that upstream does not ship for riscv64.
- When `main` has no package file for what waits, as for a package that was
  never triaged, no interpreter is known: one riscv64 or `py3-none-any` wheel
  is enough, and so is a version that `main` declares and that is not pending.
- `blocked-on-dependency` always has a `blocked_on` list. A missing piece that
  is not a PyPI distribution, such as a release binary of another project,
  makes the status `blocked`. The final step of a worker run turns a
  `blocked-on-dependency` file with no entry into `needs-maintainer`.
- A dependency that is published and lacks an interpreter is never added by
  a tick: a maintainer adds the target to its package file. A version that
  `main` does not declare is declared: see "Versions to declare".

### New versions, yanked versions and deprecations

A tick also follows what PyPI changed for every package that has a
`docs/packages/` file, with or without a build workflow
(`pipeline/upstream.py`). No other workflow does: there is no nightly.

- A version that upstream released since 2026-09-15, and that the file does
  not declare, is declared: the tick does what
  `ci_scripts/check_versions.py --declare --since 2026-09-15` does, with the
  same code. The version gets the empty slots of the targets that upstream
  does not ship for riscv64, and a copy of the patches of the version before
  it. A version that upstream ships for every target, or as pure Python, is
  not declared, and neither is one with no target at or above the CPython
  floor. The date is `SINCE` in `pipeline/upstream.py`.
- A declared version is pending on `main`: the backfill flow builds it like
  any other, under its limits. The commit that declares it builds nothing.
- A version is never declared while `.state/backfill/<pkg>/<version>.yaml`
  has the status `parked`. Without that file, a version that is removed from
  a package file is declared again by the next tick.
- A published version that PyPI yanked is marked `yanked: true`. A package
  whose latest release upstream ships for riscv64 for every target, or as pure
  Python, is prefixed with `deprecated:`, once no version before that release
  is left to declare and every declared version is published. A release that
  upstream ships for riscv64 in part, such as manylinux without musllinux, is
  a version to declare for the targets that are left, and deprecates nothing.
- RISE builds only what upstream does not ship. What RISE has not built and
  upstream now ships for riscv64 is dropped from the package file: the empty
  slot of a target, and a version that is left with no file, unless it is the
  only version of the file. A published entry stays. So a version that
  upstream ships for every target is never built here, and holds no
  deprecation back.
- Once upstream ships every target of its latest release, that release is
  not declared. The package is deprecated even when the file declares that
  release, because upstream uploaded its riscv64 wheels after RISE built it.
  The versions before it that the file declares are still built first.
- `deprecated:` stops nothing. A deprecated package is followed like any
  other: a later release that upstream ships for riscv64 in part is declared
  and built, its yanked versions are marked and its shipped targets are
  dropped. `ci_scripts/check_versions.py` covers it too. The field is only
  never written twice.
- Each change is one commit for one package, which goes straight to `main`,
  with no pull request: `<pkg>: declare <versions>`, `<pkg>: mark <versions>
  yanked upstream`, `<pkg>: drop the targets that upstream ships` or
  `<pkg>: deprecate our wheel`. It touches only `docs/packages/<pkg>.yaml`,
  and `patches/<pkg>/<version>/` for a version it declares. It builds
  nothing. A commit declares versions or does the rest, never both: the next
  tick makes the other one. The message of a deprecation names the
  `<pkg> riscv64 support` issue with `Fixes #<issue>`. GitHub links the commit
  to the issue and leaves it open: the App has only read access to issues.
- Like every commit of the automation, these are created through the Git
  Data API and signed by GitHub as the App. A tick makes 10 of them at
  most, in one push, so that the push is short and seldom races with another
  one. Its push raises the next tick, which goes on.
- Commits that cannot be put on `main` are dropped, and the next tick makes
  them again.
- Every tick checks every package. PyPI is asked through the HTTP cache, like
  GitHub: it lets an answer be used for a quarter of an hour, then replies
  `304 Not Modified` to its ETag until the package changes. PyPI answers with
  every file of every release of a package, so the cache keeps only what the
  pipeline reads of an answer (`trim()` in `pipeline/github.py`).
- No package is left out. One waits for the next tick while a commit to its
  file could collide with another one: while it has a running worker, while
  `main` builds it and it has an open pull request of the bot, and while a
  build of the package runs on `main`, which publishes into the slots of the
  file.
- A package that waits for its port gets its new versions too. Its pull
  request does not hold them back: the branch leaves the package file of
  `main` alone.
- A mark, a dropped target or a deprecation that is reverted on `main` is made
  again by the next tick, for as long as PyPI says the same.
- `ci_scripts/check_versions.py --summary` lists the versions upstream that
  no file declares, whatever their date.
- A tick without `--push` reports the commits it would push.

## Package YAML and `check_versions.py`

Before editing `docs/packages/*.yaml` in bulk or running
`ci_scripts/check_versions.py`, read
[`docs/packages/AGENTS.md`](docs/packages/AGENTS.md). It covers the script's
options and the rules for refreshing Python targets without dropping published
wheels.

## Tests

The tests of `ci_scripts/` and `pipeline/` are in `tests/`, at the root of the
repository, one `test_<module>.py` per module. No script has a `--self-test`
option. Run them with `python -m pytest tests` after every change to the code
they cover. `tests/conftest.py` puts the root and `ci_scripts/` on the import
path.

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

The orchestrator is the exception: it does not read `usage.json`. Its only
limits are the packages and the versions in flight, and the riscv64 jobs of
this repository that GitHub lists as queued or in progress.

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
