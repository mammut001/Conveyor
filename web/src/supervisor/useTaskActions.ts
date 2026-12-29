import { useCallback, useState } from 'react'
import type { Dispatch, FormEvent, SetStateAction } from 'react'
import type { ApiCall } from '../http/request'
import {
  computeFingerprint,
  generateRequestId,
  loadPendingDispatch,
  savePendingDispatch,
} from './storage'
import type {
  PendingDispatch,
  RoleOverrides,
  SupervisorCapabilities,
  SupervisorDeployment,
  SupervisorRepo,
  SupervisorRoleKey,
  SupervisorTask,
  SupervisorWorktree,
  WorktreeDataSnapshot,
  WorktreeDraft,
} from './types'

function useScopedState<T>(contextKey: string, initial: T) {
  const [byContext, setByContext] = useState<Record<string, T>>({})
  const value = contextKey ? (byContext[contextKey] ?? initial) : initial
  const setValue = useCallback((next: T) => {
    if (!contextKey) return
    setByContext(prev => ({ ...prev, [contextKey]: next }))
  }, [contextKey])
  return [value, setValue] as const
}

function buildRolesPayload(effectiveRoles: RoleOverrides) {
  const rolesPayload: Record<SupervisorRoleKey, { executor: string; model?: string }> = {
    analyst: {
      executor: effectiveRoles.analyst.executor,
      ...(effectiveRoles.analyst.model.trim() ? { model: effectiveRoles.analyst.model.trim() } : {}),
    },
    implementer: {
      executor: effectiveRoles.implementer.executor,
      ...(effectiveRoles.implementer.model.trim() ? { model: effectiveRoles.implementer.model.trim() } : {}),
    },
    reviewer: {
      executor: effectiveRoles.reviewer.executor,
      ...(effectiveRoles.reviewer.model.trim() ? { model: effectiveRoles.reviewer.model.trim() } : {}),
    },
  }
  return rolesPayload
}

export function useTaskActions({
  apiCall,
  contextKey,
  selectedRepo,
  selectedWorktree,
  currentDraft,
  updateCurrentDraft,
  effectiveRoles,
  unavailableRoleReasons,
  isReadOnlyWorktree,
  isMissingWorktreeSelected,
  isLockedWorktree,
  pendingByContext,
  setPendingByContext,
  setDataByContext,
  loadContextData,
  refreshRepositories,
  selectedTask,
  capabilities,
  setRetryPrepNote,
}: {
  apiCall: ApiCall
  contextKey: string
  selectedRepo: SupervisorRepo | null
  selectedWorktree: SupervisorWorktree | null
  currentDraft: WorktreeDraft
  updateCurrentDraft: (patch: Partial<WorktreeDraft>) => void
  effectiveRoles: RoleOverrides
  unavailableRoleReasons: string[]
  isReadOnlyWorktree: boolean
  isMissingWorktreeSelected: boolean
  isLockedWorktree: boolean
  pendingByContext: Record<string, PendingDispatch | null>
  setPendingByContext: Dispatch<SetStateAction<Record<string, PendingDispatch | null>>>
  setDataByContext: Dispatch<SetStateAction<Record<string, WorktreeDataSnapshot>>>
  loadContextData: (repo: SupervisorRepo, worktree: SupervisorWorktree, isPoll?: boolean) => Promise<void>
  refreshRepositories: (options?: { fresh?: boolean }) => Promise<void>
  selectedTask: SupervisorTask | null
  capabilities: SupervisorCapabilities | null
  setRetryPrepNote: Dispatch<SetStateAction<string>>
}) {
  // 派发 / 部署的进行中与失败都记在发起请求的那个工作目录上：切到别的目录看不到它的
  // 错误和「正在派发」，切回来还在。
  const [dispatchBusy, setDispatchBusy] = useScopedState(contextKey, false)
  const [dispatchError, setDispatchError] = useScopedState(contextKey, '')
  // When the executor itself fails its pre-flight check the start is rejected with this code;
  // the error area then offers a shortcut to the 执行者 page instead of a bare sentence.
  const [dispatchErrorCode, setDispatchErrorCode] = useScopedState(contextKey, '')
  const [cancelBusyTaskId, setCancelBusyTaskId] = useScopedState(contextKey, '')
  const [deployBusy, setDeployBusy] = useScopedState(contextKey, false)
  const [deployError, setDeployError] = useScopedState(contextKey, '')

  const currentPending = contextKey ? (pendingByContext[contextKey] || null) : null

  const handleCreateAndDispatch = useCallback(async (event: FormEvent) => {
    event.preventDefault()
    if (!selectedRepo || !selectedWorktree || !contextKey || dispatchBusy) return
    const goal = currentDraft.goal.trim()
    if (!goal || isReadOnlyWorktree || isMissingWorktreeSelected || isLockedWorktree || unavailableRoleReasons.length > 0) return

    const criteria = currentDraft.acceptanceCriteria.trim()
    const sessionId = currentDraft.preparedSessionId || selectedWorktree.chat_session_id || undefined
    const rolesPayload = buildRolesPayload(effectiveRoles)

    const fp = computeFingerprint({
      repoId: selectedRepo.id,
      worktreeId: selectedWorktree.id,
      goal,
      criteria,
      roles: rolesPayload,
    })

    const existingPending = pendingByContext[contextKey] || loadPendingDispatch(contextKey)
    let pending: PendingDispatch
    if (existingPending && existingPending.fingerprint === fp) {
      pending = { ...existingPending }
    } else {
      pending = { fingerprint: fp, requestId: generateRequestId() }
    }
    savePendingDispatch(contextKey, pending)
    setPendingByContext(prev => ({ ...prev, [contextKey]: pending }))

    setDispatchBusy(true)
    setDispatchError('')
    setDispatchErrorCode('')
    try {
      let taskId = pending.taskId
      if (!taskId) {
        const created = await apiCall<SupervisorTask>('/api/supervisor/tasks', {
          json: {
            goal,
            repo_id: selectedRepo.id,
            worktree_id: selectedWorktree.id,
            ...(criteria ? { acceptance_criteria: criteria } : {}),
            ...(sessionId ? { session_id: sessionId } : {}),
            request_id: pending.requestId,
          },
        })
        // The request id makes a second press safe: it finds the task that is already there.
        if (!created) throw new Error('服务器的回复没有传完，请再点一次「重试派发」。')
        taskId = created.id
        pending = { ...pending, taskId }
        savePendingDispatch(contextKey, pending)
        setPendingByContext(prev => ({ ...prev, [contextKey]: pending }))
      }

      const dispatched = await apiCall<SupervisorTask>(
        `/api/supervisor/tasks/${encodeURIComponent(taskId)}/dispatch`,
        {
          json: {
            ...(criteria ? { acceptance_criteria: criteria } : {}),
            roles: rolesPayload,
          },
        },
      )

      // Clear pending record & goal draft on successful dispatch
      savePendingDispatch(contextKey, null)
      setPendingByContext(prev => ({ ...prev, [contextKey]: null }))
      updateCurrentDraft({ goal: '', acceptanceCriteria: '', fromSuggestion: false, preparedSessionId: undefined, handoffMode: undefined })
      setRetryPrepNote('')

      setDataByContext(prev => {
        const cur = prev[contextKey]
        // Without the reply, the list that is read again below shows the newest task, which is this
        // one. The owner's pick of an older task must not stand in its way.
        if (!dispatched) return cur ? { ...prev, [contextKey]: { ...cur, userSelected: false } } : prev
        const prevTasks = cur?.tasks || []
        const updatedTasks = [dispatched, ...prevTasks.filter(t => t.id !== dispatched.id)]
        return {
          ...prev,
          [contextKey]: {
            tasks: updatedTasks,
            selectedTaskId: dispatched.id,
            taskDetail: dispatched,
            deployments: cur?.deployments || [],
            loaded: true,
            error: '',
          },
        }
      })

      void loadContextData(selectedRepo, selectedWorktree, false)
      // The sidebar badge reads GET /repositories: without this, worktree A keeps saying 可以开始
      // after its task started and the owner switched away.
      void refreshRepositories({ fresh: true })
    } catch (err) {
      const code = (err as { code?: string } | null)?.code || ''
      setDispatchErrorCode(code === 'executor_check_failed' ? code : '')
      setDispatchError(err instanceof Error ? err.message : '任务派发失败，请点击重试')
    } finally {
      setDispatchBusy(false)
    }
  }, [
    apiCall,
    contextKey,
    currentDraft.acceptanceCriteria,
    currentDraft.goal,
    currentDraft.preparedSessionId,
    dispatchBusy,
    effectiveRoles,
    isLockedWorktree,
    isMissingWorktreeSelected,
    isReadOnlyWorktree,
    loadContextData,
    pendingByContext,
    refreshRepositories,
    selectedRepo,
    selectedWorktree,
    unavailableRoleReasons.length,
    updateCurrentDraft,
  ])

  const handleCancelTask = useCallback(async (task: SupervisorTask) => {
    if (!contextKey || cancelBusyTaskId) return
    setCancelBusyTaskId(task.id)
    setDispatchError('')
    setDispatchErrorCode('')
    try {
      // Show backend-returned actual state (e.g. cancelling or cancelled), NEVER optimistic done
      const updated = await apiCall<SupervisorTask>(
        `/api/supervisor/tasks/${encodeURIComponent(task.id)}/cancel`,
        {
          json: { reason: '用户手动请求取消任务' },
        },
      )
      // Without the reply, the next poll shows it.
      if (updated) setDataByContext(prev => {
        const cur = prev[contextKey]
        if (!cur) return prev
        return {
          ...prev,
          [contextKey]: {
            ...cur,
            tasks: cur.tasks.map(t => (t.id === updated.id ? { ...t, ...updated } : t)),
            taskDetail: cur.taskDetail?.id === updated.id ? { ...cur.taskDetail, ...updated } : cur.taskDetail,
          },
        }
      })
      // Unlock the sidebar badge for the worktree the task ran on, even if the owner moved on.
      void refreshRepositories({ fresh: true })
    } catch (err) {
      setDispatchError(err instanceof Error ? err.message : '取消任务请求失败')
    } finally {
      setCancelBusyTaskId('')
    }
  }, [apiCall, cancelBusyTaskId, contextKey, refreshRepositories])

  const handleContinueWaitingTask = useCallback(async () => {
    if (!selectedTask || dispatchBusy || unavailableRoleReasons.length > 0) return
    const st = (selectedTask.state || '').trim().toLowerCase()
    if (st !== 'waiting_user' && st !== 'waiting_for_user' && st !== 'waiting_for_human') return

    const rolesPayload = buildRolesPayload(effectiveRoles)

    setDispatchBusy(true)
    setDispatchError('')
    setDispatchErrorCode('')
    try {
      const criteria = typeof selectedTask.metadata?.acceptance_criteria === 'string'
        ? selectedTask.metadata.acceptance_criteria.trim()
        : ''
      const dispatched = await apiCall<SupervisorTask>(
        `/api/supervisor/tasks/${encodeURIComponent(selectedTask.id)}/dispatch`,
        {
          json: {
            ...(criteria ? { acceptance_criteria: criteria } : {}),
            roles: rolesPayload,
          },
        },
      )
      if (contextKey && dispatched) {
        setDataByContext(prev => {
          const cur = prev[contextKey]
          const prevTasks = cur?.tasks || []
          const updatedTasks = prevTasks.map(t => (t.id === dispatched.id ? { ...t, ...dispatched } : t))
          return {
            ...prev,
            [contextKey]: {
              tasks: updatedTasks,
              selectedTaskId: dispatched.id,
              taskDetail: dispatched,
              deployments: cur?.deployments || [],
              loaded: true,
              error: '',
            },
          }
        })
      }
      if (selectedRepo && selectedWorktree) {
        void loadContextData(selectedRepo, selectedWorktree, false)
        void refreshRepositories({ fresh: true })
      }
    } catch (err) {
      setDispatchError(err instanceof Error ? err.message : '继续验收失败，请稍后再试')
    } finally {
      setDispatchBusy(false)
    }
  }, [
    apiCall,
    contextKey,
    dispatchBusy,
    effectiveRoles,
    loadContextData,
    refreshRepositories,
    selectedRepo,
    selectedTask,
    selectedWorktree,
    unavailableRoleReasons.length,
  ])

  const handleStartDeploy = useCallback(async () => {
    if (!contextKey || !selectedTask || deployBusy) return
    if (!capabilities?.deployment?.configured || !capabilities?.deployment?.can_start) return
    setDeployBusy(true)
    setDeployError('')
    try {
      const created = await apiCall<SupervisorDeployment>('/api/supervisor/deployments', {
        json: { task_id: selectedTask.id },
      })
      // Without the reply, the next poll shows it.
      if (created) setDataByContext(prev => {
        const cur = prev[contextKey]
        if (!cur) return prev
        return {
          ...prev,
          [contextKey]: {
            ...cur,
            deployments: [created, ...cur.deployments.filter(d => d.id !== created.id)],
          },
        }
      })
    } catch (err) {
      setDeployError(err instanceof Error ? err.message : '启动部署失败')
    } finally {
      setDeployBusy(false)
    }
  }, [apiCall, capabilities?.deployment?.can_start, capabilities?.deployment?.configured, contextKey, deployBusy, selectedTask])

  return {
    dispatchBusy,
    dispatchError,
    dispatchErrorCode,
    cancelBusyTaskId,
    deployBusy,
    deployError,
    currentPending,
    handleCreateAndDispatch,
    handleCancelTask,
    handleContinueWaitingTask,
    handleStartDeploy,
  }
}
