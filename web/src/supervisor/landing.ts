import type { Goal } from './goals/types'
import { activityTimestamp } from './format'
import type { SupervisorRepo, SupervisorTask } from './types'

/**
 * 没有保存的上下文（或保存的那个仓库 / 工作目录已经不在）时，老板应该落在
 * 「最近还在忙」的地方：先按目标和任务最近的 updated_at 挑一个受托管的工作目录，
 * 一点活动都没有就按工作目录自己的创建时间，最后才退回列表里的第一个仓库。
 */
export function pickMostRecentContext(
  repos: SupervisorRepo[],
  goals: Goal[],
  tasks: SupervisorTask[],
): { repoId: string; worktreeId: string } {
  const activity = new Map<string, number>()
  const bump = (repoId: string, worktreeId: string, at?: string | null) => {
    if (!repoId || !worktreeId) return
    const key = `${repoId}:${worktreeId}`
    const ms = activityTimestamp(at)
    if (ms > (activity.get(key) || 0)) activity.set(key, ms)
  }
  for (const goal of goals || []) {
    bump(goal.repo_id || '', goal.worktree_id || '', goal.updated_at || goal.created_at)
  }
  for (const task of tasks || []) {
    const meta = task.metadata || {}
    bump(meta.repo_id || '', meta.worktree_id || '', task.updated_at || task.created_at)
  }

  let busiest: { repoId: string; worktreeId: string; at: number; locked: boolean } | null = null
  let newest: { repoId: string; worktreeId: string; at: number; locked: boolean } | null = null
  // 时间戳相同时，没锁定的工作目录赢（和旧实现「优先选没锁定的」保持一致）。
  const better = (
    current: { at: number; locked: boolean } | null,
    candidate: { at: number; locked: boolean },
  ) => !current || candidate.at > current.at || (candidate.at === current.at && current.locked && !candidate.locked)
  for (const repo of repos) {
    if (repo.archived_at) continue
    for (const wt of repo.worktrees || []) {
      // 主分支和未托管目录都只读，不能作为「接着干活」的落点。
      if (wt.is_main || !wt.managed) continue
      const at = activity.get(`${repo.id}:${wt.id}`) || 0
      if (at > 0) {
        const busy = { repoId: repo.id, worktreeId: wt.id, at, locked: Boolean(wt.locked) }
        if (better(busiest, busy)) busiest = busy
      }
      const fresh = {
        repoId: repo.id,
        worktreeId: wt.id,
        at: activityTimestamp(wt.created_at),
        locked: Boolean(wt.locked),
      }
      if (better(newest, fresh)) newest = fresh
    }
  }
  if (busiest) return { repoId: busiest.repoId, worktreeId: busiest.worktreeId }
  if (newest) return { repoId: newest.repoId, worktreeId: newest.worktreeId }
  const firstActive = repos.find(r => !r.archived_at)
  return { repoId: firstActive?.id || '', worktreeId: '' }
}

// Choose sensible initial repo/worktree when repositories arrive
export function reconcileSelection(
  repos: SupervisorRepo[],
  currentRepoId: string,
  currentWtId: string,
  activity?: { goals: Goal[]; tasks: SupervisorTask[] },
) {
  if (!repos.length) return { repoId: '', worktreeId: '' }
  const repo = repos.find(r => r.id === currentRepoId)
  if (repo) {
    const matchedWt = (repo.worktrees || []).find(w => w.id === currentWtId)
    // 保存的上下文还有效：老板上次选的地方仍然赢，别乱跳。
    if (matchedWt) return { repoId: repo.id, worktreeId: matchedWt.id }
  }
  // 没有保存的上下文，或保存的那个已经不在：落到最近还在忙的受托管工作目录。
  if (activity) {
    const recent = pickMostRecentContext(repos, activity.goals, activity.tasks)
    if (recent.worktreeId) return recent
  }
  const fallbackRepo = repo || repos[0]
  const wts = fallbackRepo.worktrees || []
  // Prefer a managed unlocked worktree first, else first worktree
  const preferred = wts.find(w => w.managed && !w.is_main && !w.locked)
    || wts.find(w => w.managed && !w.is_main)
    || wts[0]
  return { repoId: fallbackRepo.id, worktreeId: preferred?.id || '' }
}
