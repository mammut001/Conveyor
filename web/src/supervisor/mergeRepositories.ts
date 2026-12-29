import type { SupervisorRepo } from './types'

// Reuse the previous repo object when nothing in it changed, so a list refresh
// does not give the selected worktree a new identity and restart its task load.
export function mergeRepositories(prev: SupervisorRepo[], next: SupervisorRepo[]): SupervisorRepo[] {
  const merged = next.map(repo => {
    const previous = prev.find(item => item.id === repo.id)
    if (previous && JSON.stringify(previous) === JSON.stringify(repo)) return previous
    return repo
  })
  if (merged.length === prev.length && merged.every((repo, index) => repo === prev[index])) return prev
  return merged
}
