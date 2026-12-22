import { useEffect, useRef, useState } from 'react'
import { isActiveGoalState } from './text'
import type { Goal } from './types'

const COUNTDOWN_TICK_MS = 30000

/** 还剩多少秒：以服务器给的剩余时间为锚，本地往下走；没有截止时间时返回 null。 */
export function useGoalCountdown(shownGoal: Goal | null, visible: boolean): number | null {
  const [countdownNowMs, setCountdownNowMs] = useState(() => Date.now())
  const countdownAnchorRef = useRef<{ key: string; baseSeconds: number; anchoredAtMs: number } | null>(null)
  const shownServerRemaining = shownGoal?.remaining_seconds ?? null
  useEffect(() => {
    if (!shownGoal?.id || shownServerRemaining == null) {
      countdownAnchorRef.current = null
      return
    }
    const nowMs = Date.now()
    const key = `${shownGoal.id}:${shownGoal.updated_at}:${shownServerRemaining}`
    if (countdownAnchorRef.current?.key !== key) {
      countdownAnchorRef.current = { key, baseSeconds: shownServerRemaining, anchoredAtMs: nowMs }
      setCountdownNowMs(nowMs)
    }
  }, [shownGoal?.id, shownGoal?.updated_at, shownServerRemaining])

  // 本地每 30 秒刷新一次倒计时文本，不额外发网络请求。
  useEffect(() => {
    if (!visible || !shownGoal?.deadline_at || !isActiveGoalState(shownGoal.state) || shownServerRemaining == null) {
      return
    }
    const timer = window.setInterval(() => {
      setCountdownNowMs(Date.now())
    }, COUNTDOWN_TICK_MS)
    return () => window.clearInterval(timer)
  }, [visible, shownGoal?.deadline_at, shownGoal?.state, shownServerRemaining])

  const countdownAnchor = countdownAnchorRef.current
  return (
    shownServerRemaining == null
      ? null
      : countdownAnchor && countdownAnchor.key.startsWith(`${shownGoal?.id || ''}:`)
        ? Math.max(
            0,
            countdownAnchor.baseSeconds - Math.floor(Math.max(0, countdownNowMs - countdownAnchor.anchoredAtMs) / 1000),
          )
        : shownServerRemaining
  )
}
