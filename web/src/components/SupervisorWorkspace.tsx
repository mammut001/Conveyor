import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import type { Dispatch, SetStateAction } from 'react'
import { type TaskSuggestion } from './ChatPanel'
import {
  RETRY_LOCKED_NOTE,
  RETRY_MISSING_NOTE,
  RETRY_READY_NOTE,
  applyTaskSuggestion,
  prepareRetryDraft,
} from './taskDraftHandoff'
import SupervisorChecks from './SupervisorChecks'
import ProjectNotesCard from './ProjectNotes'
import SupervisorGoals, { SupervisorGoalsProbe, type Goal } from './SupervisorGoals'
import SupervisorMerge from './SupervisorMerge'
import { useSupervisorDiff } from './SupervisorDiff'
import { useMediaQuery } from '../ux/shellNav'
// Only the project page uses these styles: ship them with its lazy chunk.
import '../ux/supervisor.css'

import { ContextBar } from '../supervisor/ContextBar'
import { SupervisorDeployView } from '../supervisor/DeployView'
import { DiscussionPane } from '../supervisor/DiscussionPane'
import { DispatchCard } from '../supervisor/DispatchCard'
import {
  isMissingWorktree,
  worktreeBadgeInfo,
} from '../supervisor/format'
import { reconcileSelection } from '../supervisor/landing'
import { mergeRepositories } from '../supervisor/mergeRepositories'
import { ProjectIntro } from '../supervisor/ProjectIntro'
import { SupervisorRepoSidebar } from '../supervisor/RepoSidebar'
import { SupervisorRunHistory } from '../supervisor/RunHistory'
import { SelectedTaskCard } from '../supervisor/SelectedTaskCard'
import {
  loadSavedContext,
  saveContext,
} from '../supervisor/storage'
import { SupervisorTechnicalDetails } from '../supervisor/TaskDetails'
import {
  DIFF_VISIBLE_STATES,
  MERGE_DONE_STATES,
  WORKTREE_INFLIGHT_TASK_STATES,
} from '../supervisor/taskState'
import type {
  PendingDispatch,
  SupervisorCapabilities,
  SupervisorNavigationRequest,
  SupervisorRepo,
  SupervisorTask,
  SupervisorWorkersData,
} from '../supervisor/types'
import { useDispatchDrafts } from '../supervisor/useDispatchDrafts'
import { useRepositoryActions } from '../supervisor/useRepositoryActions'
import { useSupervisorApi } from '../supervisor/useSupervisorApi'
import { useEffectiveRoles } from '../supervisor/useEffectiveRoles'
import { useTaskActions } from '../supervisor/useTaskActions'
import { useWorktreeData } from '../supervisor/useWorktreeData'
import { SupervisorMissingWorktreeCard, SupervisorReadOnlyWorktreeCard } from '../supervisor/WorktreeCards'

export type {
  SupervisorWorkersData,
  SupervisorExecutorModel,
  SupervisorExecutorInfo,
  SupervisorRoleConfig,
  SupervisorRoleKey,
  SupervisorCapabilities,
  SupervisorWorktree,
  SupervisorRepo,
  SupervisorTask,
  SupervisorHandoff,
  SupervisorExecution,
  SupervisorAcceptance,
  SupervisorTaskDetail,
  DeploymentStageKey,
  SupervisorDeploymentStage,
  SupervisorDeployment,
  RoleOverrideEntry,
  RoleOverrides,
  SupervisorNavigationRequest,
} from '../supervisor/types'
export type { NormalizedChangedFile } from '../supervisor/taskState'

export function SupervisorWorkspace({
  token,
  active,
  coordinatorFallbackName,
  onOpenWorkers,
  workersData,
  navigationRequest,
  onNavigationHandled,
  openedRepoRef,
  onRepositoriesChange,
}: {
  token: string
  active: boolean
  coordinatorFallbackName?: string
  onOpenWorkers?: () => void
  /** Live workers payload from App.tsx (no new poll): the Pi/pool role badges read Pi's last 测试. */
  workersData?: SupervisorWorkersData
  navigationRequest?: SupervisorNavigationRequest | null
  onNavigationHandled?: (nonce: number) => void
  /** Optional ref held above the lazy-loaded workspace so an opened archived repo survives remounts. */
  openedRepoRef?: { current: string }
  onRepositoriesChange?: (repos: SupervisorRepo[]) => void
}) {
  const narrowViewport = useMediaQuery('(max-width: 900px)')
  const [capabilities, setCapabilities] = useState<SupervisorCapabilities | null>(null)
  const [capabilitiesError, setCapabilitiesError] = useState('')
  const [repositories, setRepositories] = useState<SupervisorRepo[]>([])
  const [reposError, setReposError] = useState('')
  const [initialLoading, setInitialLoading] = useState(true)

  const savedContext = useMemo(() => loadSavedContext(), [])
  const [selectedRepoId, setSelectedRepoId] = useState(savedContext.repoId)
  // Repo the owner opened through a navigation request (chat card) this session; an archived one stays selected.
  // Use the caller's ref when provided so it outlives remounts when leaving and returning to 项目.
  const localNavOpenedRepoIdRef = useRef('')
  const navOpenedRepoIdRef = openedRepoRef ?? localNavOpenedRepoIdRef
  const [selectedWorktreeId, setSelectedWorktreeId] = useState(savedContext.worktreeId)

  const userPickedContextRef = useRef(false)
  const selectedWorktreeIdRef = useRef(selectedWorktreeId)
  useEffect(() => {
    selectedWorktreeIdRef.current = selectedWorktreeId
  }, [selectedWorktreeId])

  const [expandedRepos, setExpandedRepos] = useState<Record<string, boolean>>({})
  const [searchQuery, setSearchQuery] = useState('')
  const [subTab, setSubTab] = useState<'goals' | 'workspace' | 'chat' | 'deploy'>('workspace')
  // The 目标 tab becomes the default once the selected worktree has a running / waiting goal;
  // any explicit tab click wins from then on (reset when the worktree context changes).
  const subTabTouchedRef = useRef(false)
  // 选中的工作目录上有没有正在跑的目标：合并入口在目标跑着的时候要藏起来。
  const [hasActiveGoalInWorktree, setHasActiveGoalInWorktree] = useState(false)
  // 讨论里点「设为目标」带去「目标」页的草稿（目标页填进输入框后就清掉）。
  const [goalDraft, setGoalDraft] = useState<string | null>(null)
  // 「查看改动」跳转带来的请求（目标页处理完后清掉）。
  const [navGoalId, setNavGoalId] = useState<string | null>(null)
  const [navShowChanges, setNavShowChanges] = useState(false)
  // 目标在跑、老板又不在「目标」页时，隔一会儿重新问一次，好让「设为目标」在目标结束后重新能点。
  const [goalProbeTick, setGoalProbeTick] = useState(0)
  // 任务卡片上「合并到主分支…」：点开才读合并预览（默认收起）。
  const [mergeOpen, setMergeOpen] = useState(false)
  const [mobileRepoDrawerOpen, setMobileRepoDrawerOpen] = useState(false)

  const [openCreateForRepoId, setOpenCreateForRepoId] = useState('')
  const [retryPrepNote, setRetryPrepNote] = useState('')

  const [pendingByContext, setPendingByContext] = useState<Record<string, PendingDispatch | null>>({})

  const contextGenRef = useRef(0)
  const contextAbortRef = useRef<AbortController | null>(null)
  // Monotonic version for repository list reads and local merges, so stale responses are dropped.
  const repoListVersionRef = useRef(0)
  const repoRefreshInFlightRef = useRef<{ version: number; promise: Promise<void> } | null>(null)
  const updateRepositories: Dispatch<SetStateAction<SupervisorRepo[]>> = useCallback(updater => {
    repoListVersionRef.current += 1
    setRepositories(updater)
  }, [])
  const goalInputRef = useRef<HTMLTextAreaElement>(null)
  // 「查看这一轮的任务」切回任务页后，把这一轮的任务卡片滚进可视区，
  // 免得老板一落地正对着上面的派发表单。
  const taskCardRef = useRef<HTMLElement>(null)
  const pendingTaskScrollRef = useRef(false)

  const selectedRepo = useMemo(
    () => repositories.find(r => r.id === selectedRepoId) || null,
    [repositories, selectedRepoId],
  )
  const selectedWorktree = useMemo(
    () => (selectedRepo?.worktrees || []).find(wt => wt.id === selectedWorktreeId) || null,
    [selectedRepo, selectedWorktreeId],
  )
  const contextKey = selectedRepo && selectedWorktree ? `${selectedRepo.id}:${selectedWorktree.id}` : ''

  const apiCall = useSupervisorApi(token)

  // 「最近还在忙」的快照：目标和任务各自的 updated_at，用来挑初始落点（读不到就按没有算）。
  const loadActivitySnapshot = useCallback(async (repos: SupervisorRepo[]) => {
    if (!repos.length) return { goals: [] as Goal[], tasks: [] as SupervisorTask[] }
    const [goalsRes, tasksRes] = await Promise.allSettled([
      apiCall<{ goals?: Goal[] }>('/api/supervisor/goals'),
      apiCall<{ tasks?: SupervisorTask[] }>('/api/supervisor/tasks'),
    ])
    const goals = goalsRes.status === 'fulfilled' ? goalsRes.value.goals : undefined
    const tasks = tasksRes.status === 'fulfilled' ? tasksRes.value.tasks : undefined
    return {
      goals: Array.isArray(goals) ? goals : [],
      tasks: Array.isArray(tasks) ? tasks : [],
    }
  }, [apiCall])

  const loadBootstrap = useCallback(async () => {
    userPickedContextRef.current = false
    if (!token) return
    const repoVersion = ++repoListVersionRef.current
    const [capRes, repoRes] = await Promise.allSettled([
      apiCall<SupervisorCapabilities>('/api/supervisor/capabilities'),
      apiCall<{ repositories: SupervisorRepo[] }>('/api/supervisor/repositories?include_archived=1'),
    ])
    if (capRes.status === 'fulfilled') {
      setCapabilities(capRes.value)
      setCapabilitiesError('')
    } else {
      setCapabilitiesError(capRes.reason instanceof Error ? capRes.reason.message : '无法读取项目能力配置')
    }

    if (repoRes.status === 'fulfilled') {
      if (repoVersion === repoListVersionRef.current) {
        const repos = Array.isArray(repoRes.value.repositories) ? repoRes.value.repositories : []
        const activeRepos = repos.filter(r => !r.archived_at)
        setRepositories(prev => mergeRepositories(prev, repos))
        onRepositoriesChange?.(repos)
        setReposError('')
        // 保存的上下文还有效就别动它；失效（或从没保存过）时先读最近的活动，再决定落在哪。
        const savedRepo = activeRepos.find(r => r.id === savedContext.repoId)
        const savedWorktree = savedRepo?.worktrees?.find(w => w.id === savedContext.worktreeId)
        const activity = savedRepo && savedWorktree
          ? undefined
          : await loadActivitySnapshot(activeRepos)
        if (!userPickedContextRef.current) {
          setSelectedRepoId(prevRepoId => {
            // An archived project the owner opened on purpose (e.g. 打开项目 on an old chat card)
            // stays selected and shows the archived note; otherwise only active projects are candidates.
            const candidates = activeRepos.concat(
              repos.filter(r => r.archived_at && r.id === prevRepoId && r.id === navOpenedRepoIdRef.current),
            )
            const next = reconcileSelection(candidates, prevRepoId, selectedWorktreeIdRef.current, activity)
            if (next.worktreeId !== selectedWorktreeIdRef.current) {
              setSelectedWorktreeId(next.worktreeId)
            }
            saveContext(next.repoId, next.worktreeId)
            return next.repoId
          })
        }
      }
    } else if (repoVersion === repoListVersionRef.current) {
      setReposError(repoRes.reason instanceof Error ? repoRes.reason.message : '无法读取仓库列表')
    }
    setInitialLoading(false)
  }, [apiCall, loadActivitySnapshot, savedContext, token])

  // Re-read the repository list so validation_source badges stay honest after a save.
  const refreshRepositories = useCallback((options?: { fresh?: boolean }): Promise<void> => {
    const inFlight = repoRefreshInFlightRef.current
    if (!options?.fresh && inFlight && inFlight.version === repoListVersionRef.current) {
      return inFlight.promise
    }
    const version = ++repoListVersionRef.current
    const promise = (async () => {
      try {
        const repoRes = await apiCall<{ repositories: SupervisorRepo[] }>('/api/supervisor/repositories?include_archived=1')
        if (version !== repoListVersionRef.current) return
        const repos = Array.isArray(repoRes.repositories) ? repoRes.repositories : []
        setRepositories(prev => mergeRepositories(prev, repos))
        onRepositoriesChange?.(repos)
        setReposError('')
      } catch (err) {
        if (version !== repoListVersionRef.current) return
        setReposError(err instanceof Error ? err.message : '无法读取仓库列表')
      } finally {
        if (repoRefreshInFlightRef.current?.version === version) {
          repoRefreshInFlightRef.current = null
        }
      }
    })()
    repoRefreshInFlightRef.current = { version, promise }
    return promise
  }, [apiCall])

  useEffect(() => {
    if (!active) return
    void loadBootstrap()
  }, [active, loadBootstrap])

  const {
    setDataByContext,
    loadContextData,
    currentSnapshot,
    selectedTask,
    selectedTaskDetail,
    handleSelectTask,
  } = useWorktreeData({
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
  })

  const loadBootstrapRef = useRef(loadBootstrap)
  loadBootstrapRef.current = loadBootstrap
  // A failed first load used to retry because the worktree id rebuilt loadBootstrap.
  const bootstrapFailedRef = useRef(false)
  bootstrapFailedRef.current = Boolean(capabilitiesError || reposError)

  const selectWorktreeContext = useCallback((repoId: string, worktreeId: string) => {
    userPickedContextRef.current = true
    contextGenRef.current += 1
    contextAbortRef.current?.abort()
    setRetryPrepNote('')
    setMergeOpen(false)
    setHasActiveGoalInWorktree(false)
    setGoalDraft(null)
    subTabTouchedRef.current = false
    setSubTab('workspace')
    setSelectedRepoId(repoId)
    setSelectedWorktreeId(worktreeId)
    setExpandedRepos(prev => ({ ...prev, [repoId]: true }))
    saveContext(repoId, worktreeId)
    setMobileRepoDrawerOpen(false)
    // Badges come from the list, so a task that started or finished on the worktree we just left
    // is only visible after re-reading it. List only: the task load for the new context stays one.
    void refreshRepositories()
    if (bootstrapFailedRef.current) void loadBootstrapRef.current()
  }, [refreshRepositories])

  const handledNavNonceRef = useRef(0)
  useEffect(() => {
    if (!navigationRequest || navigationRequest.nonce <= handledNavNonceRef.current) return
    if (!navigationRequest.repoId) {
      handledNavNonceRef.current = navigationRequest.nonce
      if (navigationRequest.tab) {
        subTabTouchedRef.current = true
        setSubTab(navigationRequest.tab)
      }
      if (navigationRequest.goalOutcome) {
        setGoalDraft(navigationRequest.goalOutcome)
      }
      if (navigationRequest.goalId) {
        setNavGoalId(navigationRequest.goalId)
        setNavShowChanges(Boolean(navigationRequest.showChanges))
      }
      onNavigationHandled?.(navigationRequest.nonce)
      return
    }
    const repo = repositories.find(r => r.id === navigationRequest.repoId)
    if (!repo) return
    handledNavNonceRef.current = navigationRequest.nonce
    navOpenedRepoIdRef.current = repo.id
    const targetWt = (
      (navigationRequest.worktreeId
        ? (repo.worktrees || []).find(w => w.id === navigationRequest.worktreeId)
        : null)
      || (repo.worktrees || []).find(w => w.managed && !w.is_main)
      || repo.worktrees?.[0]
    )
    if (targetWt) {
      selectWorktreeContext(repo.id, targetWt.id)
    } else {
      setSelectedRepoId(repo.id)
      setSelectedWorktreeId('')
      setExpandedRepos(prev => ({ ...prev, [repo.id]: true }))
      saveContext(repo.id, '')
    }
    if (navigationRequest.tab) {
      subTabTouchedRef.current = true
      setSubTab(navigationRequest.tab)
    }
    if (navigationRequest.goalOutcome) {
      setGoalDraft(navigationRequest.goalOutcome)
    }
    if (navigationRequest.goalId) {
      setNavGoalId(navigationRequest.goalId)
      setNavShowChanges(Boolean(navigationRequest.showChanges))
    }
    onNavigationHandled?.(navigationRequest.nonce)
  }, [navigationRequest, repositories, selectWorktreeContext, onNavigationHandled])

  const toggleRepo = useCallback((repoId: string) => {
    const activeCount = repositories.filter(r => !r.archived_at).length
    setExpandedRepos(prev => {
      const current = prev[repoId] ?? (repoId === selectedRepoId || activeCount <= 3)
      return { ...prev, [repoId]: !current }
    })
    if (repoId !== selectedRepoId) {
      const repo = repositories.find(r => r.id === repoId)
      if (repo && repo.worktrees) {
        const wts = repo.worktrees
        const preferred = wts.find(w => w.managed && !w.is_main && !w.locked && !isMissingWorktree(w))
          || wts.find(w => w.managed && !w.is_main && !isMissingWorktree(w))
          || wts.find(w => w.managed && !w.is_main)
          || wts[0]
        if (preferred) {
          selectWorktreeContext(repo.id, preferred.id)
        }
      }
    }
  }, [repositories, selectWorktreeContext, selectedRepoId])

  const {
    registerBusy,
    registerError,
    createWorktreeBusyRepoId,
    createWorktreeError,
    createProjectBusy,
    createProjectError,
    restoreBusyWorktreeId,
    restoreWorktreeError,
    archiveBusyRepoId,
    archiveError,
    setArchiveError,
    unarchiveBusyRepoId,
    unarchiveError,
    handleRegisterRepo,
    handleCreateProject,
    handleCreateWorktree,
    handleRestoreWorktree,
    handleArchiveRepo,
    handleUnarchiveRepo,
  } = useRepositoryActions({
    apiCall,
    repositories,
    setRepositories: updateRepositories,
    selectedRepoId,
    setSelectedRepoId,
    setSelectedWorktreeId,
    selectWorktreeContext,
    contextGenRef,
    contextAbortRef,
    goalInputRef,
    refreshRepositories,
  })

  const { setDraftsByContext, currentDraft, updateCurrentDraft } = useDispatchDrafts(contextKey)

  const { effectiveRoles, handleRoleChange, unavailableRoleReasons } = useEffectiveRoles({
    capabilities,
    contextKey,
    currentDraft,
    setDraftsByContext,
  })

  // 「改动」：只有这一轮已经结束（完成 / 失败 / 在等你）时才值得看改了什么，
  // 选中任务时才去读差异（懒加载），读完按任务 id 缓存。
  const changesReady = Boolean(selectedTask) && DIFF_VISIBLE_STATES.includes((selectedTask?.state || '').trim().toLowerCase())
  const taskDiff = useSupervisorDiff(apiCall, 'task', selectedTask?.id || '', changesReady)

  const isReadOnlyWorktree = Boolean(selectedWorktree && (selectedWorktree.is_main || !selectedWorktree.managed))
  // 文件夹丢了的工作目录：分支还在，但服务器上没有目录可写，先恢复再派发。
  const isMissingWorktreeSelected = Boolean(selectedWorktree && isMissingWorktree(selectedWorktree))
  const restoreErrorForSelected = restoreWorktreeError?.worktreeId
    && restoreWorktreeError.worktreeId === selectedWorktree?.id
    ? restoreWorktreeError.message
    : ''
  const hasInflightTaskInWorktree = useMemo(
    () =>
      currentSnapshot.tasks.some(t => {
        const st = (t.state || '').trim().toLowerCase()
        return WORKTREE_INFLIGHT_TASK_STATES.has(st)
      }),
    [currentSnapshot.tasks],
  )
  const isLockedWorktree = Boolean(selectedWorktree && (selectedWorktree.locked || hasInflightTaskInWorktree))
  // 「合并到主分支」入口：只给受托管的工作目录（主分支 / 未托管目录不能作为合并来源），
  // 这一轮已经跑完、而且没有任务或目标在跑的时候才出现。
  const latestTask = currentSnapshot.tasks[0] || null
  const latestTaskDone = Boolean(latestTask)
    && MERGE_DONE_STATES.includes((latestTask?.state || '').trim().toLowerCase())
  const mergeAvailable = Boolean(selectedWorktree)
    && !isReadOnlyWorktree
    && !isLockedWorktree
    && !hasActiveGoalInWorktree
    && latestTaskDone

  const {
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
  } = useTaskActions({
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
  })

  const handleSubTabChange = useCallback((tab: 'goals' | 'workspace' | 'chat' | 'deploy') => {
    subTabTouchedRef.current = true
    setSubTab(tab)
  }, [])

  // 目标 tab: an active (running / waiting) goal becomes the default sub-tab for this worktree.
  const handleActiveGoalChange = useCallback((hasActiveGoal: boolean) => {
    setHasActiveGoalInWorktree(hasActiveGoal)
    if (!hasActiveGoal || subTabTouchedRef.current) return
    setSubTab('goals')
  }, [])

  // 目标还在跑、但「目标」页没打开（它自己会轮询）：每 15 秒重新问一次有没有进行中的目标。
  useEffect(() => {
    if (!active || !hasActiveGoalInWorktree || subTab === 'goals') return
    const timer = window.setInterval(() => {
      if (document.visibilityState !== 'visible') return
      setGoalProbeTick(tick => tick + 1)
    }, 15_000)
    return () => window.clearInterval(timer)
  }, [active, hasActiveGoalInWorktree, subTab])

  // 讨论里的「设为目标」：切到「目标」页并把草稿填进「描述你想要的结果」，绝不自动开始。
  const handleMakeGoal = useCallback((draft: string) => {
    if (hasActiveGoalInWorktree || !draft.trim()) return
    setGoalDraft(draft)
    subTabTouchedRef.current = true
    setSubTab('goals')
    window.setTimeout(() => {
      const field = document.getElementById('sup-goal-outcome')
      if (field instanceof HTMLTextAreaElement && !field.disabled) {
        field.focus()
        field.setSelectionRange(field.value.length, field.value.length)
      }
    }, 50)
  }, [hasActiveGoalInWorktree])

  const handleGoalDraftUsed = useCallback(() => {
    setGoalDraft(null)
  }, [])

  // 「查看这一轮的任务」: jump to 任务与结果 with that task selected.
  const handleOpenGoalTask = useCallback((taskId: string) => {
    subTabTouchedRef.current = true
    setSubTab('workspace')
    void handleSelectTask(taskId)
    // 等这一页连任务卡片一起画出来，再把卡片滚到任务区顶部（见下面的 effect）。
    pendingTaskScrollRef.current = true
  }, [handleSelectTask])

  // 切页 + 选中都渲染完之后，把这一轮的任务卡片滚到任务区顶部：老板一落地看到的就是这一轮，
  // 而不是上面的派发表单。放在 effect 里是因为点按钮的那一刻任务卡片可能还没画出来。
  useEffect(() => {
    if (!pendingTaskScrollRef.current) return
    if (subTab !== 'workspace' || !selectedTask) return
    pendingTaskScrollRef.current = false
    const frame = window.requestAnimationFrame(() => {
      taskCardRef.current?.scrollIntoView({ block: 'start' })
    })
    return () => window.cancelAnimationFrame(frame)
  }, [subTab, selectedTask])

  // Task suggestion from ChatPanel fills reviewable goal without auto-dispatching
  const handlePrepareTask = useCallback((suggestion: TaskSuggestion) => {
    const applied = applyTaskSuggestion(suggestion)
    updateCurrentDraft({
      goal: applied.goal,
      acceptanceCriteria: applied.acceptanceCriteria,
      preparedSessionId: applied.preparedSessionId,
      fromSuggestion: applied.fromSuggestion,
      handoffMode: applied.handoffMode,
    })
    setRetryPrepNote('')
    if (narrowViewport) {
      subTabTouchedRef.current = true
      setSubTab('workspace')
    }
    window.setTimeout(() => {
      goalInputRef.current?.focus()
    }, 50)
  }, [narrowViewport, updateCurrentDraft])

  const handleRetryPreparation = useCallback(() => {
    if (!selectedTask) return
    const criteria = selectedTask.metadata?.acceptance_criteria
    const result = prepareRetryDraft({
      goal: selectedTask.goal,
      acceptanceCriteria: typeof criteria === 'string' ? criteria : '',
      locked: isLockedWorktree,
    })
    if (!result.ok) {
      setRetryPrepNote(result.reason === 'locked' ? RETRY_LOCKED_NOTE : RETRY_MISSING_NOTE)
      return
    }
    updateCurrentDraft({
      goal: result.goal,
      acceptanceCriteria: result.acceptanceCriteria,
      fromSuggestion: false,
      handoffMode: 'retry',
    })
    setRetryPrepNote(RETRY_READY_NOTE)
    window.setTimeout(() => {
      goalInputRef.current?.focus()
    }, 50)
  }, [isLockedWorktree, selectedTask, updateCurrentDraft])

  const activeWorktreeBadge = selectedWorktree ? worktreeBadgeInfo(selectedWorktree) : null

  return (
    <div className="sup-workspace">
      <aside
        className={`sup-repo-sidebar ${mobileRepoDrawerOpen ? 'is-drawer-open' : ''}`}
        aria-label="仓库与工作目录"
      >
        <SupervisorRepoSidebar
          repositories={repositories}
          selectedRepoId={selectedRepoId}
          selectedWorktreeId={selectedWorktreeId}
          expandedRepos={expandedRepos}
          searchQuery={searchQuery}
          onSearchChange={setSearchQuery}
          onToggleRepo={toggleRepo}
          onSelectWorktree={selectWorktreeContext}
          onRegisterRepo={handleRegisterRepo}
          onCreateProject={handleCreateProject}
          onCreateWorktree={handleCreateWorktree}
          onRestoreWorktree={(worktreeId) => void handleRestoreWorktree(worktreeId)}
          onArchiveRepo={handleArchiveRepo}
          onUnarchiveRepo={(repoId) => void handleUnarchiveRepo(repoId)}
          archiveBusyRepoId={archiveBusyRepoId}
          archiveError={archiveError}
          onClearArchiveError={() => setArchiveError(null)}
          unarchiveBusyRepoId={unarchiveBusyRepoId}
          unarchiveError={unarchiveError}
          restoreBusyWorktreeId={restoreBusyWorktreeId}
          restoreWorktreeError={restoreWorktreeError}
          registerBusy={registerBusy}
          registerError={registerError}
          createProjectBusy={createProjectBusy}
          createProjectError={createProjectError}
          createWorktreeBusyRepoId={createWorktreeBusyRepoId}
          createWorktreeError={createWorktreeError}
          openCreateForRepoId={openCreateForRepoId}
          onOpenCreateWorktree={setOpenCreateForRepoId}
          mobileCloseButton={
            narrowViewport ? (
              <button
                type="button"
                className="drawer-close-btn"
                aria-label="关闭仓库列表"
                onClick={() => setMobileRepoDrawerOpen(false)}
              >
                ×
              </button>
            ) : undefined
          }
        />
      </aside>

      {narrowViewport && mobileRepoDrawerOpen && (
        <div
          className="sup-mobile-backdrop"
          role="button"
          tabIndex={-1}
          aria-label="关闭仓库抽屉"
          onClick={() => setMobileRepoDrawerOpen(false)}
        />
      )}

      <div className="sup-main-column">
        <ProjectIntro eligible={!initialLoading && repositories.length === 0} onOpenWorkers={onOpenWorkers} />
        <ContextBar
          narrowViewport={narrowViewport}
          setMobileRepoDrawerOpen={setMobileRepoDrawerOpen}
          selectedRepo={selectedRepo}
          selectedWorktree={selectedWorktree}
          activeWorktreeBadge={activeWorktreeBadge}
          capabilities={capabilities}
          isMissingWorktreeSelected={isMissingWorktreeSelected}
          restoreBusyWorktreeId={restoreBusyWorktreeId}
          handleRestoreWorktree={handleRestoreWorktree}
          unarchiveBusyRepoId={unarchiveBusyRepoId}
          handleUnarchiveRepo={handleUnarchiveRepo}
          unarchiveError={unarchiveError}
          subTab={subTab}
          handleSubTabChange={handleSubTabChange}
        />

        {(capabilitiesError || reposError) && (
          <div className="sup-banner sup-banner--warning" role="status">
            <strong>部分项目接口暂未就绪</strong>
            <span>{[capabilitiesError, reposError].filter(Boolean).join(' · ')}</span>
          </div>
        )}

        {selectedRepo && selectedWorktree && (
          <SupervisorGoalsProbe
            key={`probe:${contextKey}:${goalProbeTick}`}
            apiCall={apiCall}
            repo={selectedRepo}
            worktree={selectedWorktree}
            onActiveGoalChange={handleActiveGoalChange}
          />
        )}

        {!selectedRepo || !selectedWorktree ? (
          <div className="sup-empty-workspace">
            <div className="brand-mark">C</div>
            <h3>{initialLoading ? '正在加载仓库与工作目录…' : '选择或创建一个工作目录'}</h3>
            <p>
              {narrowViewport
                ? '打开「仓库」列表，选择一个工作目录，或先点「新建项目」。之后可以在「讨论」里梳理方案，在「任务与结果」里派发任务并查看结果。'
                : '在左侧选择仓库并进入一个工作目录，或先点「新建项目」。之后就可以在这里讨论方案、派发任务，并查看结果与部署状态。'}
            </p>
          </div>
        ) : subTab === 'deploy' ? (
          <div className="sup-deploy-scroll">
            <SupervisorDeployView
              repo={selectedRepo}
              worktree={selectedWorktree}
              selectedTask={selectedTask}
              capabilities={capabilities}
              deployments={currentSnapshot.deployments}
              deployBusy={deployBusy}
              deployError={deployError}
              onStartDeploy={() => void handleStartDeploy()}
            />
          </div>
        ) : subTab === 'goals' ? (
          <SupervisorGoals
            key={contextKey}
            apiCall={apiCall}
            repo={selectedRepo}
            worktree={selectedWorktree}
            visible={active && subTab === 'goals'}
            readOnly={isReadOnlyWorktree}
            locked={isLockedWorktree}
            missing={isMissingWorktreeSelected}
            onRestoreWorktree={handleRestoreWorktree}
            restoreBusyWorktreeId={restoreBusyWorktreeId}
            restoreWorktreeError={restoreWorktreeError}
            capabilities={capabilities}
            effectiveRoles={effectiveRoles}
            onChangeRole={handleRoleChange}
            onOpenTask={handleOpenGoalTask}
            onActiveGoalChange={handleActiveGoalChange}
            onRefreshRepositories={() => void refreshRepositories({ fresh: true })}
            draftOutcome={goalDraft}
            onDraftOutcomeUsed={handleGoalDraftUsed}
            navGoalId={navGoalId || undefined}
            navShowChanges={navShowChanges}
            onNavHandled={() => { setNavGoalId(null); setNavShowChanges(false) }}
            onOpenWorkers={onOpenWorkers}
            workersData={workersData}
            onCreateWorktree={handleCreateWorktree}
            onSelectWorktree={(repoId, worktreeId) => selectWorktreeContext(repoId, worktreeId)}
          />
        ) : (
          <div className="sup-workbench-split">
            <div
              className="sup-task-pane"
              style={narrowViewport && subTab === 'chat' ? { display: 'none' } : undefined}
            >
              {currentSnapshot.error && (
                <div className="sup-banner sup-banner--error" role="alert">
                  读取这个工作目录的任务失败：{currentSnapshot.error}
                </div>
              )}

              {!isReadOnlyWorktree && isLockedWorktree && (
                <div className="sup-banner sup-banner--locked" role="status">
                  <strong>当前工作目录已锁定（任务执行中）</strong>
                  <span>同一个工作目录同一时间只允许一个任务运行，当前任务结束或取消后可以再派发新任务。</span>
                </div>
              )}

              <SupervisorChecks apiCall={apiCall} repo={selectedRepo} onSaved={() => void refreshRepositories({ fresh: true })} />

              <ProjectNotesCard key={selectedRepo.id} token={token} repoId={selectedRepo.id} repoName={selectedRepo.name} />

              {isReadOnlyWorktree ? (
                <SupervisorReadOnlyWorktreeCard
                  repo={selectedRepo}
                  worktree={selectedWorktree}
                  busy={createWorktreeBusyRepoId === selectedRepo.id}
                  error={createWorktreeError}
                  onCreateWorktree={handleCreateWorktree}
                  onSelectWorktree={(repoId, worktreeId) => selectWorktreeContext(repoId, worktreeId)}
                />
              ) : isMissingWorktreeSelected ? (
                <SupervisorMissingWorktreeCard
                  worktree={selectedWorktree}
                  busy={restoreBusyWorktreeId === selectedWorktree.id}
                  error={restoreErrorForSelected}
                  onRestore={(worktreeId) => void handleRestoreWorktree(worktreeId)}
                />
              ) : (
                <DispatchCard
                  currentDraft={currentDraft}
                  narrowViewport={narrowViewport}
                  handleCreateAndDispatch={handleCreateAndDispatch}
                  goalInputRef={goalInputRef}
                  dispatchBusy={dispatchBusy}
                  updateCurrentDraft={updateCurrentDraft}
                  capabilities={capabilities}
                  effectiveRoles={effectiveRoles}
                  handleRoleChange={handleRoleChange}
                  onOpenWorkers={onOpenWorkers}
                  apiCall={apiCall}
                  workersData={workersData}
                  unavailableRoleReasons={unavailableRoleReasons}
                  dispatchError={dispatchError}
                  dispatchErrorCode={dispatchErrorCode}
                  currentPending={currentPending}
                  selectedRepo={selectedRepo}
                  selectedWorktree={selectedWorktree}
                  isLockedWorktree={isLockedWorktree}
                />
              )}

              {selectedTask && (
                <SelectedTaskCard
                  taskCardRef={taskCardRef}
                  selectedTask={selectedTask}
                  selectedTaskDetail={selectedTaskDetail}
                  cancelBusyTaskId={cancelBusyTaskId}
                  handleCancelTask={handleCancelTask}
                  dispatchBusy={dispatchBusy}
                  unavailableRoleReasons={unavailableRoleReasons}
                  handleContinueWaitingTask={handleContinueWaitingTask}
                  isLockedWorktree={isLockedWorktree}
                  handleRetryPreparation={handleRetryPreparation}
                  retryPrepNote={retryPrepNote}
                  changesReady={changesReady}
                  taskDiff={taskDiff}
                />
              )}

              {mergeAvailable && selectedWorktree && (
                <div className="sup-merge-entry">
                  <button
                    type="button"
                    className="shell-button sup-merge-toggle"
                    aria-expanded={mergeOpen}
                    onClick={() => setMergeOpen(prev => !prev)}
                  >
                    合并到主分支…
                  </button>
                  <span className="sup-merge-entry-hint">这一轮的改动还在这个工作目录里，确认后才合回主分支。</span>
                </div>
              )}
              {mergeOpen && mergeAvailable && selectedWorktree && (
                <SupervisorMerge apiCall={apiCall} worktree={selectedWorktree} />
              )}

              <SupervisorRunHistory
                worktreeId={selectedWorktree.id}
                tasks={currentSnapshot.tasks}
                selectedTaskId={selectedTask?.id || ''}
                onSelectTask={id => void handleSelectTask(id)}
              />

              <SupervisorTechnicalDetails task={selectedTask} taskDetail={selectedTaskDetail} />
            </div>

            <DiscussionPane
              narrowViewport={narrowViewport}
              subTab={subTab}
              capabilities={capabilities}
              coordinatorFallbackName={coordinatorFallbackName}
              selectedWorktree={selectedWorktree}
              token={token}
              active={active}
              handlePrepareTask={handlePrepareTask}
              handleMakeGoal={handleMakeGoal}
              hasActiveGoalInWorktree={hasActiveGoalInWorktree}
            />
          </div>
        )}
      </div>
    </div>
  )
}

export default SupervisorWorkspace
