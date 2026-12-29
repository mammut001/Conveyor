import { useEffect, useRef, useState } from 'react'
import type { ApiCall } from '../../http/request'
import { goalRoundExecutor, goalRoundStepLabel, isRoundTaskSettled } from './roundStep'
import { goalElapsedLabel } from './text'
import type { GoalRoundTask, Iteration } from './types'

// ---------------------------------------------------------------------------
// 当前这一轮的实时进度：一行白话「在做哪一步 · 谁在做 · 已经多久」。
// 步骤来自任务的 state / stage（GET /api/supervisor/tasks/<id>），读不到详情时
// 只用目标轮询里带的 task_state；已经过去的时间每秒在本地走，不额外发请求。
// ---------------------------------------------------------------------------

/** 当前这一轮的任务详情最多每 5 秒读一次（只在页面看得见时）。 */
const ROUND_TASK_POLL_MS = 5000

function parseTimeMs(value?: string | null): number | null {
  const raw = (value || '').trim()
  if (!raw) return null
  const ms = new Date(raw).getTime()
  return Number.isNaN(ms) ? null : ms
}

function usePageVisible(): boolean {
  const [pageVisible, setPageVisible] = useState(() =>
    typeof document === 'undefined' ? true : document.visibilityState !== 'hidden',
  )
  useEffect(() => {
    const onChange = () => setPageVisible(document.visibilityState !== 'hidden')
    document.addEventListener('visibilitychange', onChange)
    return () => document.removeEventListener('visibilitychange', onChange)
  }, [])
  return pageVisible
}

export default function GoalRoundProgress({
  apiCall,
  iteration,
  visible,
}: {
  apiCall: ApiCall
  iteration: Iteration
  visible: boolean
}) {
  const pageVisible = usePageVisible()
  const active = visible && pageVisible
  const taskId = (iteration.task_id || '').trim()
  const iterationState = (iteration.task_state || '').trim()
  const settled = isRoundTaskSettled(iterationState)
  const [task, setTask] = useState<GoalRoundTask | null>(null)
  const [nowMs, setNowMs] = useState(() => Date.now())
  // 上一次开始读任务详情的时间：页面切走再切回来也保证两次请求至少隔 5 秒。
  const lastFetchRef = useRef(0)

  useEffect(() => {
    setTask(null)
    lastFetchRef.current = 0
  }, [taskId])

  // 任务详情：只在页面看得见、这一轮的任务还在跑时读，最多每 5 秒一次。
  useEffect(() => {
    if (!active || !taskId || settled) return
    let cancelled = false
    let timer: number | undefined
    const run = async () => {
      lastFetchRef.current = Date.now()
      try {
        const res = await apiCall<GoalRoundTask>(`/api/supervisor/tasks/${encodeURIComponent(taskId)}`)
        if (!cancelled && res && (!res.id || res.id === taskId)) setTask(res)
      } catch {
        // 读不到详情就先用目标轮询里的状态，不打扰老板。
      }
      if (!cancelled) timer = window.setTimeout(() => void run(), ROUND_TASK_POLL_MS)
    }
    const wait = Math.max(0, ROUND_TASK_POLL_MS - (Date.now() - lastFetchRef.current))
    timer = window.setTimeout(() => void run(), wait)
    return () => {
      cancelled = true
      window.clearTimeout(timer)
    }
  }, [active, apiCall, taskId, settled])

  // 已经过去的时间每秒在本地走一下，不发请求。
  useEffect(() => {
    if (!active) return
    setNowMs(Date.now())
    const timer = window.setInterval(() => setNowMs(Date.now()), 1000)
    return () => window.clearInterval(timer)
  }, [active])

  const matchedTask = task && (!task.id || task.id === taskId) ? task : null
  const state = iterationState || matchedTask?.state || ''
  // 详情比目标轮询旧的时候，阶段可能已经过时：状态对得上才用它的阶段。
  const stage = matchedTask && (matchedTask.state || '').trim().toLowerCase() === state.toLowerCase()
    ? matchedTask.stage || ''
    : ''
  const step = goalRoundStepLabel(state, stage, matchedTask?.repair_round)
  const executor = settled ? '' : goalRoundExecutor(matchedTask, state, stage)
  const startedMs = parseTimeMs(iteration.started_at) ?? parseTimeMs(matchedTask?.started_at)
  const elapsed = startedMs === null ? '' : goalElapsedLabel((nowMs - startedMs) / 1000)

  return (
    <p className="sup-goal-live">
      <span className="sup-goal-live-dot" aria-hidden="true" />
      <span className="sup-goal-live-step">{step}</span>
      {executor && <span className="sup-goal-live-executor">{executor} 在做</span>}
      {elapsed && <span className="sup-goal-live-elapsed">{elapsed}</span>}
    </p>
  )
}
