import { type FormEvent, useCallback, useEffect, useState } from 'react'
import { goalChineseError } from './text'
import type { Goal, GoalDetail } from './types'

/** 「再试几轮」：表单字段 + 提交。换一个目标看的时候全部还原。 */
export function useGoalExtend({
  apiCall,
  shownGoal,
  contextKey,
  readOnly,
  setDetail,
  pinGoal,
  setFormRequested,
  refresh,
}: {
  apiCall: <T>(path: string, init?: RequestInit) => Promise<T>
  shownGoal: Goal | null
  contextKey: string
  readOnly: boolean
  setDetail: (detail: GoalDetail) => void
  pinGoal: (goalId: string) => void
  setFormRequested: (requested: boolean) => void
  refresh: () => Promise<void>
}) {
  const shownGoalId = shownGoal?.id || ''
  const [extendOpen, setExtendOpen] = useState(false)
  const [extendRounds, setExtendRounds] = useState('3')
  const [extendMessage, setExtendMessage] = useState('')
  const [extending, setExtending] = useState(false)
  const [extendError, setExtendError] = useState('')
  useEffect(() => {
    setExtendOpen(false)
    setExtendRounds('3')
    setExtendMessage('')
    setExtendError('')
  }, [shownGoalId, contextKey])
  const handleExtend = useCallback(
    async (event: FormEvent) => {
      event.preventDefault()
      if (!shownGoal || extending || readOnly) return
      const parsedRounds = Number.parseInt(extendRounds, 10)
      const rounds = Number.isFinite(parsedRounds) ? Math.min(10, Math.max(1, parsedRounds)) : 3
      const message = extendMessage.trim()
      setExtending(true)
      setExtendError('')
      try {
        const res = await apiCall<GoalDetail>(
          `/api/supervisor/goals/${encodeURIComponent(shownGoal.id)}/extend`,
          {
            method: 'POST',
            body: JSON.stringify({
              rounds,
              ...(message ? { message } : {}),
            }),
          },
        )
        setDetail(res)
        pinGoal('')
        setFormRequested(false)
        setExtendOpen(false)
        setExtendRounds('3')
        setExtendMessage('')
        await refresh()
      } catch (err) {
        setExtendError(goalChineseError(err))
      } finally {
        setExtending(false)
      }
    },
    [apiCall, extendMessage, extendRounds, extending, pinGoal, readOnly, refresh, shownGoal],
  )
  return {
    extendOpen, setExtendOpen, extendRounds, setExtendRounds, extendMessage, setExtendMessage,
    extending, extendError, setExtendError, handleExtend,
  }
}

export type GoalExtend = ReturnType<typeof useGoalExtend>
