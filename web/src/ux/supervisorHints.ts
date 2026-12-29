export type SupervisorGoalHint = {
  id?: string
  repo_id?: string
  repo_name?: string
  state?: string
  updated_at?: string
  created_at?: string
}
export type SupervisorRepoHint = {
  id?: string
  name?: string
  archived_at?: string | null
  updated_at?: string
  created_at?: string
}

export function recentProjectName(repos: SupervisorRepoHint[], goals: SupervisorGoalHint[]): string {
  const resolveName = (repoId?: string, fallbackName?: string): string => {
    if (repoId) {
      const matched = repos.find(r => r.id === repoId)
      if (matched?.name?.trim()) return matched.name.trim()
    }
    return (fallbackName || '').trim()
  }
  const running = goals.find(goal => goal?.state === 'running')
  if (running) {
    const name = resolveName(running.repo_id, running.repo_name)
    if (name) return name
  }
  try {
    const raw = localStorage.getItem('conveyor-supervisor-context-v1')
    if (raw) {
      const parsed = JSON.parse(raw) as { repoId?: string }
      const name = resolveName(parsed?.repoId)
      if (name) return name
    }
  } catch {
    // ignore storage unavailability
  }
  for (const goal of goals) {
    const name = resolveName(goal?.repo_id, goal?.repo_name)
    if (name) return name
  }
  if (repos.length > 0) {
    const sorted = [...repos].sort((a, b) => {
      const at = a.updated_at || a.created_at || ''
      const bt = b.updated_at || b.created_at || ''
      return bt.localeCompare(at)
    })
    return (sorted[0]?.name || '').trim()
  }
  return ''
}
