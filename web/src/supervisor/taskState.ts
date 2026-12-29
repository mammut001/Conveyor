import type {
  SupervisorRepo,
  SupervisorTask,
  SupervisorTaskDetail,
  SupervisorWorktree,
} from './types'

export function isTerminalTaskState(state?: string | null): boolean {
  const key = (state || '').trim().toLowerCase()
  return ['completed', 'succeeded', 'failed', 'cancelled', 'interrupted'].includes(key)
}

/** Task states that block starting a *new* task while one is in flight (not waiting for owner). */
export const WORKTREE_INFLIGHT_TASK_STATES = new Set([
  'queued',
  'dispatching',
  'dispatched',
  'running',
  'analyzing',
  'implementing',
  'reviewing',
  'verifying',
  'repair_pending',
  'repairing',
  'cancelling',
])

/** Task states that hold a worktree lock on the API (see agent_supervisor.has_active_task_for_worktree). */
const WORKTREE_LOCKING_TASK_STATES = new Set([
  'pending_dispatch',
  ...WORKTREE_INFLIGHT_TASK_STATES,
  'waiting_user',
  'waiting_for_user',
  'waiting_for_human',
])

export function taskStateLocksWorktree(state?: string | null): boolean {
  return WORKTREE_LOCKING_TASK_STATES.has((state || '').trim().toLowerCase())
}

/** 这些状态才显示「改动」：这一轮已经跑完（成或败）或在等你确认，改动不会再有变化。 */
export const DIFF_VISIBLE_STATES = [
  'completed', 'succeeded', 'ok', 'passed',
  'failed', 'error',
  'waiting_user', 'waiting_for_user', 'waiting_for_human',
  'needs_attention', 'blocked',
]

/** 这些状态才算「这一轮做完了」：任务与结果页的「合并到主分支」入口只看这一个状态。 */
export const MERGE_DONE_STATES = ['completed', 'succeeded', 'ok', 'passed']

// 后端 summary() 那段多行原始摘要（任务 id / 仓库 path / Worktree path / 分支 / SHA /
// 内容指纹 / 修复轮次 / 验收 @ sha）对老板没有意义：看得见的那一行用字段现算，原文进「技术细节」。
const RAW_SUMMARY_PATTERN = /(任务|目标|状态|仓库|Worktree|分支|代码版本|内容指纹|修复轮次|验收)[:：]/

/** 是不是后端那段多行原始摘要（不是的话就是执行者自己写的一句话，可以照常显示）。 */
export function supIsRawTaskSummary(text?: string | null): boolean {
  const raw = (text || '').trim()
  if (!raw) return false
  if (!raw.includes('\n')) return false
  return RAW_SUMMARY_PATTERN.test(raw)
}

/** 执行者自己写的结论（不是原始摘要时）——一句话，原样给老板看。 */
export function taskResultNote(taskDetail: SupervisorTaskDetail | null, task: SupervisorTask): string {
  const raw = (taskDetail?.summary || task.metadata?.result_summary || '').trim()
  if (!raw || supIsRawTaskSummary(raw)) return ''
  const firstLine = raw.split('\n').map(line => line.trim()).find(line => line.length > 0) || ''
  return firstLine.length > 200 ? `${firstLine.slice(0, 200)}…` : firstLine
}

export function isAttentionTask(task: SupervisorTask): boolean {
  const key = (task.state || '').trim().toLowerCase()
  if (key === 'cancelled') return false
  return (
    ['failed', 'blocked', 'waiting_user', 'waiting_for_user', 'waiting_for_human', 'needs_attention', 'interrupted'].includes(key)
    || Boolean(task.error && String(task.error).trim())
  )
}

/** 监督者在仓库里还没勾选自动检查时，任务会停在 needs_validation。 */
export function taskNeedsValidationSetup(
  task: SupervisorTask | null | undefined,
  detail?: SupervisorTaskDetail | null,
): boolean {
  if (!task) return false
  const stage = (detail?.stage ?? task.stage ?? '').trim().toLowerCase()
  if (stage === 'needs_validation') return true
  const state = (task.state || '').trim().toLowerCase()
  if (!['waiting_user', 'waiting_for_user', 'waiting_for_human'].includes(state)) return false
  const validationStatus = String(detail?.metadata?.validation_status ?? task.metadata?.validation_status ?? '').trim().toLowerCase()
  return validationStatus === 'needs_validation'
}

export function isTaskInWorktreeContext(
  task: SupervisorTask,
  repo: SupervisorRepo,
  worktree: SupervisorWorktree,
): boolean {
  const raw = task as SupervisorTask & { repo_id?: string; worktree_id?: string }
  const taskWtId = raw.worktree_id || task.metadata?.worktree_id
  const taskRepoId = raw.repo_id || task.metadata?.repo_id
  if (taskWtId && taskWtId !== worktree.id) return false
  if (taskRepoId && taskRepoId !== repo.id) return false
  const taskWtPath = task.worktree_path || (typeof task.metadata?.worktree_path === 'string' ? task.metadata.worktree_path : '')
  if (taskWtPath && worktree.path && taskWtPath !== worktree.path) return false
  const taskRepoPath = task.repo_path || (typeof task.metadata?.repo_path === 'string' ? task.metadata.repo_path : '')
  if (taskRepoPath && repo.path && taskRepoPath !== repo.path && (!worktree.path || taskRepoPath !== worktree.path)) {
    return false
  }
  return true
}

/** Drop anything that is not a plain object so downstream field access never throws. */
export function onlyObjects<T>(items: T[] | undefined | null): T[] {
  return (Array.isArray(items) ? items : []).filter((item): item is T => Boolean(item) && typeof item === 'object')
}

export type NormalizedChangedFile = { path: string; status: string }

/**
 * metadata.changed_files arrives in two shapes from the supervisor backend: the live git
 * path (supervisor_service._enrich_task_dict) returns a list of plain strings such as
 * "calc.py", while other payloads carry {path|file|name, status} objects. Normalize both to
 * {path, status} so ChangedFileList never receives a bare string, and drop any entry that
 * has no usable path. Pure + exported so it can be unit-tested.
 */
export function normalizeChangedFiles(raw: unknown): NormalizedChangedFile[] {
  if (!Array.isArray(raw)) return []
  const out: NormalizedChangedFile[] = []
  for (const entry of raw) {
    if (typeof entry === 'string') {
      const path = entry.trim()
      if (path) out.push({ path, status: 'M' })
      continue
    }
    if (entry && typeof entry === 'object') {
      const obj = entry as { path?: unknown; file?: unknown; name?: unknown; status?: unknown }
      const rawPath = obj.path ?? obj.file ?? obj.name
      const path = typeof rawPath === 'string' ? rawPath.trim() : ''
      if (path) {
        const status = typeof obj.status === 'string' && obj.status.trim() ? obj.status : 'M'
        out.push({ path, status })
      }
    }
  }
  return out
}
