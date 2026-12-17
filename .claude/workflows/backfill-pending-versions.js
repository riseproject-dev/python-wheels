export const meta = {
  name: 'backfill-pending-versions',
  description: 'Run fresh native package agents that backfill pending riscv64 versions and prepare repair PRs',
  whenToUse: 'Invoked by the project backfill-pending-versions command with args {root, runId, packages} where packages holds exactly one slug. One workflow handles one package; run one workflow per package.',
  phases: [
    { title: 'Backfill', detail: 'dispatch and observe package workflows under the shared riscv64 runner budget' },
    { title: 'Repair', detail: 'reproduce failures locally under QEMU, repair package workflows, and validate PRs' },
    { title: 'Cleanup', detail: 'remove every completed iteration worktree, scratch tree, and owned Docker resource' },
  ],
}

const ARGS = typeof args === 'string' ? (() => { try { return JSON.parse(args) } catch { return args } })() : args
if (!ARGS || typeof ARGS !== 'object' || !Array.isArray(ARGS.packages) || typeof ARGS.root !== 'string' || typeof ARGS.runId !== 'string') {
  throw new Error('requires args {root: "/absolute/repo", runId: "safe-id", packages: ["slug"], versions?: ["x.y.z"]}')
}
if (!ARGS.root.startsWith('/') || !/^[A-Za-z0-9._-]+$/.test(ARGS.runId)) throw new Error('unsafe root or runId')
// One workflow handles exactly one package. Launch one workflow per package.
if (ARGS.packages.length !== 1) {
  throw new Error(`a workflow handles exactly one package, got ${ARGS.packages.length}: launch one workflow per package`)
}
const PACKAGE = ARGS.packages[0]
if (typeof PACKAGE !== 'string' || !/^[a-z0-9][a-z0-9._-]*$/.test(PACKAGE) || PACKAGE.includes('..')) {
  throw new Error(`unsafe package slug ${JSON.stringify(PACKAGE)}`)
}
// Optional: exact upstream versions the package agent declares and pushes to
// main before backfilling (a version upgrade). Absent or empty means a plain
// backfill.
const UPGRADE_VERSIONS = ARGS.versions === undefined ? [] : ARGS.versions
if (!Array.isArray(UPGRADE_VERSIONS)) throw new Error('versions must be an array of version strings')
for (const version of UPGRADE_VERSIONS) {
  if (typeof version !== 'string' || !/^[A-Za-z0-9][A-Za-z0-9._+!-]*$/.test(version) || version.includes('..')) {
    throw new Error(`unsafe version string ${JSON.stringify(version)}`)
  }
}
if (new Set(UPGRADE_VERSIONS).size !== UPGRADE_VERSIONS.length) throw new Error('duplicate entries in versions')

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
const SCRIPTS = `${ARGS.root}/.claude/scripts`
const COORDINATION = `${ARGS.root}/.git/pw-locks/workflow-${ARGS.runId}`
let calls = 0

const loadSchema = {
  type: 'object',
  required: ['running', 'pending', 'reserved', 'error'],
  properties: {
    running: { type: 'number' },
    pending: { type: 'number' },
    reserved: { type: 'number' },
    bypass: { type: 'boolean' },
    error: { type: 'string' },
  },
}

function loadPrompt() {
  return `Run exactly this command and return its output: python3 -I ${SCRIPTS}/runner-load.py ${COORDINATION}

It prints one JSON object with running, pending and reserved, and sometimes bypass: true. Return those three numbers, bypass true only if it printed bypass true (otherwise false), and an empty error string. If the command fails or prints anything else, return zeros and put the error text in error. Do nothing else and return no prose.`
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
      if (load.bypass === true) {
        log(`Runner gate bypassed by maintainer window: ${load.running} running, ${load.pending} pending, ${load.reserved} reserved`)
        return { ...load, effectiveActive }
      }
      if (load.running < MAX_RUNNING && effectiveActive < MAX_ACTIVE) {
        return { ...load, effectiveActive }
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
  return `Run exactly this command and return its output: ${SCRIPTS}/run-status.sh ${runIds.join(' ')}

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
__UPGRADE_VERSIONS__=${UPGRADE_VERSIONS.join(' ')}

You are a fresh native Claude subagent for only this iteration. Do not spawn subagents. Disk cleanup and cleanupComplete=true are mandatory even on failure.`
}

let result = null
for (let round = 1; !result; round++) {
  const load = await waitForCapacity(round)
  log(`${PACKAGE} iteration ${round}: runner load ${load.running} running, ${load.pending} pending, ${load.reserved} reserved`)
  calls += 1
  const outcome = await agent(prompt(PACKAGE, round), {
    label: `backfill:${PACKAGE}:${round}`,
    phase: 'Backfill',
    schema,
    model: PACKAGE_MODEL,
  })
  if (!outcome) continue
  if (outcome.status !== 'retry') {
    result = outcome
    break
  }
  const ids = (outcome.activeRuns || []).filter(id => /^[0-9]+$/.test(String(id)))
  if (ids.length) {
    log(`Waiting for active runs of ${PACKAGE} before the next iteration`)
    await waitForRuns(PACKAGE, round, ids)
  }
}

return {
  runId: ARGS.runId,
  package: PACKAGE,
  results: [result],
  retry: [],
  remaining: [],
  agentCalls: calls,
  next: 'The package reached a terminal state.',
}
