import { supStateLabel } from '../labels'
import { isRoundTaskTerminal } from './roundStep'
import { formatGoalTime, goalDecisionLabel, roundPromptSummary } from './text'
import type { Iteration } from './types'

export function GoalIterationRow({
  iteration,
  expanded,
  goalRunning,
  onToggleExpand,
  onOpenTask,
}: {
  iteration: Iteration
  expanded: boolean
  goalRunning: boolean
  onToggleExpand: () => void
  onOpenTask: (taskId: string) => void
}) {
  const taskState = iteration.task_state || iteration.task_final_state
  const prompt = iteration.prompt.trim()
  const summary = roundPromptSummary(prompt)
  // 只显示任务状态；「继续下一轮 / 已达成 / 需要你决定 / 放弃」只在真的有结论时出现。
  // 任务已经结束但结论还没写出来时，才提示「正在判断下一步…」。
  const decision = (iteration.decision || '').trim()
  const deciding = !decision && goalRunning && isRoundTaskTerminal(taskState)
  return (
    <li className="sup-goal-iteration">
      <div className="sup-goal-iteration-head">
        <strong className="sup-goal-iteration-n">第 {iteration.n} 轮</strong>
        <span className="sup-goal-iteration-task-state">{taskState ? supStateLabel(taskState) : '未开始'}</span>
        {decision ? (
          <span className="sup-goal-iteration-decision">{goalDecisionLabel(decision)}</span>
        ) : deciding ? (
          <span className="sup-goal-iteration-decision sup-goal-iteration-decision--pending">正在判断下一步…</span>
        ) : null}
      </div>
      <div className={`sup-goal-iteration-prompt ${expanded ? 'is-expanded' : ''}`}>
        <p>{expanded ? prompt || '这一轮没有留下指令记录。' : summary || '这一轮没有留下指令记录。'}</p>
        {!expanded && (
          <button type="button" className="sup-goal-expand-button" onClick={onToggleExpand}>
            展开全部
          </button>
        )}
      </div>
      {iteration.decision_reason.trim() && (
        <p className="sup-goal-iteration-reason">判断：{iteration.decision_reason.trim()}</p>
      )}
      <div className="sup-goal-iteration-foot">
        <span className="sup-goal-iteration-time">
          {formatGoalTime(iteration.started_at)}{iteration.finished_at ? ` → ${formatGoalTime(iteration.finished_at)}` : ''}
        </span>
        {iteration.task_id && (
          <button type="button" className="sup-goal-link-button" onClick={() => onOpenTask(iteration.task_id)}>
            查看这一轮的任务
          </button>
        )}
      </div>
    </li>
  )
}
