import { useMemo, type RefObject } from 'react'
import { SupervisorDiffView, type SupervisorDiffState } from '../components/SupervisorDiff'
import { RETRY_LOCKED_NOTE } from '../components/taskDraftHandoff'
import { goalRoundTaskTitle } from '../taskText'
import { supFriendlyTaskError, supStageLabel, supStateLabel } from './labels'
import { SupervisorTaskExecutors } from './TaskDetails'
import { isTerminalTaskState, taskNeedsValidationSetup, taskResultNote } from './taskState'
import type { SupervisorTask, SupervisorTaskDetail } from './types'

function focusAutoChecksCard(): void {
  const el = document.getElementById('sup-auto-checks')
  if (!(el instanceof HTMLDetailsElement)) return
  el.open = true
  el.scrollIntoView({ behavior: 'smooth', block: 'nearest' })
}

export function SelectedTaskCard({
  taskCardRef,
  selectedTask,
  selectedTaskDetail,
  cancelBusyTaskId,
  handleCancelTask,
  dispatchBusy,
  unavailableRoleReasons,
  handleContinueWaitingTask,
  isLockedWorktree,
  handleRetryPreparation,
  retryPrepNote,
  changesReady,
  taskDiff,
}: {
  taskCardRef: RefObject<HTMLElement | null>
  selectedTask: SupervisorTask
  selectedTaskDetail: SupervisorTaskDetail | null
  cancelBusyTaskId: string
  handleCancelTask: (task: SupervisorTask) => void | Promise<void>
  dispatchBusy: boolean
  unavailableRoleReasons: string[]
  handleContinueWaitingTask: () => void | Promise<void>
  isLockedWorktree: boolean
  handleRetryPreparation: () => void
  retryPrepNote: string
  changesReady: boolean
  taskDiff: SupervisorDiffState
}) {
  const diffFileCount = taskDiff.status === 'ready'
    ? (taskDiff.data.files?.length || 0) + (taskDiff.data.untracked?.length || 0)
    : 0

  // 任务卡片上那一行短总结：状态 + 修了几轮 + 验收 + 改了几个文件（原始摘要进「技术细节」）。
  const taskSummary = useMemo(() => {
    if (!selectedTask) return null
    const acceptance = selectedTaskDetail?.acceptance
    const verdict = acceptance?.passed === true
      ? '验收通过'
      : acceptance?.passed === false
        ? '验收未通过'
        : '验收未验证'
    const parts = [supStateLabel(selectedTask.state)]
    if (typeof selectedTask.repair_round === 'number') {
      parts.push(selectedTask.repair_round > 0 ? `自动修了 ${selectedTask.repair_round} 轮` : '没有自动修复')
    }
    parts.push(verdict)
    parts.push(diffFileCount > 0 ? `改了 ${diffFileCount} 个文件` : '没有改动文件')
    const note = taskResultNote(selectedTaskDetail, selectedTask)
    return { line: parts.join(' · '), note }
  }, [diffFileCount, selectedTask, selectedTaskDetail])

  return (
    <section ref={taskCardRef} className="sup-card sup-active-task-card" aria-label="当前任务进度与结果">
      <div className="sup-active-task-header">
        <div className="sup-active-task-title">
          <span className={`status-badge ${selectedTask.state}`}>
            <i />
            {supStateLabel(selectedTask.state)}
          </span>
          <h4>{goalRoundTaskTitle(selectedTask.goal) || selectedTask.goal}</h4>
        </div>
        {!isTerminalTaskState(selectedTask.state) && (
          <button
            type="button"
            className="shell-button shell-button--danger"
            disabled={cancelBusyTaskId === selectedTask.id}
            onClick={() => void handleCancelTask(selectedTask)}
          >
            {cancelBusyTaskId === selectedTask.id ? '正在请求取消…' : '取消任务'}
          </button>
        )}
      </div>

      <div className="sup-task-progress-strip">
        <div className="sup-progress-pill">
          <span>当前阶段</span>
          <strong>{supStageLabel(selectedTask.stage, selectedTask.state)}</strong>
        </div>
        {typeof selectedTask.repair_round === 'number' && typeof selectedTask.max_repair_rounds === 'number' && selectedTask.max_repair_rounds > 0 && (
          <div className="sup-progress-pill">
            <span>自动修复轮次</span>
            <strong>{selectedTask.repair_round} / {selectedTask.max_repair_rounds}</strong>
          </div>
        )}
        <div className="sup-progress-pill">
          <span>任务编号</span>
          <code>{selectedTask.id}</code>
        </div>
      </div>

      <SupervisorTaskExecutors
        executions={selectedTaskDetail?.executions || []}
        roles={selectedTaskDetail?.metadata?.roles ?? selectedTask.metadata?.roles}
      />

      {taskNeedsValidationSetup(selectedTask, selectedTaskDetail) && (
        <div className="sup-banner sup-banner--warning" role="status">
          <div className="sup-banner-text">
            <strong>代码已改完，还缺自动验收</strong>
            <span>
              先展开「自动检查」勾选并保存，再点「继续跑验收」重新派发这一轮（同一任务，不会新建）。
            </span>
          </div>
          <div className="sup-banner-actions">
            <button type="button" className="shell-button" onClick={focusAutoChecksCard}>
              去配置自动检查
            </button>
            <button
              type="button"
              className="shell-button primary"
              disabled={dispatchBusy || unavailableRoleReasons.length > 0}
              onClick={() => void handleContinueWaitingTask()}
            >
              {dispatchBusy ? '正在派发…' : '继续跑验收'}
            </button>
          </div>
        </div>
      )}

      {selectedTask.error && (
        selectedTask.state === 'cancelled' ? (
          <div className="sup-banner sup-banner--info" role="status">
            <span>这一轮被停止了，已经做好的改动保留在工作目录里。</span>
            <details className="sup-task-raw-error">
              <summary>技术详情</summary>
              <pre>{selectedTask.error}</pre>
            </details>
          </div>
        ) : (
          <div className="sup-banner sup-banner--error" role="alert">
            <strong>受阻原因</strong>
            <span>{supFriendlyTaskError(selectedTask.error)}</span>
            <details className="sup-task-raw-error">
              <summary>技术详情</summary>
              <pre>{selectedTask.error}</pre>
            </details>
          </div>
        )
      )}

      {(selectedTask.state === 'failed' || selectedTask.state === 'error') && (
        <div className="sup-retry-prep">
          <button
            type="button"
            className="shell-button"
            disabled={isLockedWorktree}
            onClick={handleRetryPreparation}
          >
            重新准备
          </button>
          <p className="sup-draft-hint" role="status">
            {isLockedWorktree ? RETRY_LOCKED_NOTE : (retryPrepNote || '用原来的目标和验收标准重新填入草稿，不会自动开始执行。')}
          </p>
        </div>
      )}

      {changesReady && taskSummary && (
        <div className="sup-task-summary">
          <h5>这一轮的结果</h5>
          <p>{taskSummary.line}</p>
          {taskSummary.note && <p className="sup-task-summary-note">{taskSummary.note}</p>}
        </div>
      )}

      {selectedTaskDetail?.acceptance && (
        <div className="sup-acceptance-box">
          <h5>
            验收结果：
            <strong>
              {selectedTaskDetail.acceptance.passed === true
                ? '已通过'
                : selectedTaskDetail.acceptance.passed === false
                  ? '未通过'
                  : supStateLabel(selectedTaskDetail.acceptance.status)}
            </strong>
          </h5>
          {selectedTaskDetail.acceptance.summary && <p>{selectedTaskDetail.acceptance.summary}</p>}
        </div>
      )}

      {changesReady && (
        <section className="sup-task-changes" aria-label="改动">
          <div className="sup-card-head">
            <h4>改动</h4>
            <span className="sup-card-hint">改了哪些文件、每一行变成了什么</span>
          </div>
          <SupervisorDiffView diffState={taskDiff} />
        </section>
      )}

      <p className="sup-separation-note">
        状态边界：任务完成 ≠ PR 已合并 ≠ 已部署上线。需要部署时请切换至「部署」标签页操作。
      </p>
    </section>
  )
}
