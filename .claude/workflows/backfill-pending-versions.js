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
// A package that returns retry while one of its runs is still active waits for
// that run here, in code, instead of starting a new iteration agent that would
// only find the same run still active. The script has no network access, so
// each poll is a short agent that runs a checked-in script and returns its
// output; every decision (thresholds, concurrency, when to stop waiting) is
// made below.
const WAIT_POLL_MINUTES = 10
const WAIT_MAX_HOURS = 24
const GATE_POLL_MINUTES = 5
const MAX_RUNNING = 40
const MAX_ACTIVE = 50
// Package agents diagnose failures and develop patches, so they run on sonnet.
// The poll agents only run one script and return its output, so they run on
// haiku.
const PACKAGE_MODEL = 'sonnet'
const HELPER_MODEL = 'haiku'
const HELPERS = `${ARGS.root}/.claude/workflows/backfill-pending-versions`
const COORDINATION = `${ARGS.root}/.git/pw-locks/backfill-${ARGS.runId}`
const selected = allPackages.slice(0, MAX_PACKAGES)
const notStarted = allPackages.slice(MAX_PACKAGES)
const terminal = []
let active = selected
let calls = 0

const loadSchema = {
  type: 'object',
  required: ['running', 'pending', 'reserved', 'error'],
  properties: {
    running: { type: 'number' },
    pending: { type: 'number' },
    reserved: { type: 'number' },
    error: { type: 'string' },
  },
}

function loadPrompt() {
  return `Run exactly this command and return its output: python3 -I ${HELPERS}/runner-load.py ${COORDINATION}

It prints one JSON object with running, pending and reserved. Return those three numbers and an empty error string. If the command fails or prints anything else, return zeros and put the error text in error. Do nothing else and return no prose.`
}

function concurrencyFor(slots) {
  const wanted = slots >= 30 ? 4 : slots >= 20 ? 3 : slots >= 10 ? 2 : 1
  return Math.min(wanted, MAX_AGENTS_AT_ONCE)
}

const sleep = minutes => new Promise(resolve => setTimeout(resolve, minutes * 60 * 1000))

// Returns once the riseproject-dev queue has room: running below MAX_RUNNING and
// running + pending + reserved below MAX_ACTIVE. Never returns while the
// scheduler cannot be read.
async function waitForCapacity(round) {
  for (;;) {
    calls += 1
    const load = await agent(loadPrompt(), {
      label: `runner-load:${round}`,
      phase: 'Backfill',
      schema: loadSchema,
      model: HELPER_MODEL,
    })
    if (load && !load.error) {
      const effectiveActive = load.running + load.pending + load.reserved
      if (load.running < MAX_RUNNING && effectiveActive < MAX_ACTIVE) {
        return { ...load, effectiveActive, concurrency: concurrencyFor(MAX_ACTIVE - effectiveActive) }
      }
      log(`Runner gate closed: ${load.running} running, ${load.pending} pending, ${load.reserved} reserved; checking again in ${GATE_POLL_MINUTES} min`)
    } else {
      log(`Runner gate could not read the scheduler (${load ? load.error : 'no result'}); checking again in ${GATE_POLL_MINUTES} min`)
    }
    await sleep(GATE_POLL_MINUTES)
  }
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
  required: ['runs'],
  properties: {
    runs: {
      type: 'array',
      items: {
        type: 'object',
        required: ['id', 'status'],
        properties: { id: { type: 'string' }, status: { type: 'string' } },
      },
    },
  },
}

function waitPrompt(runIds) {
  return `Run exactly this command and return its output: ${HELPERS}/run-status.sh ${runIds.join(' ')}

It prints one JSON array of {id, status}. Return it as runs. Do nothing else and return no prose.`
}

// Polls the given runs until every one has completed or WAIT_MAX_HOURS have
// passed. Returns the run IDs that are still active; a run whose status
// cannot be read counts as active.
async function waitForRuns(pkg, round, runIds) {
  let remaining = [...runIds]
  const maxPolls = Math.ceil((WAIT_MAX_HOURS * 60) / WAIT_POLL_MINUTES)
  for (let poll = 1; poll <= maxPolls && remaining.length; poll++) {
    calls += 1
    const result = await agent(waitPrompt(remaining), {
      label: `wait:${pkg}:${round}`,
      phase: 'Backfill',
      schema: waitSchema,
      model: HELPER_MODEL,
    })
    if (result) {
      const done = new Set(result.runs.filter(run => run.status === 'completed').map(run => run.id))
      remaining = remaining.filter(id => !done.has(id))
    }
    if (remaining.length && poll < maxPolls) await sleep(WAIT_POLL_MINUTES)
  }
  return remaining
}

function prompt(pkg, iteration) {
  const worktree = `${ARGS.root}/.claude/worktrees/backfill/${ARGS.runId}/${pkg}/${iteration}`
  const scratch = `${ARGS.root}/.git/pw-scratch/backfill/${ARGS.runId}/${pkg}/${iteration}`
  return `Read ${ARGS.root}/.claude/workflows/backfill-pending-versions/worker-prompt.md and follow it exactly as your task. Substitute these literal values everywhere in that template:
__PACKAGE__=${pkg}
__RUN_ID__=${ARGS.runId}
__ITERATION__=${iteration}
__ROOT__=${ARGS.root}
__WORKTREE__=${worktree}
__SCRATCH__=${scratch}
__COORDINATION__=${COORDINATION}

You are a fresh native Claude subagent for only this iteration. Do not spawn subagents. Disk cleanup and cleanupComplete=true are mandatory even on failure.`
}

for (let round = 1; active.length; round++) {
  log(`Round ${round}: ${active.length} package iteration(s), dynamically capped at ${MAX_AGENTS_AT_ONCE} native agents`)
  const retry = []
  const activeRuns = {}
  let waiting = [...active]
  while (waiting.length) {
    const load = await waitForCapacity(round)
    const concurrency = load.concurrency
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
    await parallel(watched.map(pkg => () => waitForRuns(pkg, round, activeRuns[pkg])))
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
