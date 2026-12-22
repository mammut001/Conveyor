import type { SupervisorWorktree } from './types'

/** ISO 时间戳 → 毫秒；读不到（或老服务器不带这个字段）就当 0。 */
export function activityTimestamp(value?: string | null): number {
  if (!value) return 0
  const ms = Date.parse(value)
  return Number.isNaN(ms) ? 0 : ms
}

export function shortSha(sha?: string | null): string {
  if (!sha) return ''
  return sha.trim().slice(0, 7)
}

/** 文件夹丢了：分支和上面的提交都还在，恢复之后就能继续（老服务器不带这些字段时按在位处理）。 */
export function isMissingWorktree(wt: SupervisorWorktree): boolean {
  return Boolean(wt.missing || (wt.state || '') === 'missing')
}

/** 文件夹丢了的统一说法：分支还在，改动就还在。 */
export const MISSING_WORKTREE_NOTE = '文件夹丢了，改动还在分支'

export function formatShortTime(value?: string | null): string {
  if (!value) return '—'
  const date = new Date(value)
  if (Number.isNaN(date.valueOf())) return value
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${date.getMonth() + 1}月${date.getDate()}日 ${pad(date.getHours())}:${pad(date.getMinutes())}`
}

export function worktreeBadgeInfo(wt: SupervisorWorktree): { label: string; tone: 'readonly' | 'locked' | 'ready' | 'missing' } {
  if (wt.is_main) return { label: '主分支（只看）', tone: 'readonly' }
  if (isMissingWorktree(wt)) return { label: '文件夹丢了', tone: 'missing' }
  if (!wt.managed) return { label: '未托管（只看）', tone: 'readonly' }
  const activeState = (wt.active_task_state || '').trim().toLowerCase()
  if (activeState === 'waiting_user' || activeState === 'waiting_for_user' || activeState === 'waiting_for_human') {
    return { label: '等待确认', tone: 'ready' }
  }
  if (wt.locked || wt.active_task_id) return { label: '执行中 · 已锁定', tone: 'locked' }
  return { label: '可以开始', tone: 'ready' }
}
