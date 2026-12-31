Give me the pipeline progress report for these windows: 8 hours, 24 hours, 7 days.

Read-only: change no file in the repository, push nothing, dispatch nothing.

Data
- Fetch origin/main and origin/gh-pages. The clone is shallow, so deepen both
  with --shallow-since to two days more than the longest window.
- "Now" is the last commit of origin/main that touches .state/summary.md.
  The baseline of a window is the last such commit before (now - window).
- Take these figures from the head of .state/summary.md at each commit:
  packages ported, versions published, versions declared, pending versions,
  riscv64 jobs the backlog would queue.
- Take the state file counts from the `status:` lines under .state/ at each
  commit.
- Count between baseline and now on main: build-*.yml files added under
  .github/workflows (ports merged), commits whose subject ends in
  ": fix build", and the build-*.yml total at each commit.
- When a baseline is older than .state/summary.md (the pipeline started on
  2026-12-27), recompute it: check out that commit in a temporary worktree
  under the scratchpad, run tracked_versions() of today's
  pipeline/orchestrator.py there with pending_versions.DOCS_DIR set to the
  docs/packages of the worktree, and count packages ported from
  dashboard/results.json of gh-pages at the last commit before that time,
  with the rule of report() in pipeline/orchestrator.py. Run the same code
  on today's tree and check that it gives the figures of today's
  summary.md; say so if it does not. Leave the state file column out for
  that window.

Output, in this order, and nothing else
1. One sentence: the time of the "now" tick in UTC.
2. Table "Figures": rows = packages ported (count, total, %), build
   workflows on main, versions published, versions declared, published
   share, pending versions, riscv64 jobs the backlog would queue;
   columns = Now, then one per window.
3. Table "Change": rows = packages ported, ports merged, versions
   published, versions declared, pending versions, fix build commits;
   columns = one per window.
4. Table "State files": one row per status (needs-maintainer, backfilling,
   porting, triaged, queued, blocked, blocked-on-dependency, parked, no-gap,
   not-applicable); columns = Now, then one per window that has state files.
5. Up to six bullets: versions published per hour in each window, whether
   the backlog grew or shrank and why, the state of the port queue against
   its limit of 8, any figure that moved the wrong way with its cause if
   you checked it, and the needs-maintainer items by name with how long
   they have been waiting.
6. One closing paragraph naming every figure you recomputed instead of
   reading, the exact baseline commits and their times, and anything you
   could not verify.
