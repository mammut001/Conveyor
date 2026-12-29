import { useCallback, useMemo, useRef, useState } from 'react'
import { goalRoundKey, goalRoundTaskTitle, parseGoalRoundTask } from '../taskText'
import { activityTimestamp, formatShortTime } from './format'
import { supFriendlyTaskError, supStageLabel, supStateLabel } from './labels'
import { isAttentionTask } from './taskState'
import type { SupervisorTask } from './types'

export function SupervisorRunHistory({
  worktreeId,
  tasks,
  selectedTaskId,
  onSelectTask,
}: {
  worktreeId: string
  tasks: SupervisorTask[]
  selectedTaskId: string
  onSelectTask: (taskId: string) => void
}) {
  const [expanded, setExpanded] = useState(false)
  const lastWorktreeRef = useRef(worktreeId)
  const seenAlertKeysRef = useRef<Set<string>>(new Set())

  // 失败之后同一个工作目录里又有任务完成了：老板已经往前走了，这条失败不再算「需处理」。
  const isSettledByLaterSuccess = useCallback((task: SupervisorTask) => {
    const taskTime = activityTimestamp(task.updated_at || task.created_at)
    if (taskTime === 0) return false
    return tasks.some(t => {
      const state = (t.state || '').trim().toLowerCase()
      if (state !== 'completed' && state !== 'succeeded') return false
      const tTime = activityTimestamp(t.updated_at || t.created_at)
      return tTime > taskTime
    })
  }, [tasks])

  // 目标循环里「前面某一轮失败、后面还有轮次」是正常过程：这些失败不算「需处理」。
  const latestRoundByGoal = useMemo(() => {
    const rounds = new Map<string, number>()
    for (const task of tasks) {
      const info = parseGoalRoundTask(task.goal)
      if (!info) continue
      const key = goalRoundKey(info)
      const seen = rounds.get(key) || 0
      if (info.round > seen) rounds.set(key, info.round)
    }
    return rounds
  }, [tasks])
  const isSupersededRound = useCallback((task: SupervisorTask) => {
    const info = parseGoalRoundTask(task.goal)
    if (!info) return false
    const latest = latestRoundByGoal.get(goalRoundKey(info))
    return typeof latest === 'number' && latest > info.round
  }, [latestRoundByGoal])

  const isAttentionTaskFinal = useCallback((t: SupervisorTask) =>
    isAttentionTask(t) && !isSupersededRound(t) && !isSettledByLaterSuccess(t)
  , [isSupersededRound, isSettledByLaterSuccess])

  const attentionKeys = useMemo(
    () =>
      tasks
        // Auto-expand keeps the old rule for superseded goal rounds; only settled failures stop expanding it.
        .filter(t => isAttentionTask(t) && !isSettledByLaterSuccess(t))
        .map(t => `${worktreeId}:${t.id}:${(t.state || '').trim().toLowerCase()}:${(t.error || '').trim()}`),
    [tasks, worktreeId, isSettledByLaterSuccess],
  )
  const attentionCount = tasks.filter(t => isAttentionTaskFinal(t)).length

  if (lastWorktreeRef.current !== worktreeId) {
    lastWorktreeRef.current = worktreeId
    const hasUnseen = attentionKeys.some(k => !seenAlertKeysRef.current.has(k))
    if (hasUnseen) {
      for (const k of attentionKeys) seenAlertKeysRef.current.add(k)
      if (!expanded) setExpanded(true)
    } else if (expanded) {
      setExpanded(false)
    }
  } else {
    const hasUnseen = attentionKeys.some(k => !seenAlertKeysRef.current.has(k))
    if (hasUnseen) {
      for (const k of attentionKeys) seenAlertKeysRef.current.add(k)
      if (!expanded) setExpanded(true)
    }
  }

  const latestTask = tasks[0]

  return (
    <section className={`sup-run-history ${expanded ? 'is-expanded' : 'is-collapsed'}`} aria-label="运行记录">
      <button
        type="button"
        className="sup-run-history-bar"
        aria-expanded={expanded}
        onClick={() => setExpanded(prev => !prev)}
      >
        <span className="sup-run-history-chevron" aria-hidden="true">{expanded ? '▾' : '▸'}</span>
        <strong>运行记录 · {tasks.length} 条</strong>
        {latestTask && (
          <span className="sup-run-history-latest">
            最近：{supStateLabel(latestTask.state)}
          </span>
        )}
        {attentionCount > 0 ? (
          <span className="sup-run-history-alert">{attentionCount} 条需处理或失败</span>
        ) : (
          <span className="sup-run-history-hint">失败或等待确认时自动展开</span>
        )}
      </button>

      {expanded && (
        <div className="sup-run-history-list" role="group" aria-label="当前工作目录运行记录列表">
          {tasks.length === 0 ? (
            <p className="sup-muted-note">这个工作目录还没有任务运行记录。</p>
          ) : (
            tasks.map(task => {
              const isSelected = task.id === selectedTaskId
              const attention = isAttentionTask(task)
              return (
                <div
                  key={task.id}
                  className={`sup-run-row ${isSelected ? 'selected' : ''} ${attention ? 'is-attention' : ''}`}
                >
                  <button
                    type="button"
                    className="sup-run-row-button"
                    aria-pressed={isSelected}
                    onClick={() => onSelectTask(task.id)}
                  >
                    <div className="sup-run-row-main">
                      <strong>{goalRoundTaskTitle(task.goal) || task.goal || task.id}</strong>
                      <span className={`status-badge ${task.state}`}>
                        <i />
                        {supStateLabel(task.state)}
                      </span>
                    </div>
                    <div className="sup-run-row-meta">
                      <span>阶段：{supStageLabel(task.stage, task.state)}</span>
                      {typeof task.repair_round === 'number' && typeof task.max_repair_rounds === 'number' && task.max_repair_rounds > 0 && (
                        <span>修复轮次：{task.repair_round}/{task.max_repair_rounds}</span>
                      )}
                      <span>{formatShortTime(task.updated_at || task.created_at)}</span>
                      <code>{task.id}</code>
                    </div>
                  </button>
                  {task.error && (
                    (task.state || '').trim().toLowerCase() === 'cancelled' ? (
                      <div className="sup-run-row-note">
                        <span>这一轮被停止了，改动保留在工作目录里。</span>
                        <details className="sup-run-row-raw-error">
                          <summary>技术详情</summary>
                          <pre>{task.error}</pre>
                        </details>
                      </div>
                    ) : (
                      <div className="sup-run-row-error">
                        <span>{supFriendlyTaskError(task.error)}</span>
                        <details className="sup-run-row-raw-error">
                          <summary>技术详情</summary>
                          <pre>{task.error}</pre>
                        </details>
                      </div>
                    )
                  )}
                </div>
              )
            })
          )}
        </div>
      )}
    </section>
  )
}
