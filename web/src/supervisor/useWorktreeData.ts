import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import type { Dispatch, RefObject, SetStateAction } from 'react'
import type { ApiCall } from '../http/request'
import { loadPendingDispatch } from './storage'
import {
  isTaskInWorktreeContext,
  taskStateLocksWorktree,
} from './taskState'
import type {
  PendingDispatch,
  SupervisorDeployment,
  SupervisorRepo,
  SupervisorTask,
  SupervisorTaskDetail,
  SupervisorWorktree,
  WorktreeDataSnapshot,
} from './types'

export function useWorktreeData({
  apiCall,
  token,
  active,
  selectedRepo,
  selectedWorktree,
  contextKey,
  contextGenRef,
  contextAbortRef,
  refreshRepositories,
  setPendingByContext,
}: {
  apiCall: ApiCall
  token: string
  active: boolean
  selectedRepo: SupervisorRepo | null
  selectedWorktree: SupervisorWorktree | null
  contextKey: string
  contextGenRef: RefObject<number>
  contextAbortRef: RefObject<AbortController | null>
  refreshRepositories: () => Promise<void>
  setPendingByContext: Dispatch<SetStateAction<Record<string, PendingDispatch | null>>>
}) {
  // Per-context isolated data snapshots
  const [dataByContext, setDataByContext] = useState<Record<string, WorktreeDataSnapshot>>({})

  const pollInFlightRef = useRef(false)

  const activeContextKeyRef = useRef(contextKey)
  activeContextKeyRef.current = contextKey
  const dataByContextRef = useRef(dataByContext)
  dataByContextRef.current = dataByContext

  // Load tasks, task detail, and deployments for the active (repoId, worktreeId) context with race protection
  const loadContextData = useCallback(async (repo: SupervisorRepo, worktree: SupervisorWorktree, isPoll = false) => {
    if (!token) return
    if (isPoll && pollInFlightRef.current) return
    const targetKey = `${repo.id}:${worktree.id}`
    // A start or cancel finishing on another worktree must not abort the load of the one the
    // owner is looking at: its own result would be dropped below anyway.
    if (!isPoll && activeContextKeyRef.current !== targetKey) return
    const gen = isPoll ? contextGenRef.current : ++contextGenRef.current
    if (!isPoll) {
      contextAbortRef.current?.abort()
    }
    const controller = new AbortController()
    if (!isPoll) contextAbortRef.current = controller
    if (isPoll) pollInFlightRef.current = true

    try {
      const query = `repo_id=${encodeURIComponent(repo.id)}&worktree_id=${encodeURIComponent(worktree.id)}`
      const taskRes = await apiCall<{ tasks: SupervisorTask[]; count?: number }>(
        `/api/supervisor/tasks?${query}`,
        { signal: controller.signal },
      )
      if (controller.signal.aborted || gen !== contextGenRef.current || activeContextKeyRef.current !== targetKey) return

      const rawTasks = Array.isArray(taskRes.tasks) ? taskRes.tasks : []
      // Ensure client-side context isolation even if a backend ignores query filters
      const scopedTasks = rawTasks.filter(t => isTaskInWorktreeContext(t, repo, worktree))

      const defaultTaskId =
        (worktree.active_task_id && scopedTasks.some(t => t.id === worktree.active_task_id) ? worktree.active_task_id : '')
        || scopedTasks[0]?.id
        || ''

      const existingBefore = dataByContextRef.current[targetKey]
      const keepSelectionBefore = Boolean(
        existingBefore?.userSelected
        && existingBefore.selectedTaskId
        && scopedTasks.some(t => t.id === existingBefore.selectedTaskId),
      )
      const targetTaskId = keepSelectionBefore ? existingBefore!.selectedTaskId : defaultTaskId
      setDataByContext(prev => {
        const existing = prev[targetKey]
        const keepUserSelection = Boolean(
          existing?.userSelected
          && existing.selectedTaskId
          && scopedTasks.some(t => t.id === existing.selectedTaskId),
        )
        const preferredTaskId = keepUserSelection ? existing!.selectedTaskId : defaultTaskId
        return {
          ...prev,
          [targetKey]: {
            tasks: scopedTasks,
            selectedTaskId: preferredTaskId,
            userSelected: keepUserSelection,
            taskDetail: existing?.taskDetail?.id === preferredTaskId ? existing.taskDetail : null,
            deployments: existing?.deployments || [],
            loaded: true,
            error: '',
          },
        }
      })

      const [detailRes, deployRes] = await Promise.allSettled([
        targetTaskId
          ? apiCall<SupervisorTaskDetail>(`/api/supervisor/tasks/${encodeURIComponent(targetTaskId)}`, { signal: controller.signal })
          : Promise.resolve(null),
        apiCall<{ deployments: SupervisorDeployment[] }>(
          `/api/supervisor/deployments${targetTaskId ? `?task_id=${encodeURIComponent(targetTaskId)}` : ''}`,
          { signal: controller.signal },
        ),
      ])

      if (controller.signal.aborted || gen !== contextGenRef.current || activeContextKeyRef.current !== targetKey) return

      setDataByContext(prev => {
        const current = prev[targetKey]
        if (!current || current.selectedTaskId !== targetTaskId) return prev
        return {
          ...prev,
          [targetKey]: {
            ...current,
            taskDetail: detailRes.status === 'fulfilled' && detailRes.value ? detailRes.value : current.taskDetail,
            deployments: deployRes.status === 'fulfilled' && Array.isArray(deployRes.value.deployments)
              ? deployRes.value.deployments
              : current.deployments,
          },
        }
      })

      // Sidebar worktree badges come from GET /repositories; unlock state can lag until poll refresh.
      if (isPoll && (worktree.locked || worktree.active_task_id)) {
        const hasLockingTask = scopedTasks.some(t => taskStateLocksWorktree(t.state))
        if (!hasLockingTask) {
          void refreshRepositories()
        }
      }
    } catch (err) {
      if (controller.signal.aborted || gen !== contextGenRef.current || activeContextKeyRef.current !== targetKey) return
      const msg = err instanceof Error ? err.message : '读取工作目录任务失败'
      setDataByContext(prev => ({
        ...prev,
        [targetKey]: {
          tasks: prev[targetKey]?.tasks || [],
          selectedTaskId: prev[targetKey]?.selectedTaskId || '',
          userSelected: prev[targetKey]?.userSelected,
          taskDetail: prev[targetKey]?.taskDetail || null,
          deployments: prev[targetKey]?.deployments || [],
          loaded: true,
          error: msg,
        },
      }))
    } finally {
      if (isPoll) pollInFlightRef.current = false
    }
  }, [apiCall, refreshRepositories, token])

  useEffect(() => {
    if (!active || !selectedRepo || !selectedWorktree) return
    const key = `${selectedRepo.id}:${selectedWorktree.id}`
    setPendingByContext(prev => (key in prev ? prev : { ...prev, [key]: loadPendingDispatch(key) }))
    void loadContextData(selectedRepo, selectedWorktree, false)
    return () => {
      contextAbortRef.current?.abort()
    }
  }, [active, loadContextData, selectedRepo, selectedWorktree])

  // Clean background polling while Code workspace is visible
  useEffect(() => {
    if (!active || !selectedRepo || !selectedWorktree) return
    const timer = window.setInterval(() => {
      if (document.visibilityState !== 'visible') return
      void loadContextData(selectedRepo, selectedWorktree, true)
    }, 4_000)
    return () => window.clearInterval(timer)
  }, [active, loadContextData, selectedRepo, selectedWorktree])

  const currentSnapshot: WorktreeDataSnapshot = useMemo(() => {
    if (!contextKey) {
      return { tasks: [], selectedTaskId: '', taskDetail: null, deployments: [], loaded: false, error: '' }
    }
    return dataByContext[contextKey] || {
      tasks: [],
      selectedTaskId: '',
      taskDetail: null,
      deployments: [],
      loaded: false,
      error: '',
    }
  }, [contextKey, dataByContext])

  const selectedTask = useMemo(() => {
    const tasks = currentSnapshot.tasks
    return tasks.find(t => t.id === currentSnapshot.selectedTaskId) || tasks[0] || null
  }, [currentSnapshot.selectedTaskId, currentSnapshot.tasks])

  const selectedTaskDetail = useMemo(() => {
    if (!selectedTask) return null
    return currentSnapshot.taskDetail?.id === selectedTask.id ? currentSnapshot.taskDetail : null
  }, [currentSnapshot.taskDetail, selectedTask])

  const handleSelectTask = useCallback(async (taskId: string) => {
    if (!contextKey || !selectedRepo || !selectedWorktree) return
    const targetKey = contextKey
    setDataByContext(prev => ({
      ...prev,
      [targetKey]: {
        ...(prev[targetKey] || { tasks: [], deployments: [], loaded: true, error: '', taskDetail: null }),
        selectedTaskId: taskId,
        userSelected: true,
      },
    }))
    try {
      const [detail, deployRes] = await Promise.all([
        apiCall<SupervisorTaskDetail>(`/api/supervisor/tasks/${encodeURIComponent(taskId)}`),
        apiCall<{ deployments: SupervisorDeployment[] }>(`/api/supervisor/deployments?task_id=${encodeURIComponent(taskId)}`).catch(() => ({ deployments: [] })),
      ])
      if (activeContextKeyRef.current !== targetKey) return
      setDataByContext(prev => {
        const cur = prev[targetKey]
        if (!cur || cur.selectedTaskId !== taskId) return prev
        return {
          ...prev,
          [targetKey]: {
            ...cur,
            taskDetail: detail,
            deployments: Array.isArray(deployRes.deployments) ? deployRes.deployments : cur.deployments,
          },
        }
      })
    } catch {
      // Keep summary row selected even if detail fetch fails
    }
  }, [apiCall, contextKey, selectedRepo, selectedWorktree])

  return {
    setDataByContext,
    loadContextData,
    currentSnapshot,
    selectedTask,
    selectedTaskDetail,
    handleSelectTask,
  }
}
