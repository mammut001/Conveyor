/** Turn goals, supervisor tasks, code-change jobs and workflows into one row. No fetching. */

import { isChatSessionId, stateLabel } from '../ux/consoleModel'

export type WorkKind = 'goal' | 'task' | 'job' | 'workflow'

export type WorkRow = {
  key: string
  kind: WorkKind
  id: string
  /** Group label. A workflow that is not a repository stays in 工作流. */
  repo: string
  title: string
  status: string
  next: string
  at: number
  sessionId?: string
  /** This code change started in a chat session. */
  chat?: boolean
  /** Can move to the old-leftovers section once idle for more than 3 days. */
  leftover?: boolean
  repoId?: string
  worktreeId?: string
}

type Loose = Record<string, unknown>

const GOAL_OPEN = new Set(['running', 'waiting_user', 'waiting_quota', 'failed'])
const GOAL_STATUS: Record<string, string> = {
  running: '进行中',
  waiting_user: '等你回复',
  waiting_quota: '等待额度恢复',
  achieved: '已达成',
  stopped: '已停止',
  exhausted: '已用完轮数',
  failed: '失败',
}
const TASK_DONE = new Set(['completed', 'succeeded', 'cancelled', 'ok', 'passed', 'skipped'])
const TASK_STATUS: Record<string, string> = {
  created: '待派发', pending_dispatch: '待派发', pending: '等待中', queued: '排队中',
  dispatching: '派发中', dispatched: '已派发', running: '执行中', analyzing: '分析中',
  implementing: '实现中', reviewing: '审查中', verifying: '验收中', repair_pending: '待修复',
  repairing: '修复中', waiting_user: '等待确认', waiting_for_user: '等待确认',
  waiting_for_human: '等待人工', needs_attention: '需要处理', needs_validation: '待配置自动检查',
  blocked: '受阻', failed: '失败', cancelled: '已取消', completed: '已完成', succeeded: '已完成',
  interrupted: '已中断',
}
const WORKFLOW_STATUS: Record<string, string> = {
  active: '进行中', paused: '暂停了', failed: '没完成', waiting_for_human: '等你',
  needs_reverification: '等你再看一遍', completed: '完成了', cancelled: '已取消',
  ready: '可以开始', pending: '还没开始', running: '进行中',
}
const WORKFLOW_DONE = new Set(['completed', 'cancelled'])
const LEFTOVER_STATES = new Set(['failed', 'interrupted', 'blocked'])
const OLD_WORK_MS = 3 * 24 * 60 * 60 * 1000

function str(value: unknown): string {
  return typeof value === 'string' ? value.trim() : ''
}

function num(value: unknown): number {
  const n = typeof value === 'number' ? value : typeof value === 'string' && value.trim() ? Number(value) : NaN
  return Number.isFinite(n) ? n : 0
}

export function workTime(value: unknown): number {
  if (typeof value === 'number' && Number.isFinite(value)) return value < 1e12 ? value * 1000 : value
  if (typeof value !== 'string') return 0
  const text = value.trim()
  if (!text) return 0
  if (/^\d+(\.\d+)?$/.test(text)) {
    const n = Number(text)
    return n < 1e12 ? n * 1000 : n
  }
  const parsed = Date.parse(text)
  return Number.isFinite(parsed) ? parsed : 0
}

function firstLine(value: string): string {
  const line = value.split('\n').map(part => part.trim()).find(Boolean) || ''
  return line.length > 40 ? `${line.slice(0, 40)}…` : line
}

function goalTitle(row: Loose): string {
  const stored = str(row.title)
  const source = stored && !stored.includes('[truncated]') ? stored : str(row.outcome)
  return firstLine(source) || '一个目标'
}

function goalStatus(state: string): string {
  return GOAL_STATUS[state] || state || '未知'
}

function goalNext(row: Loose, state: string): string {
  if (state === 'waiting_user') return '等你回复'
  if (state === 'waiting_quota') return '等待额度恢复'
  if (state === 'failed') return '失败了'
  if (state === 'running') {
    const used = num(row.iterations_used)
    return used > 0 ? `正在跑第 ${Math.floor(used)} 轮` : '正在准备第 1 轮'
  }
  return goalStatus(state)
}

function taskStatus(state: string): string {
  return TASK_STATUS[state] || state || '未知'
}

function taskNext(row: Loose, state: string): string {
  const stage = str(row.stage).toLowerCase().split(':')[0]
  const repair = Math.max(0, Math.floor(num(row.repair_round)))
  const error = str(row.error)
  if (state === 'failed' && (stage === 'validation' || /validation|验收/i.test(error))) return '检查没过'
  if (state === 'needs_validation') return '待配置自动检查'
  if (state === 'waiting_user' || state === 'waiting_for_user' || state === 'waiting_for_human') return '等你看差异'
  if (state === 'repair_pending' || state === 'repairing' || stage === 'repair') {
    return `正在跑第 ${Math.max(1, repair)} 轮`
  }
  if (repair > 0 && (state === 'running' || state === 'implementing')) return `正在跑第 ${repair} 轮`
  if (stage === 'validation' || state === 'verifying' || state === 'reviewing') return '运行自动检查'
  return taskStatus(state)
}

function baseName(path: string): string {
  const parts = path.split(/[/\\]/).filter(Boolean)
  return parts[parts.length - 1] || ''
}

function repoLabel(id: string, path: string, names: Map<string, string>): string {
  if (id && names.get(id)) return names.get(id) || '未命名仓库'
  const base = baseName(path)
  if (base) return base
  return '未命名仓库'
}

export function rowsFromGoals(goals: unknown[], names: Map<string, string>): WorkRow[] {
  const out: WorkRow[] = []
  for (const item of goals) {
    if (!item || typeof item !== 'object') continue
    const row = item as Loose
    const state = str(row.state).toLowerCase()
    if (!GOAL_OPEN.has(state)) continue
    const id = str(row.id)
    if (!id) continue
    const repoId = str(row.repo_id)
    out.push({
      key: `goal:${id}`,
      kind: 'goal',
      id,
      repo: repoLabel(repoId, '', names),
      title: goalTitle(row),
      status: goalStatus(state),
      next: goalNext(row, state),
      at: workTime(row.updated_at) || workTime(row.created_at),
      leftover: LEFTOVER_STATES.has(state),
      repoId,
      worktreeId: str(row.worktree_id) || undefined,
    })
  }
  return out
}

export function rowsFromTasks(tasks: unknown[], names: Map<string, string>): WorkRow[] {
  const out: WorkRow[] = []
  for (const item of tasks) {
    if (!item || typeof item !== 'object') continue
    const row = item as Loose
    const state = str(row.state).toLowerCase()
    if (!state || TASK_DONE.has(state)) continue
    const id = str(row.id)
    if (!id) continue
    const meta = row.metadata && typeof row.metadata === 'object' ? row.metadata as Loose : {}
    const repoId = str(meta.repo_id)
    const path = str(row.repo_path) || str(meta.repo_path)
    out.push({
      key: `task:${id}`,
      kind: 'task',
      id,
      repo: repoLabel(repoId, path, names),
      title: firstLine(str(row.goal)) || '一次改代码',
      status: taskStatus(state),
      next: taskNext(row, state),
      at: workTime(row.updated_at) || workTime(row.created_at),
      leftover: LEFTOVER_STATES.has(state),
      repoId: repoId || undefined,
      worktreeId: str(meta.worktree_id) || undefined,
      sessionId: str(meta.session_id) || undefined,
    })
  }
  return out
}

type LooseJob = Loose & { changed_files?: unknown; metadata?: Loose | null }
type LooseSession = Loose & { latest_job?: { id?: string } | null; active_refinement?: { turn_count?: number } | null }

function sessionForJob(jobId: string, chatId: string, sessions: LooseSession[]): LooseSession | undefined {
  return sessions.find(session => session.latest_job?.id === jobId || str(session.id) === chatId)
}

function jobFiles(job: LooseJob): number {
  return Array.isArray(job.changed_files) ? job.changed_files.length : 0
}

export function rowsFromJobs(jobs: unknown[], sessions: unknown[], names: Map<string, string>): WorkRow[] {
  const known = sessions.filter((item): item is LooseSession => Boolean(item) && typeof item === 'object')
  const out: WorkRow[] = []
  for (const item of jobs) {
    if (!item || typeof item !== 'object') continue
    const job = item as LooseJob
    const id = str(job.id)
    const state = str(job.state).toLowerCase()
    const mode = str(job.mode).toLowerCase()
    const files = jobFiles(job)
    if (!id || !state) continue
    const code = mode === 'fix' || files > 0
    const busy = state === 'running' || state === 'queued' || state === 'failed' || state === 'interrupted'
    const awaiting = files > 0 && (state === 'completed' || state === 'interrupted')
    if (!code || (!busy && !awaiting)) continue
    const session = sessionForJob(id, str(job.chat_id), known)
    const sessionId = str(session?.id)
    if (sessionId.includes('supwt-')) continue
    const meta = job.metadata && typeof job.metadata === 'object' ? job.metadata : {}
    const repoId = str(meta.repo_id)
    const path = str(meta.repo_path) || str(meta.workspace_path)
    const chat = Boolean(sessionId) && (isChatSessionId(sessionId) || str(session?.source_chat_id).startsWith('webchat-'))
    const turn = num(session?.active_refinement?.turn_count)
    let next = stateLabel(state)
    if ((state === 'running' || state === 'queued') && turn > 0) next = `正在跑第 ${Math.floor(turn)} 轮`
    else if (awaiting) next = '等你看差异'
    else if (state === 'failed') next = '失败了'
    const title = firstLine(str(session?.title)) || firstLine(str(job.prompt_preview)) || '一次改代码'
    out.push({
      key: `job:${id}`,
      kind: 'job',
      id,
      repo: repoId || path ? repoLabel(repoId, path, names) : (chat ? '对话' : '改代码'),
      title,
      status: stateLabel(state),
      next,
      at: workTime(job.updated_at) || workTime(job.created_at) || workTime(session?.last_activity),
      leftover: awaiting || LEFTOVER_STATES.has(state),
      sessionId: sessionId || undefined,
      chat,
      repoId: repoId || undefined,
    })
  }
  return out
}

function workflowNext(state: string, steps: unknown): string {
  if (state === 'waiting_for_human') return '等你处理'
  if (state === 'needs_reverification') return '等你再看一遍'
  if (state === 'failed') return '没完成'
  if (state === 'paused') return '暂停了'
  if (Array.isArray(steps)) {
    const current = steps.find(step => step && typeof step === 'object' && str((step as Loose).state) !== 'completed') as Loose | undefined
    const label = current ? str(current.label) : ''
    if (label && /[\u4e00-\u9fff]/.test(label)) return label
  }
  if (state === 'running' || state === 'active') return '正在做'
  return WORKFLOW_STATUS[state] || '正在做'
}

export function rowsFromWorkflows(items: unknown[]): WorkRow[] {
  const out: WorkRow[] = []
  for (const item of items) {
    if (!item || typeof item !== 'object') continue
    const row = item as Loose
    const state = str(row.state).toLowerCase()
    if (!state || WORKFLOW_DONE.has(state)) continue
    const id = str(row.id)
    if (!id) continue
    out.push({
      key: `workflow:${id}`,
      kind: 'workflow',
      id,
      repo: '工作流',
      title: firstLine(str(row.title)) || '一个工作流',
      status: WORKFLOW_STATUS[state] || '进行中',
      next: workflowNext(state, row.steps),
      at: workTime(row.updated_at),
      leftover: LEFTOVER_STATES.has(state),
    })
  }
  return out
}

export type WorkGroup = { name: string; rows: WorkRow[] }

export function groupWorkRows(rows: WorkRow[]): WorkGroup[] {
  const buckets = new Map<string, WorkRow[]>()
  for (const row of rows) {
    const name = row.repo || '未命名仓库'
    const list = buckets.get(name)
    if (list) list.push(row)
    else buckets.set(name, [row])
  }
  const groups = [...buckets.entries()].map(([name, list]) => {
    list.sort((a, b) => b.at - a.at || a.title.localeCompare(b.title, 'zh'))
    return { name, rows: list, at: list.reduce((max, row) => Math.max(max, row.at), 0) }
  })
  groups.sort((a, b) => b.at - a.at || a.name.localeCompare(b.name, 'zh'))
  return groups.map(({ name, rows: list }) => ({ name, rows: list }))
}

/** Split rows into active ones and leftovers that have sat idle for more than 3 days. */
export function splitWorkRows(rows: WorkRow[], now: number): { current: WorkRow[]; old: WorkRow[] } {
  const current: WorkRow[] = []
  const old: WorkRow[] = []
  for (const row of rows) {
    if (row.leftover && row.at > 0 && now - row.at > OLD_WORK_MS) old.push(row)
    else current.push(row)
  }
  return { current, old }
}

/** True when `next` adds information beyond `status`. */
export function hasDistinctNext(status: string, next: string): boolean {
  const s = status.trim()
  const n = next.trim()
  return Boolean(n && n !== s && n !== `${s}了`)
}

/** Which row the current hash should point at, before the owner picks one. */
export function defaultWorkKey(view: string, rows: WorkRow[], sessionId?: string): string {
  if (view === 'tasks') {
    const mine = rows.find(row => row.kind === 'job' && sessionId && row.sessionId === sessionId)
    return (mine || rows.find(row => row.kind === 'job'))?.key || ''
  }
  if (view === 'workflows') return rows.find(row => row.kind === 'workflow')?.key || ''
  if (view === 'code') return rows.find(row => row.kind === 'goal')?.key || rows.find(row => row.kind === 'task')?.key || ''
  return ''
}
