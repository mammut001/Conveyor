import { useState } from 'react'
import GoalChip from './GoalChip'
import { formatGoalTime, goalDisplayTitle } from './text'
import type { Goal } from './types'

/** 「以前的目标」。没有历史时也保持挂载，这样展开状态和以前一样一直留着。 */
export default function GoalHistory({
  goals,
  pinnedGoalId,
  onSelect,
}: {
  goals: Goal[]
  pinnedGoalId: string
  onSelect: (goalId: string) => void
}) {
  const [historyOpen, setHistoryOpen] = useState(false)
  if (goals.length === 0) return null
  return (
      <section className={`sup-run-history sup-goal-history ${historyOpen ? 'is-expanded' : 'is-collapsed'}`} aria-label="以前的目标">
        <button
          type="button"
          className="sup-run-history-bar"
          aria-expanded={historyOpen}
          onClick={() => setHistoryOpen(prev => !prev)}
        >
          <span className="sup-run-history-chevron" aria-hidden="true">{historyOpen ? '▾' : '▸'}</span>
          <strong>以前的目标 · {goals.length} 个</strong>
          <span className="sup-run-history-hint">点开可以回看每一轮</span>
        </button>
        {historyOpen && (
          <div className="sup-goal-history-list" role="group" aria-label="以前的目标列表">
            {goals.map(goal => (
              <button
                key={goal.id}
                type="button"
                className={`sup-goal-history-row ${pinnedGoalId === goal.id ? 'selected' : ''}`}
                onClick={() => onSelect(goal.id)}
              >
                <div className="sup-goal-history-row-main">
                  <GoalChip state={goal.state} />
                  <strong>{goalDisplayTitle(goal)}</strong>
                </div>
                <span className="sup-goal-history-row-meta">
                  第 {goal.iterations_used ?? '—'} / {goal.max_iterations} 轮 · {formatGoalTime(goal.updated_at || goal.created_at)}
                </span>
              </button>
            ))}
          </div>
        )}
      </section>
  )
}
