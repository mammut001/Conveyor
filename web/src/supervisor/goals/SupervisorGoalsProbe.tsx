import { useEffect } from 'react'
import type { ApiCall } from '../../http/request'
import type { SupervisorRepo, SupervisorWorktree } from '../types'
import { isActiveGoalState } from './text'
import type { Goal } from './types'

// Renders nothing. Lets the workspace learn whether the selected worktree has a running /
// waiting goal (so 目标 can become the default sub-tab) without mounting the full UI.
export function SupervisorGoalsProbe({
  apiCall,
  repo,
  worktree,
  onActiveGoalChange,
}: {
  apiCall: ApiCall
  repo: SupervisorRepo
  worktree: SupervisorWorktree
  onActiveGoalChange: (hasActiveGoal: boolean) => void
}) {
  useEffect(() => {
    let cancelled = false
    void (async () => {
      try {
        const res = await apiCall<{ goals?: Goal[] }>('/api/supervisor/goals')
        if (cancelled) return
        const all = Array.isArray(res.goals) ? res.goals : []
        const hasActive = all.some(
          g => g.repo_id === repo.id && g.worktree_id === worktree.id && isActiveGoalState(g.state),
        )
        onActiveGoalChange(hasActive)
      } catch {
        if (!cancelled) onActiveGoalChange(false)
      }
    })()
    return () => {
      cancelled = true
    }
  }, [apiCall, onActiveGoalChange, repo.id, worktree.id])
  return null
}
