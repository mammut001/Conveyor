import type { FormEvent, RefObject } from 'react'
import type { ApiCall } from '../http/request'
import { handoffNotice } from '../components/taskDraftHandoff'
import { SupervisorRoleBar } from './RoleBar'
import type {
  PendingDispatch,
  RoleOverrideEntry,
  RoleOverrides,
  SupervisorCapabilities,
  SupervisorRepo,
  SupervisorRoleKey,
  SupervisorWorkersData,
  SupervisorWorktree,
  WorktreeDraft,
} from './types'

export function DispatchCard({
  currentDraft,
  narrowViewport,
  handleCreateAndDispatch,
  goalInputRef,
  dispatchBusy,
  updateCurrentDraft,
  capabilities,
  effectiveRoles,
  handleRoleChange,
  onOpenWorkers,
  apiCall,
  workersData,
  unavailableRoleReasons,
  dispatchError,
  dispatchErrorCode,
  currentPending,
  selectedRepo,
  selectedWorktree,
  isLockedWorktree,
}: {
  currentDraft: WorktreeDraft
  narrowViewport: boolean
  handleCreateAndDispatch: (event: FormEvent) => void | Promise<void>
  goalInputRef: RefObject<HTMLTextAreaElement | null>
  dispatchBusy: boolean
  updateCurrentDraft: (patch: Partial<WorktreeDraft>) => void
  capabilities: SupervisorCapabilities | null
  effectiveRoles: RoleOverrides
  handleRoleChange: (role: SupervisorRoleKey, patch: Partial<RoleOverrideEntry>) => void
  onOpenWorkers?: () => void
  apiCall: ApiCall
  workersData?: SupervisorWorkersData
  unavailableRoleReasons: string[]
  dispatchError: string
  dispatchErrorCode: string
  currentPending: PendingDispatch | null
  selectedRepo: SupervisorRepo
  selectedWorktree: SupervisorWorktree
  isLockedWorktree: boolean
}) {
  return (
    <section className="sup-card sup-dispatch-card" aria-label="任务目标与派发">
      <div className="sup-card-head">
        <h4>当前任务目标</h4>
        <span className="sup-card-hint">普通对话不会自动派发，确认目标后点击「开始执行」</span>
      </div>

      {currentDraft.fromSuggestion && (
        <div className="sup-suggestion-notice" role="status">
          {handoffNotice(currentDraft.handoffMode, narrowViewport)}
        </div>
      )}

      {/* N25: while a draft exists the owner can see it is kept on this device. */}
      {(currentDraft.goal.trim() || currentDraft.acceptanceCriteria.trim()) && (
        <p className="sup-draft-hint" role="status">草稿已自动保存，刷新页面也不会丢；点「开始执行」后清除。</p>
      )}

      <form className="composer sup-goal-composer" onSubmit={e => void handleCreateAndDispatch(e)}>
        <label htmlFor="sup-goal-textarea" className="sr-only">任务目标</label>
        <textarea
          id="sup-goal-textarea"
          ref={goalInputRef}
          aria-label="任务目标"
          placeholder="输入要在这个工作目录完成的目标（例如：为项目页补充仓库搜索与错误提示）…"
          rows={3}
          value={currentDraft.goal}
          disabled={dispatchBusy}
          onChange={e => updateCurrentDraft({ goal: e.target.value })}
        />

        <div className="sup-criteria-row">
          <label htmlFor="sup-criteria-input">验收标准（可选）</label>
          <input
            id="sup-criteria-input"
            aria-label="验收标准"
            type="text"
            placeholder="例如：测试通过，不改后端接口"
            value={currentDraft.acceptanceCriteria}
            disabled={dispatchBusy}
            onChange={e => updateCurrentDraft({ acceptanceCriteria: e.target.value })}
          />
        </div>

        <SupervisorRoleBar
          capabilities={capabilities}
          effectiveRoles={effectiveRoles}
          onChangeRole={handleRoleChange}
          onOpenWorkers={onOpenWorkers}
          disabled={dispatchBusy}
          apiCall={apiCall}
          workersData={workersData}
        />

        {unavailableRoleReasons.length > 0 && (
          <div className="sup-banner sup-banner--error" role="alert">
            <strong>角色执行器不可用</strong>
            <span>{unavailableRoleReasons.join('；')}</span>
          </div>
        )}

        {dispatchError && (
          <div className="sup-banner sup-banner--error" role="alert">
            <strong>派发未完成</strong>
            <span>{dispatchError}</span>
            {dispatchErrorCode === 'executor_check_failed' && onOpenWorkers && (
              <button type="button" className="sup-role-guidance-link" onClick={onOpenWorkers}>
                去执行者页面测试
              </button>
            )}
            {currentPending && (
              <small>已保留请求标识（{currentPending.taskId ? `任务 ${currentPending.taskId}` : `请求 ${currentPending.requestId.slice(0, 8)}`}），重试不会重复创建任务。</small>
            )}
          </div>
        )}

        <div className="sup-dispatch-footer">
          <span className="sup-dispatch-context-tag">
            在这里改：<code>{selectedRepo.name}</code> / <code>{selectedWorktree.branch}</code>
          </span>
          <button
            type="submit"
            className="send-button primary"
            disabled={
              !currentDraft.goal.trim()
              || dispatchBusy
              || isLockedWorktree
              || unavailableRoleReasons.length > 0
            }
          >
            {dispatchBusy
              ? '正在派发…'
              : currentPending
                ? '重试派发'
                : '开始执行'}
          </button>
        </div>
      </form>
    </section>
  )
}
