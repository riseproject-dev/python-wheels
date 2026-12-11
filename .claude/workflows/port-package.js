export const meta = {
  name: 'port-package',
  description: 'Run fresh native package agents that triage and port one new riscv64 package',
  whenToUse: 'Invoked by the project port-package command with args {root, runId, package}. Runs one package through bounded, resumable iterations.',
  phases: [
    { title: 'Triage', detail: 'verify the latest release, genuine wheel gap, dependencies, and blockers' },
    { title: 'Implement', detail: 'build and validate the port locally under riscv64 QEMU' },
    { title: 'CI', detail: 'open the package PR, observe CI, and repair deterministic failures' },
    { title: 'Cleanup', detail: 'remove every completed iteration worktree, scratch tree, and owned Docker resource' },
  ],
}

const ARGS = typeof args === 'string' ? (() => { try { return JSON.parse(args) } catch { return args } })() : args
if (!ARGS || typeof ARGS !== 'object' || typeof ARGS.root !== 'string' || typeof ARGS.runId !== 'string' || typeof ARGS.package !== 'string') {
  throw new Error('requires args {root: "/absolute/repo", runId: "safe-id", package: "slug"}')
}
if (!ARGS.root.startsWith('/') || !/^[A-Za-z0-9._-]+$/.test(ARGS.runId)) throw new Error('unsafe root or runId')
if (!/^[a-z0-9][a-z0-9._-]*$/.test(ARGS.package) || ARGS.package.includes('..')) {
  throw new Error(`unsafe package slug ${JSON.stringify(ARGS.package)}`)
}

const PACKAGE_MODEL = 'sonnet'
const HELPER_MODEL = 'haiku'
const WAIT_POLL_MINUTES = 10
const WAIT_MAX_HOURS = 24
const GATE_POLL_MINUTES = 5
const MAX_RUNNING = 40
const MAX_ACTIVE = 50
const SCRIPTS = `${ARGS.root}/.claude/scripts`
const WORKER_PROMPT = `${ARGS.root}/.claude/workflows/port-package/worker-prompt.md`
const COORDINATION = `${ARGS.root}/.git/pw-locks/workflow-${ARGS.runId}`
const sleep = minutes => new Promise(resolve => setTimeout(resolve, minutes * 60 * 1000))
let calls = 0
let iteration = 0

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
  return `Run exactly this command and return its output: python3 -I ${SCRIPTS}/runner-load.py ${COORDINATION}

It prints one JSON object with running, pending and reserved. Return those three numbers and an empty error string. If the command fails or prints anything else, return zeros and put the error text in error. Do nothing else and return no prose.`
}

async function waitForCapacity() {
  for (;;) {
    calls += 1
    const load = await agent(loadPrompt(), {
      label: `runner-load:${ARGS.package}`,
      phase: 'Triage',
      schema: loadSchema,
      model: HELPER_MODEL,
    })
    if (load && !load.error) {
      const active = load.running + load.pending + load.reserved
      if (load.running < MAX_RUNNING && active < MAX_ACTIVE) return { ...load, active }
      log(`Runner gate closed: ${load.running} running, ${load.pending} pending, ${load.reserved} reserved; checking again in ${GATE_POLL_MINUTES} min`)
    } else {
      log(`Runner gate could not read the scheduler (${load ? load.error : 'no result'}); checking again in ${GATE_POLL_MINUTES} min`)
    }
    await sleep(GATE_POLL_MINUTES)
  }
}

const resultSchema = {
  type: 'object',
  required: ['package', 'version', 'status', 'queueStatus', 'queuePersisted', 'summary', 'nextAction', 'workflowRuns', 'pullRequest', 'activeRuns', 'peakBytes', 'cleanupComplete'],
  properties: {
    package: { type: 'string' },
    version: { type: 'string' },
    status: {
      type: 'string',
      enum: ['retry', 'pr-ready', 'published', 'publishing', 'blocked-on-dependency', 'blocked', 'no-gap', 'parked', 'not-applicable', 'failed'],
    },
    queueStatus: { type: 'string' },
    queuePersisted: { type: 'boolean' },
    summary: { type: 'string' },
    nextAction: { type: 'string' },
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

function workerTask() {
  const worktree = `${ARGS.root}/.claude/worktrees/backfill/${ARGS.runId}/${ARGS.package}/${iteration}`
  const scratch = `${ARGS.root}/.git/pw-scratch/backfill/${ARGS.runId}/${ARGS.package}/${iteration}`
  return `Read ${WORKER_PROMPT} and follow it exactly as your task.

Package: ${ARGS.package}
Run ID: ${ARGS.runId}
Iteration: ${iteration}
Repository root: ${ARGS.root}
Worktree: ${worktree}
Scratch root: ${scratch}
Coordination root: ${COORDINATION}

Determine the next bounded phase from live PyPI data, .queue.yml, origin/main, all PR states, the RISE registry, and current Actions runs. Perform exactly that phase, persist every required queue transition, clean all iteration resources, and return only the required structured result. Do not spawn subagents.`
}

function waitPrompt(runIds) {
  return `Run exactly this command and return its output: ${SCRIPTS}/run-status.sh ${runIds.join(' ')}

It prints one JSON array of {id, status}. Return it as runs. Do nothing else and return no prose.`
}

async function waitForRuns(runIds) {
  let remaining = [...runIds]
  const maxPolls = Math.ceil((WAIT_MAX_HOURS * 60) / WAIT_POLL_MINUTES)
  for (let poll = 1; poll <= maxPolls && remaining.length; poll++) {
    calls += 1
    const result = await agent(waitPrompt(remaining), {
      label: `wait:${ARGS.package}:${iteration}`,
      phase: 'CI',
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

for (;;) {
  iteration += 1
  const load = await waitForCapacity()
  log(`Runner load: ${load.running} running, ${load.pending} pending, ${load.reserved} reserved; starting ${ARGS.package} iteration ${iteration}`)
  calls += 1
  const result = await agent(workerTask(), {
    label: `port:${ARGS.package}:${iteration}`,
    phase: 'Triage',
    schema: resultSchema,
    model: PACKAGE_MODEL,
  })

  if (!result) continue
  if (!result.cleanupComplete) {
    log(`Iteration ${iteration} did not confirm cleanup; retrying with a fresh package agent`)
    continue
  }
  if (result.status !== 'retry') {
    return { runId: ARGS.runId, package: ARGS.package, result, agentCalls: calls, next: 'Package reached a terminal or maintainer-owned state.' }
  }

  const activeRuns = result.activeRuns.filter(id => /^[0-9]+$/.test(String(id)))
  if (activeRuns.length) {
    log(`Waiting for active runs of ${ARGS.package} before the next fresh iteration`)
    const stillActive = await waitForRuns(activeRuns)
    if (stillActive.length) {
      return {
        runId: ARGS.runId,
        package: ARGS.package,
        result,
        activeRuns: stillActive,
        agentCalls: calls,
        next: 'Invoke this workflow again with the same root, runId, and package after the active runs complete.',
      }
    }
  }
}
