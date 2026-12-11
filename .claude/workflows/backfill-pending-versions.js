export const meta = {
  name: 'backfill-pending-versions',
  description: 'Run fresh native package agents that backfill pending riscv64 versions and prepare repair PRs',
  whenToUse: 'Invoked by the project backfill-pending-versions command with args {root, runId, packages}. Processes a bounded batch and returns packages that need another workflow invocation.',
  phases: [
    { title: 'Backfill', detail: 'dispatch and observe package workflows under the shared riscv64 runner budget' },
    { title: 'Repair', detail: 'reproduce failures locally under QEMU, repair package workflows, and validate PRs' },
    { title: 'Cleanup', detail: 'remove every completed iteration worktree, scratch tree, and owned Docker resource' },
  ],
}

const ARGS = typeof args === 'string' ? (() => { try { return JSON.parse(args) } catch { return args } })() : args
if (!ARGS || typeof ARGS !== 'object' || !Array.isArray(ARGS.packages) || typeof ARGS.root !== 'string' || typeof ARGS.runId !== 'string') {
  throw new Error('requires args {root: "/absolute/repo", runId: "safe-id", packages: ["slug", ...]}')
}
if (!ARGS.root.startsWith('/') || !/^[A-Za-z0-9._-]+$/.test(ARGS.runId)) throw new Error('unsafe root or runId')
const allPackages = [...new Set(ARGS.packages)]
for (const pkg of allPackages) {
  if (typeof pkg !== 'string' || !/^[a-z0-9][a-z0-9._-]*$/.test(pkg) || pkg.includes('..')) {
    throw new Error(`unsafe package slug ${JSON.stringify(pkg)}`)
  }
}

const MAX_PACKAGES = 8
const MAX_AGENTS_AT_ONCE = 4
// A package that returns retry while one of its runs is still active waits
// for that run here, under a cheap watcher, instead of starting a new
// iteration agent that would only find the same run still active.
const WAIT_POLL_MINUTES = 5
const WAIT_MAX_HOURS = 24
// Package agents diagnose failures and develop patches, so they run on sonnet.
// The runner-load gate must keep to its rules and wait for capacity inside one
// turn; on haiku it sometimes ended its turn without a result or returned
// while the limits were reached, so it runs on sonnet. The run watchers only
// poll run status, so they run on haiku.
const PACKAGE_MODEL = 'sonnet'
const GATE_MODEL = 'sonnet'
const WAIT_MODEL = 'haiku'
const selected = allPackages.slice(0, MAX_PACKAGES)
const notStarted = allPackages.slice(MAX_PACKAGES)
const terminal = []
let active = selected
let calls = 0

const loadSchema = {
  type: 'object',
  required: ['running', 'pending', 'reserved', 'effectiveActive', 'concurrency'],
  properties: {
    running: { type: 'number' },
    pending: { type: 'number' },
    reserved: { type: 'number' },
    effectiveActive: { type: 'number' },
    concurrency: { type: 'number', minimum: 1, maximum: MAX_AGENTS_AT_ONCE },
  },
}

function loadPrompt() {
  return `Act only as the riscv64 load gate for backfill ${ARGS.runId}. Do not modify source code and do not spawn subagents.

Poll https://riseriscvrunnerappqdvknz9s-scheduler.functions.fnc.fr-par.scw.cloud/usage.json and count running and pending jobs whose entity_name is exactly riseproject-dev. Under ${ARGS.root}/.git/pw-locks/backfill-${ARGS.runId}/dispatch.lock, read reservations.json if present. Remove reservations whose GitHub run completed or whose run ID is now present in a usage.json job html_url, because visible jobs are already counted by the scheduler. Sum only dispatched jobs not yet visible as reserved.

Compute effectiveActive = running + pending + reserved. Never return while running >= 40 or effectiveActive >= 50. If either limit is reached, or the endpoint is unavailable or malformed, wait 60 seconds and retry. Once capacity exists, choose native package-agent concurrency conservatively:
- 4 when 30 or more active-job slots remain;
- 3 when 20-29 remain;
- 2 when 10-19 remain;
- 1 when 1-9 remain.
Cap it at ${MAX_AGENTS_AT_ONCE}. Persist the pruned reservations atomically while holding the lock, then return the counts. Return no prose.`
}

const schema = {
  type: 'object',
  required: ['package', 'status', 'summary', 'workflowRuns', 'pullRequest', 'peakBytes', 'cleanupComplete'],
  properties: {
    package: { type: 'string' },
    status: { type: 'string', enum: ['complete', 'retry', 'pr-ready', 'blocked', 'failed'] },
    summary: { type: 'string' },
    workflowRuns: { type: 'array', items: { type: 'string' } },
    pullRequest: { type: 'string' },
    activeRuns: { type: 'array', items: { type: 'string' } },
    peakBytes: { type: 'number' },
    cleanupComplete: { type: 'boolean' },
  },
}

const waitSchema = {
  type: 'object',
  required: ['finished', 'stillActive'],
  properties: {
    finished: { type: 'array', items: { type: 'string' } },
    stillActive: { type: 'array', items: { type: 'string' } },
  },
}

function waitPrompt(pkg, runIds) {
  return `Act only as a run watcher for backfill ${ARGS.runId}, package ${pkg}. Do not modify source code, dispatch, rerun, cancel, or spawn subagents.

Poll these GitHub Actions run IDs in riseproject-dev/python-wheels with \`gh api repos/riseproject-dev/python-wheels/actions/runs/<id> -q .status\`: ${runIds.join(', ')}. Check every ${WAIT_POLL_MINUTES} minutes with one background or monitored polling loop; foreground sleep may be blocked. Stop polling once every run has status completed, or after ${WAIT_MAX_HOURS} hours, whichever comes first. Return the run IDs that completed in finished and the others in stillActive. Return no prose.`
}

function prompt(pkg, iteration) {
  const worktree = `${ARGS.root}/.claude/worktrees/backfill/${ARGS.runId}/${pkg}/${iteration}`
  const scratch = `${ARGS.root}/.git/pw-scratch/backfill/${ARGS.runId}/${pkg}/${iteration}`
  const coordination = `${ARGS.root}/.git/pw-locks/backfill-${ARGS.runId}`
  return `Read ${ARGS.root}/.claude/workflows/backfill-pending-versions/worker-prompt.md and follow it exactly as your task. Substitute these literal values everywhere in that template:
__PACKAGE__=${pkg}
__RUN_ID__=${ARGS.runId}
__ITERATION__=${iteration}
__ROOT__=${ARGS.root}
__WORKTREE__=${worktree}
__SCRATCH__=${scratch}
__COORDINATION__=${coordination}

You are a fresh native Claude subagent for only this iteration. Do not spawn subagents. Disk cleanup and cleanupComplete=true are mandatory even on failure.`
}

for (let round = 1; active.length; round++) {
  log(`Round ${round}: ${active.length} package iteration(s), dynamically capped at ${MAX_AGENTS_AT_ONCE} native agents`)
  const retry = []
  const activeRuns = {}
  let waiting = [...active]
  while (waiting.length) {
    calls += 1
    const load = await agent(loadPrompt(), {
      label: `runner-load:${round}`,
      phase: 'Backfill',
      schema: loadSchema,
      model: GATE_MODEL,
    })
    if (!load) throw new Error('runner load gate returned no result')
    const concurrency = Math.max(1, Math.min(MAX_AGENTS_AT_ONCE, Math.floor(load.concurrency)))
    log(`Runner load: ${load.running} running, ${load.pending} pending, ${load.reserved} reserved; launching ${concurrency} package agent(s)`)
    const group = waiting.splice(0, concurrency)
    const results = await pipeline(group, pkg => {
      calls += 1
      return agent(prompt(pkg, round), {
        label: `backfill:${pkg}:${round}`,
        phase: 'Backfill',
        schema,
        model: PACKAGE_MODEL,
      })
    })
    for (let index = 0; index < group.length; index++) {
      const result = results[index]
      if (!result) {
        retry.push(group[index])
      } else if (result.status === 'retry') {
        retry.push(result.package)
        const ids = (result.activeRuns || []).filter(id => /^[0-9]+$/.test(String(id)))
        if (ids.length) activeRuns[result.package] = ids
      } else {
        terminal.push(result)
      }
    }
  }
  active = [...new Set(retry)]
  const watched = active.filter(pkg => activeRuns[pkg])
  if (watched.length) {
    log(`Waiting for active runs of ${watched.join(', ')} before the next iteration`)
    await parallel(watched.map(pkg => () => {
      calls += 1
      return agent(waitPrompt(pkg, activeRuns[pkg]), {
        label: `wait:${pkg}:${round}`,
        phase: 'Backfill',
        schema: waitSchema,
        model: WAIT_MODEL,
      })
    }))
  }
}

return {
  runId: ARGS.runId,
  results: terminal,
  retry: active,
  notStarted,
  remaining: [...new Set([...active, ...notStarted])],
  agentCalls: calls,
  next: active.length || notStarted.length
    ? 'Invoke this workflow again with the same root and runId and packages set to remaining.'
    : 'The requested package set reached terminal states.',
}
