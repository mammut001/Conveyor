import { useCallback, useEffect, useMemo, useState } from 'react'
import { readDispatchDraft, writeDispatchDraft } from '../components/supDrafts'
import type { WorktreeDraft } from './types'

export function useDispatchDrafts(contextKey: string) {
  const [draftsByContext, setDraftsByContext] = useState<Record<string, WorktreeDraft>>({})

  const currentDraft: WorktreeDraft = useMemo(() => {
    if (!contextKey) return { goal: '', acceptanceCriteria: '' }
    return draftsByContext[contextKey] || { goal: '', acceptanceCriteria: '' }
  }, [contextKey, draftsByContext])

  // N25: restore the dispatch draft (goal + 验收标准) for this worktree once, when the owner
  // lands on it, so a reload does not lose what was typed. In-memory entries always win.
  useEffect(() => {
    if (!contextKey || draftsByContext[contextKey]) return
    const stored = readDispatchDraft(contextKey)
    if (!stored.goal && !stored.criteria) return
    setDraftsByContext(prev => (prev[contextKey]
      ? prev
      : { ...prev, [contextKey]: { goal: stored.goal, acceptanceCriteria: stored.criteria } }))
  }, [contextKey, draftsByContext])

  // N25: every change is saved as a draft (an empty one is dropped), so a successful
  // 开始执行 — which clears the draft — clears the stored copy too.
  useEffect(() => {
    if (!contextKey || !draftsByContext[contextKey]) return
    writeDispatchDraft(contextKey, { goal: currentDraft.goal, criteria: currentDraft.acceptanceCriteria })
  }, [contextKey, currentDraft, draftsByContext])

  const updateCurrentDraft = useCallback((patch: Partial<WorktreeDraft>) => {
    if (!contextKey) return
    setDraftsByContext(prev => ({
      ...prev,
      [contextKey]: {
        ...(prev[contextKey] || { goal: '', acceptanceCriteria: '' }),
        ...patch,
      },
    }))
  }, [contextKey])

  return { draftsByContext, setDraftsByContext, currentDraft, updateCurrentDraft }
}
