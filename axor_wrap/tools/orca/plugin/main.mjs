// axor in Orca (axor-wrap's outside-tools §6.1). Plain JavaScript, no build step.
//
// - agent.launch.before: an agent CLI Orca starts on this computer (claude,
//   codex, qwen) runs through axor's shim in ~/.axor/bin, which keeps axor's
//   hooks on, and says it was Orca that started it (AXOR_LAUNCHER=orca). The
//   hook fails closed (onError: deny in the manifest).
// - workspace.created: the new worktree is told to axor, so the repository's
//   journal of outside text knows it before its first agent's first call.
// - "Give to axor: tree" / "Give to axor: swarm" and the panel hand a task to
//   the repository's axor factory (`axor-wrap work submit --from orca`).
//
// How axor-wrap is run is in axor-command.json beside this file, written by
// `axor-wrap tools connect orca`: a desktop app's PATH rarely holds it.
import { execFile } from 'node:child_process'
import { createHash } from 'node:crypto'
import { existsSync, readFileSync } from 'node:fs'
import { homedir } from 'node:os'
import { basename, dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

const HERE = dirname(fileURLToPath(import.meta.url))
const WINDOWS = process.platform === 'win32'
const AGENTS = { claude: 'claude', codex: 'codex', qwen: 'qwen' }
const ENV_ASSIGNMENT = /^[A-Za-z_][A-Za-z0-9_]*=/

export function readSetup(folder = HERE) {
  try {
    const got = JSON.parse(readFileSync(join(folder, 'axor-command.json'), 'utf8'))
    if (Array.isArray(got.command) && got.command.length > 0) {
      return { command: got.command.map(String), plane: String(got.plane || ''), home: String(got.home || '') }
    }
  } catch {
    // not connected through axor-wrap: the plain command on PATH
  }
  return { command: ['axor-wrap'], plane: '', home: '' }
}

export function shimDir(setup) {
  return join(setup.home || homedir(), '.axor', 'bin')
}

// The words of a shell command line: enough to find the program it starts.
export function words(command) {
  const out = []
  let word = ''
  let quote = ''
  let started = false
  for (const ch of command) {
    if (quote) {
      if (ch === quote) quote = ''
      else word += ch
    } else if (ch === "'" || ch === '"') {
      quote = ch
      started = true
    } else if (ch === ' ' || ch === '\t') {
      if (started || word) out.push(word)
      word = ''
      started = false
      if (out.length > 32) break
    } else {
      word += ch
      started = true
    }
  }
  if (!quote && (started || word)) out.push(word)
  return out
}

function quoted(path) {
  if (WINDOWS) return /[\s"&|<>^]/.test(path) ? null : path
  return "'" + path.replace(/'/g, "'\\''") + "'"
}

// Where the program word starts and ends in the command line (after env assignments).
function programSpan(command) {
  let i = 0
  const n = command.length
  while (i < n) {
    while (i < n && (command[i] === ' ' || command[i] === '\t')) i++
    const start = i
    let quote = ''
    while (i < n) {
      const ch = command[i]
      if (quote) {
        if (ch === quote) quote = ''
      } else if (ch === "'" || ch === '"') {
        quote = ch
      } else if (ch === ' ' || ch === '\t') {
        break
      }
      i++
    }
    const word = words(command.slice(start, i))[0] ?? ''
    if (!ENV_ASSIGNMENT.test(word)) return { start, end: i, word }
  }
  return null
}

function agentOf(word) {
  const name = basename(word.replace(/\\/g, '/')).replace(/\.(exe|cmd|bat|ps1)$/i, '')
  return AGENTS[name] ?? null
}

// The launch as axor runs it, or null to leave it as it is.
export function guardedLaunch(event, setup, exists = existsSync) {
  const command = typeof event.command === 'string' ? event.command : ''
  const span = programSpan(command)
  if (!span) return null
  const binary = agentOf(span.word)
  if (!binary) return null
  const env = { ...(event.env || {}), AXOR_LAUNCHER: 'orca' }
  const folder = shimDir(setup)
  const shim = join(folder, WINDOWS ? `${binary}.exe` : binary)
  const already = span.word.replace(/\\/g, '/').startsWith(folder.replace(/\\/g, '/') + '/')
  if (already || !exists(shim)) return { command, env }
  const word = quoted(shim)
  if (word === null) return { command, env }
  return { command: command.slice(0, span.start) + word + command.slice(span.end), env }
}

export function isLocal(workspace) {
  if (!workspace) return false
  if (workspace.hostId && workspace.hostId !== 'local') return false
  const path = String(workspace.path || '').replace(/\\/g, '/').toLowerCase()
  return !path.startsWith('//wsl')
}

export function run(setup, args, { timeoutMs = 60000, input } = {}) {
  const [program, ...first] = setup.command
  return new Promise((resolve) => {
    const child = execFile(program, [...first, ...args], { timeout: timeoutMs, maxBuffer: 4 << 20, windowsHide: true },
      (error, stdout, stderr) => resolve({ code: error ? (typeof error.code === 'number' ? error.code : 1) : 0, stdout: String(stdout), stderr: String(stderr) }))
    child.stdin?.end(input ?? '')
  })
}

export function boardId(repo) {
  const lower = String(repo).toLowerCase()
  const slug = lower.replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 50)
  return `${slug}-${createHash('sha256').update(lower).digest('hex').slice(0, 4)}`
}

export function itemUrl(plane, item) {
  if (!plane || !item || !item.repo || !item.id) return ''
  return `${plane.replace(/\/+$/, '')}/#/factory/${boardId(item.repo)}/${encodeURIComponent(item.id)}`
}

export default function activate(orca) {
  const setup = readSetup()
  const workspaces = new Map()

  async function refresh() {
    try {
      const got = await orca.host.call('workspace.list', {})
      for (const w of got.workspaces || []) workspaces.set(w.id, w)
    } catch (error) {
      orca.log(`axor: workspaces not read: ${error?.message ?? error}`)
    }
  }

  async function workspace(id) {
    if (!id) return null
    if (!workspaces.has(id)) await refresh()
    return workspaces.get(id) ?? null
  }

  async function focused() {
    const context = await orca.host.call('workspace.readContext', {})
    if (!context || !context.workspaceId) return null
    return { context, workspace: await workspace(context.workspaceId) }
  }

  refresh()

  orca.hooks.on('agent.launch.before', async (event, next) => {
    if (!event.workspaceId || !agentOf(programSpan(String(event.command || ''))?.word ?? '')) return next(event)
    // decided well inside Orca's 2 s: a slow lookup leaves the command as it is
    const where = await Promise.race([workspace(event.workspaceId),
      new Promise((resolve) => setTimeout(() => resolve(undefined), 800))])
    // a workspace on SSH, WSL or another runtime: its agents are that host's, not this computer's
    if (where && !isLocal(where)) return next(event)
    try {
      const guarded = guardedLaunch(event, setup)
      if (!guarded) return next(event)
      if (!where) return next({ ...event, env: guarded.env })
      return next({ ...event, command: guarded.command, env: guarded.env })
    } catch (error) {
      return { deny: `axor could not put its guard on this agent: ${error?.message ?? error}` }
    }
  })

  orca.events.on('workspace.created', async (payload) => {
    workspaces.set(payload.workspaceId, { id: payload.workspaceId, kind: payload.kind, path: payload.path, branch: payload.branch, hostId: null })
    await refresh()
    const where = workspaces.get(payload.workspaceId)
    if (!payload.path || !isLocal(where)) return
    const done = await run(setup, ['tools', 'register-worktree', payload.path, '--tool', 'orca'])
    if (done.code !== 0) orca.log(`axor: ${payload.path} not registered: ${done.stderr.trim()}`)
  })

  async function taskOf(args, workspaceId) {
    if (args && typeof args === 'object' && typeof args.text === 'string' && args.text.trim()) return args.text
    if (typeof args === 'string' && args.trim()) return args
    try {
      const got = await orca.host.call('agents.list', { workspaceId })
      const task = (got.agents || []).map((a) => a.task?.title).find((t) => t && t.trim())
      if (task) return task
    } catch {
      // no agent with a task here
    }
    return ''
  }

  async function give(way, text, workspaceId) {
    const where = await workspace(workspaceId)
    if (!where || !where.path) return { ok: false, said: 'Open a workspace of a repository first.' }
    if (!isLocal(where)) return { ok: false, said: 'axor takes work from workspaces on this computer only.' }
    if (!text || !text.trim()) return { ok: false, said: 'Nothing to give: write the task in the axor panel, or give the agent a task first.' }
    const done = await run(setup, ['work', 'submit', '--from', 'orca', '--way', way, '--checkout', where.path, '--text-file', '-', '--json'], { input: text })
    let got = null
    try { got = JSON.parse(done.stdout) } catch { got = null }
    if (done.code !== 0 || !got || got.ok === false) {
      const why = got?.error?.message || done.stderr.trim() || `axor-wrap exited ${done.code}`
      return { ok: false, said: `axor did not take it: ${why}` }
    }
    return { ok: true, said: `axor took it: ${got.id} (${got.state})`, item: got, url: itemUrl(setup.plane, got) }
  }

  for (const way of ['tree', 'swarm']) {
    orca.commands.register(`axor.give.${way}`, async (args) => {
      const here = await focused()
      if (!here) return 'Open a workspace of a repository first.'
      const text = await taskOf(args, here.context.workspaceId)
      const done = await give(way, text, here.context.workspaceId)
      if (done.ok) {
        orca.host.call('notifications.show', { title: 'axor', body: done.said }).catch(() => {})
      }
      return done.said
    })
  }

  orca.panels.handle('items', async () => {
    const here = await focused()
    if (!here || !here.workspace) return { items: [], said: 'Open a workspace of a repository.' }
    if (!isLocal(here.workspace)) return { items: [], said: 'This workspace is not on this computer.' }
    const done = await run(setup, ['work', 'list', '--checkout', here.workspace.path, '--json'], { timeoutMs: 15000 })
    let got = null
    try { got = JSON.parse(done.stdout) } catch { got = null }
    if (done.code !== 0 || !got || !Array.isArray(got.items)) {
      return { items: [], said: got?.error?.message || done.stderr.trim() || 'axor did not answer: is its daemon running?' }
    }
    return {
      items: got.items.map((item) => ({ ...item, url: itemUrl(setup.plane, item) })),
      said: got.items.length ? '' : 'No work from your tools in this repository yet.',
      workspace: here.workspace.name || here.workspace.path
    }
  })

  orca.panels.handle('give', async (input) => {
    const here = await focused()
    if (!here) return { ok: false, said: 'Open a workspace of a repository first.' }
    const way = input && ['tree', 'swarm', 'single', 'auto'].includes(input.way) ? input.way : 'tree'
    return give(way, input && typeof input.text === 'string' ? input.text : '', here.context.workspaceId)
  })
}
