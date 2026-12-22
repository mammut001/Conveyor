import { FormEvent, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import type {
  RoleOverrideEntry,
  RoleOverrides,
  SupervisorCapabilities,
  SupervisorRepo,
  SupervisorRoleKey,
  SupervisorWorktree,
  SupervisorWorkersData,
} from '../supervisor/types'
import SupervisorChecks, { type SupervisorChecksSummary } from './SupervisorChecks'
import { SupervisorRoleBar } from '../supervisor/RoleBar'
import { SupervisorMissingWorktreeCard, SupervisorReadOnlyWorktreeCard } from '../supervisor/WorktreeCards'
import GoalChip from '../supervisor/goals/GoalChip'
import GoalHistory from '../supervisor/goals/GoalHistory'
import GoalRoundProgress from '../supervisor/goals/GoalRoundProgress'
import { GoalIterationRow } from '../supervisor/goals/GoalTimeline'
import {
  formatQuotaResumeClock,
  formatRemainingDuration,
  goalChineseError,
  goalDisplayTitle,
  goalResultCopy,
  goalUsageLine,
  isActiveGoalState,
} from '../supervisor/goals/text'
import type { Goal, GoalDetail } from '../supervisor/goals/types'
import { useGoalCountdown } from '../supervisor/goals/useGoalCountdown'
import { useGoalExtend } from '../supervisor/goals/useGoalExtend'
import SupervisorMerge from './SupervisorMerge'
import { SupervisorDiffView, useSupervisorDiff } from './SupervisorDiff'
import { readGoalDraft, writeGoalDraft } from './supDrafts'

// The project page mounts the probe, and the e2e specs read these payload types, from this path.
export { SupervisorGoalsProbe } from '../supervisor/goals/SupervisorGoalsProbe'
export type { Goal, GoalDetail, GoalMode, GoalRoundTask, GoalState, GoalUsage, Iteration } from '../supervisor/goals/types'

const ROLE_KEYS: SupervisorRoleKey[] = ['analyst', 'implementer', 'reviewer']

const DEFAULT_MAX_ROUNDS = 5
const MIN_MAX_ROUNDS = 1
const MAX_MAX_ROUNDS = 20
const MIN_DURATION_MINUTES = 30
const MAX_DURATION_MINUTES = 1440
const DURATION_PRESETS: Array<{ label: string; minutes: 60 | 180 | 600 }> = [
  { label: '1 小时', minutes: 60 },
  { label: '3 小时', minutes: 180 },
  { label: '10 小时', minutes: 600 },
]
const POLL_INTERVAL_MS = 3000

function clampRounds(raw: string): number {
  const parsed = Number.parseInt(raw, 10)
  if (!Number.isFinite(parsed)) return DEFAULT_MAX_ROUNDS
  return Math.min(MAX_MAX_ROUNDS, Math.max(MIN_MAX_ROUNDS, parsed))
}

export default function SupervisorGoals({
  apiCall,
  repo,
  worktree,
  visible,
  readOnly,
  locked,
  missing,
  onRestoreWorktree,
  restoreBusyWorktreeId,
  restoreWorktreeError,
  capabilities,
  effectiveRoles,
  onChangeRole,
  onOpenTask,
  onActiveGoalChange,
  onRefreshRepositories,
  draftOutcome,
  onDraftOutcomeUsed,
  navGoalId,
  navShowChanges,
  onNavHandled,
  onOpenWorkers,
  workersData,
  onCreateWorktree,
  onSelectWorktree,
}: {
  apiCall: <T>(path: string, init?: RequestInit) => Promise<T>
  repo: SupervisorRepo
  worktree: SupervisorWorktree
  visible: boolean
  readOnly: boolean
  locked: boolean
  /** 工作目录的文件夹丢了：表单换成「恢复工作目录」卡，等恢复完再继续。 */
  missing?: boolean
  /** 「恢复工作目录」。 */
  onRestoreWorktree?: (worktreeId: string) => void | Promise<unknown>
  restoreBusyWorktreeId?: string
  restoreWorktreeError?: { worktreeId: string; message: string } | null
  capabilities: SupervisorCapabilities | null
  effectiveRoles: RoleOverrides
  onChangeRole: (role: SupervisorRoleKey, patch: Partial<RoleOverrideEntry>) => void
  onOpenTask: (taskId: string) => void
  onActiveGoalChange: (hasActiveGoal: boolean) => void
  onRefreshRepositories?: () => void
  /** 从「讨论」里点「设为目标」带来的草稿：只填进输入框，绝不自动开始。 */
  draftOutcome?: string | null
  onDraftOutcomeUsed?: () => void
  navGoalId?: string | null
  navShowChanges?: boolean
  onNavHandled?: () => void
  /** Jump to the 执行者 page (used when a start is rejected for a failed executor check). */
  onOpenWorkers?: () => void
  /** Live workers payload from App.tsx: the Pi/pool role badges read Pi's last 测试. */
  workersData?: SupervisorWorkersData
  /** 只读工作目录上那张卡的「新建工作目录并开始」：直接复用项目页已有的新建流程。 */
  onCreateWorktree: (repoId: string) => void | Promise<unknown>
  /** 只读工作目录那张卡上的「去 <branch>」：跳到这个仓库已有的受托管工作目录。 */
  onSelectWorktree?: (repoId: string, worktreeId: string) => void
}) {
  // 自动检查状态（来自 SupervisorChecks 的汇报）：用来在「开始」上方提醒还没有检查命令。
  const [checksSummary, setChecksSummary] = useState<SupervisorChecksSummary | null>(null)
  useEffect(() => {
    setChecksSummary(null)
  }, [repo.id])
  const handleChecksSummary = useCallback((summary: SupervisorChecksSummary) => {
    setChecksSummary(summary)
  }, [])
  // 服务器已配置（env）时不算「未设置」；否则只要勾选数为 0 就提醒。详情还没读到时，先按仓库列表
  // 自带的标记判断：标记说「没有」或没有标记时，先按没有检查提醒（绝不挡住「开始」）。
  const checksMissing = checksSummary
    ? checksSummary.source !== 'env' && checksSummary.selectedCount === 0
    : repo.validation_source !== 'env' && repo.validation_source !== 'repo'
  const contextKey = `${repo.id}:${worktree.id}`
  const [goals, setGoals] = useState<Goal[]>([])
  const [detail, setDetail] = useState<GoalDetail | null>(null)
  const [loadError, setLoadError] = useState('')
  const [outcome, setOutcome] = useState(() => readGoalDraft(contextKey))
  // N25: the typed goal is a draft on this device until 开始; an empty draft is dropped, so a
  // successful 开始 clears the stored copy together with the box.
  useEffect(() => {
    writeGoalDraft(contextKey, outcome)
  }, [contextKey, outcome])
  const [maxRounds, setMaxRounds] = useState(String(DEFAULT_MAX_ROUNDS))
  const [budgetKind, setBudgetKind] = useState<'rounds' | 'duration'>('rounds')
  const [durationPreset, setDurationPreset] = useState<60 | 180 | 600 | 'custom'>(600)
  const [customMinutes, setCustomMinutes] = useState('120')
  const [continuousMode, setContinuousMode] = useState(false)
  const [creating, setCreating] = useState(false)
  const [createError, setCreateError] = useState('')
  // When the start is rejected because the executor failed its pre-flight check, remember the
  // code so the error area can offer a shortcut to the 执行者 page.
  const [createErrorCode, setCreateErrorCode] = useState('')
  const [replyMessage, setReplyMessage] = useState('')
  const [replying, setReplying] = useState(false)
  const [replyError, setReplyError] = useState('')
  const [confirmStop, setConfirmStop] = useState(false)
  const [stopping, setStopping] = useState(false)
  const [stopError, setStopError] = useState('')
  const [expandedRound, setExpandedRound] = useState<number | null>(null)
  // 结果卡上的「查看改动」：就地展开这个目标的改动（文件列表 + 逐行差异），不跳页。
  const [changesOpen, setChangesOpen] = useState(false)
  // 结果卡上的「合并到主分支…」：点开才读合并预览，确认后才真的合并。
  const [mergeOpen, setMergeOpen] = useState(false)
  const [pinnedGoalId, setPinnedGoalId] = useState('')
  // 老板点了「开始新目标」：表单要一直露出来，别再自动把刚跑完的目标钉回最上面。
  const [formRequested, setFormRequested] = useState(false)
  const [timelineOpen, setTimelineOpen] = useState(false)
  const pinnedGoalIdRef = useRef('')
  const formRequestedRef = useRef(false)
  pinnedGoalIdRef.current = pinnedGoalId
  formRequestedRef.current = formRequested

  // Keep the ref in sync immediately (actions read it right after pinning, before re-render).
  const pinGoal = useCallback((goalId: string) => {
    pinnedGoalIdRef.current = goalId
    setPinnedGoalId(goalId)
  }, [])

  const activeGoal = useMemo(() => goals.find(g => isActiveGoalState(g.state)) || null, [goals])
  const hasActiveGoal = Boolean(activeGoal)
  const shownGoal: Goal | null = activeGoal || (pinnedGoalId ? goals.find(g => g.id === pinnedGoalId) || null : null)
  const shownDetail: GoalDetail | null = detail && shownGoal && detail.id === shownGoal.id ? detail : null
  // 最上面结果卡里那个目标不再重复出现在「以前的目标」里。
  const finishedGoals = useMemo(() => goals.filter(g => !isActiveGoalState(g.state) && g.id !== shownGoal?.id), [goals, shownGoal])
  // 目标跑完之后（达成 / 用完轮数 / 失败 / 停止）结果卡继续挂在最上面，表单藏起来。
  const goalFinished = shownGoal ? !isActiveGoalState(shownGoal.state) : false
  const showForm = !hasActiveGoal && !shownGoal && !readOnly && !missing
  const showTimeline = !goalFinished || timelineOpen
  // 这个工作目录上「恢复工作目录」失败的那一句（按工作目录 id 对，别串到别的卡上）。
  const missingRestoreError = restoreWorktreeError && restoreWorktreeError.worktreeId === worktree.id
    ? restoreWorktreeError.message
    : ''

  const loadDetail = useCallback(
    async (goalId: string) => {
      try {
        const res = await apiCall<GoalDetail>(`/api/supervisor/goals/${encodeURIComponent(goalId)}`)
        setDetail(res)
        setLoadError('')
      } catch (err) {
        setLoadError(goalChineseError(err))
      }
    },
    [apiCall],
  )

  // List + (when relevant) detail for the goal currently on screen.
  const refresh = useCallback(async () => {
    let scoped: Goal[]
    try {
      const res = await apiCall<{ goals?: Goal[] }>('/api/supervisor/goals')
      const all = Array.isArray(res.goals) ? res.goals : []
      scoped = all.filter(g => g.repo_id === repo.id && g.worktree_id === worktree.id)
      setGoals(scoped)
      setLoadError('')
    } catch (err) {
      setLoadError(goalChineseError(err))
      return
    }
    const currentActive = scoped.find(g => isActiveGoalState(g.state)) || null
    if (currentActive) {
      pinGoal('')
      setFormRequested(false)
      await loadDetail(currentActive.id)
      return
    }
    if (pinnedGoalIdRef.current && scoped.some(g => g.id === pinnedGoalIdRef.current)) {
      await loadDetail(pinnedGoalIdRef.current)
      return
    }
    if (formRequestedRef.current) {
      // 老板已经点了「开始新目标」：别把刚跑完的目标又钉回最上面。
      setDetail(null)
      return
    }
    // 没有在跑的目标：把这个 worktree 最近一个目标的结果卡留在最上面。
    const latest = scoped[0] || null
    if (latest) {
      pinGoal(latest.id)
      await loadDetail(latest.id)
      return
    }
    setDetail(null)
  }, [apiCall, loadDetail, pinGoal, repo.id, worktree.id])

  // Initial load for this worktree (also decides the default sub-tab).
  useEffect(() => {
    setDetail(null)
    pinGoal('')
    setFormRequested(false)
    setReplyMessage('')
    setConfirmStop(false)
    void refresh()
  }, [contextKey, pinGoal, refresh])

  // 「设为目标」带来的草稿：露出表单（像点了「开始新目标」）并填进去；必须排在上面的初次加载之后。
  useEffect(() => {
    if (!draftOutcome) return
    pinGoal('')
    formRequestedRef.current = true
    setFormRequested(true)
    setOutcome(draftOutcome)
    onDraftOutcomeUsed?.()
  }, [draftOutcome, onDraftOutcomeUsed, pinGoal])

  // 「查看改动」跳转带来的请求：把那个目标放到结果卡上，等它真的显示出来再展开改动
  // （目标列表可能还没读到；换目标时的「全部收起」也不能把它关掉）。只处理一次。
  const pendingChangesGoalRef = useRef<string | null>(null)
  const scrollToChangesRef = useRef(false)
  const changesPanelRef = useRef<HTMLDivElement | null>(null)
  useEffect(() => {
    if (!navGoalId) return
    if (navShowChanges) {
      scrollToChangesRef.current = true
      if (shownGoal?.id === navGoalId) setChangesOpen(true)
      else pendingChangesGoalRef.current = navGoalId
    }
    pinGoal(navGoalId)
    onNavHandled?.()
    // shownGoal is read once per navigation request on purpose.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [navGoalId, navShowChanges, onNavHandled, pinGoal])
  useEffect(() => {
    if (!changesOpen || !scrollToChangesRef.current) return
    scrollToChangesRef.current = false
    changesPanelRef.current?.scrollIntoView({ block: 'start', behavior: 'smooth' })
  }, [changesOpen])

  // 换一个目标看的时候，每一轮默认收起（跑着的时候才默认展开），单轮展开也重置。
  const shownGoalId = shownGoal?.id || ''
  useEffect(() => {
    setTimelineOpen(false)
    setExpandedRound(null)
    setMergeOpen(false)
    const wantsChanges = Boolean(shownGoalId) && pendingChangesGoalRef.current === shownGoalId
    if (wantsChanges) pendingChangesGoalRef.current = null
    setChangesOpen(wantsChanges)
  }, [shownGoalId])

  // Poll the running / waiting_quota goal every 3s while this tab is visible; stop otherwise.
  useEffect(() => {
    if (!visible || !hasActiveGoal || (activeGoal?.state !== 'running' && activeGoal?.state !== 'waiting_quota')) return
    const timer = window.setInterval(() => {
      void refresh()
    }, POLL_INTERVAL_MS)
    return () => window.clearInterval(timer)
  }, [visible, hasActiveGoal, activeGoal?.state, refresh])

  const displayRemainingSeconds = useGoalCountdown(shownGoal, visible)

  const activeGoalKey = activeGoal?.id || ''
  useEffect(() => {
    onActiveGoalChange(hasActiveGoal)
  }, [hasActiveGoal, onActiveGoalChange, activeGoalKey])

  const handleStart = useCallback(
    async (event: FormEvent) => {
      event.preventDefault()
      const text = outcome.trim()
      if (!text || creating || readOnly || locked || missing) return
      const payload: Record<string, unknown> = {
        outcome: text,
        repo_id: repo.id,
        worktree_id: worktree.id,
      }
      if (budgetKind === 'duration') {
        const rawDuration = durationPreset === 'custom' ? Number.parseInt(customMinutes, 10) : durationPreset
        if (!Number.isFinite(rawDuration) || rawDuration < MIN_DURATION_MINUTES || rawDuration > MAX_DURATION_MINUTES) {
          setCreateError(`持续时间请填 ${MIN_DURATION_MINUTES} 到 ${MAX_DURATION_MINUTES} 分钟之间的整数`)
          return
        }
        payload.duration_minutes = rawDuration
        payload.mode = continuousMode ? 'continuous' : 'outcome'
      } else {
        payload.max_iterations = clampRounds(maxRounds)
        if (continuousMode) {
          payload.mode = 'continuous'
        }
      }
      const roleOverrides: Record<string, { executor: string; model?: string }> = {}
      for (const key of ROLE_KEYS) {
        const role = effectiveRoles[key]
        if (!role.executor) continue
        const entry: { executor: string; model?: string } = { executor: role.executor }
        const model = role.model.trim()
        if (model) entry.model = model
        roleOverrides[key] = entry
      }
      if (Object.keys(roleOverrides).length > 0) {
        payload.role_overrides = roleOverrides
      }
      setCreating(true)
      setCreateError('')
      setCreateErrorCode('')
      try {
        await apiCall<Goal>('/api/supervisor/goals', {
          method: 'POST',
          body: JSON.stringify(payload),
        })
        setOutcome('')
        setFormRequested(false)
        await refresh()
      } catch (err) {
        const code = (err as { code?: string } | null)?.code || ''
        setCreateErrorCode(code === 'executor_check_failed' ? code : '')
        setCreateError(goalChineseError(err))
      } finally {
        setCreating(false)
      }
    },
    [
      apiCall,
      budgetKind,
      continuousMode,
      creating,
      customMinutes,
      durationPreset,
      effectiveRoles,
      locked,
      maxRounds,
      missing,
      outcome,
      readOnly,
      refresh,
      repo.id,
      worktree.id,
    ],
  )

  const handleStop = useCallback(async () => {
    if (!activeGoal || stopping) return
    setStopping(true)
    setStopError('')
    try {
      const res = await apiCall<GoalDetail>(
        `/api/supervisor/goals/${encodeURIComponent(activeGoal.id)}/stop`,
        { method: 'POST', body: JSON.stringify({}) },
      )
      setDetail(res)
      pinGoal(res.id)
      setFormRequested(false)
      setConfirmStop(false)
      await refresh()
    } catch (err) {
      setStopError(goalChineseError(err))
    } finally {
      setStopping(false)
    }
  }, [activeGoal, apiCall, refresh, stopping])

  const handleReply = useCallback(
    async (achieved: boolean) => {
      if (!activeGoal || replying) return
      const message = replyMessage.trim()
      if (!achieved && !message) {
        setReplyError('请先写一句还要改什么，再点「继续」。')
        return
      }
      setReplying(true)
      setReplyError('')
      try {
        const res = await apiCall<GoalDetail>(
          `/api/supervisor/goals/${encodeURIComponent(activeGoal.id)}/reply`,
          {
            method: 'POST',
            body: JSON.stringify({ message, achieved }),
          },
        )
        setDetail(res)
        if (isActiveGoalState(res.state)) {
          pinGoal('')
          setFormRequested(false)
          setReplyMessage('')
        } else {
          pinGoal(res.id)
          setFormRequested(false)
        }
        await refresh()
      } catch (err) {
        setReplyError(goalChineseError(err))
      } finally {
        setReplying(false)
      }
    },
    [activeGoal, apiCall, refresh, replyMessage, replying],
  )

  // 结果卡上的「开始新目标」：收起结果卡，把表单露出来。
  const handleStartNew = useCallback(() => {
    pinGoal('')
    setFormRequested(true)
    setConfirmStop(false)
    setReplyMessage('')
    setStopError('')
  }, [pinGoal])

  const handleSelectFinished = useCallback(
    (goalId: string) => {
      setFormRequested(false)
      // 已经在看这个目标了就保持原样（尤其是「查看每一轮」别被收起）。
      if (pinnedGoalIdRef.current === goalId) return
      pinGoal(goalId)
      void loadDetail(goalId)
    },
    [loadDetail, pinGoal],
  )

  const roundsUsed = shownDetail ? shownDetail.iterations_used ?? shownDetail.iterations.length : 0
  const roundsTotal = shownGoal?.max_iterations || DEFAULT_MAX_ROUNDS
  const canStop = Boolean(activeGoal) && !stopping
  const iterations = shownDetail?.iterations || []
  // 「查看改动」要去的那一轮：最近一个真的跑出任务的一轮（和「查看这一轮的任务」同一套跳转）。
  const lastTaskId = useMemo(() => {
    const withTask = iterations.filter(round => round.task_id.trim())
    if (withTask.length === 0) return ''
    return withTask.reduce((latest, round) => (round.n > latest.n ? round : latest)).task_id
  }, [iterations])
  // 正在跑的目标的当前这一轮（编号最大的那一轮），还没有结论时才显示实时进度。
  const currentRound = useMemo(
    () => (iterations.length > 0 ? iterations.reduce((latest, round) => (round.n > latest.n ? round : latest)) : null),
    [iterations],
  )
  const showRoundProgress = shownGoal?.state === 'running'
    && shownDetail?.state === 'running'
    && Boolean(currentRound)
    && !(currentRound?.decision || '').trim()
  // 跑完之后的结果卡文案（标题 + 白话结论 + 补充说明）。
  const resultCopy = goalFinished && shownGoal ? goalResultCopy(shownGoal, shownDetail) : null
  // 目标改动了验证文件时，结果卡上方给一条复核提示；只在跑完之后显示（resultCopy 为空时不渲染）。
  const integrityWarnings = (shownGoal?.integrity_warnings || [])
    .filter((line): line is string => typeof line === 'string' && line.trim().length > 0)
    .slice(0, 8)
  // 「已用约 3.4 万 token」：一条用量都没有时这一行不出现。
  const usageLine = goalUsageLine(shownGoal)
  // 「查看改动」就地读这个目标的差异：只有点开了才请求。
  const goalDiff = useSupervisorDiff(apiCall, 'goal', shownGoal?.id || '', changesOpen && goalFinished)
  // 只有达成目标才给「合并到主分支」：主工作目录 / 未托管目录没有合并入口，还有任务或
  // 目标在跑的时候也不给（合并不能和正在写的改动撞上）。
  const canOfferMerge = Boolean(resultCopy)
    && shownGoal?.state === 'achieved'
    && !worktree.is_main
    && worktree.managed
    && !locked
    && !hasActiveGoal
  const isTimeboxed = Boolean(shownGoal?.deadline_at)
  const roundsExecutedCount =
    shownGoal?.rounds_total
    ?? iterations.filter(round => Boolean(round.task_id || round.decision || round.task_final_state)).length
  const roundsPassedCount =
    shownGoal?.rounds_passed
    ?? iterations.filter(round => Boolean(round.passed) || round.decision === 'achieved').length
  const passedIterations = iterations.filter(round => Boolean(round.passed) || round.decision === 'achieved')
  // 「再试几轮」：已用完轮数或失败的目标（按轮数）可以增加 1–10 轮（默认 3 轮）继续跑。
  const canOfferExtend = Boolean(resultCopy)
    && (shownGoal?.state === 'exhausted' || shownGoal?.state === 'failed')
    && !shownGoal?.deadline_at
    && !readOnly
  const extend = useGoalExtend({ apiCall, shownGoal, contextKey, readOnly, setDetail, pinGoal, setFormRequested, refresh })
  const {
    extendOpen, setExtendOpen, extendRounds, setExtendRounds, extendMessage, setExtendMessage,
    extending, extendError, setExtendError, handleExtend,
  } = extend

  return (
    <div className="sup-goals-scroll">
      <div className="sup-goals-view">
        {loadError && (
          <div className="sup-banner sup-banner--error" role="alert">
            <strong>没有读到目标</strong>
            <span>{loadError}</span>
          </div>
        )}

        {missing ? (
          <SupervisorMissingWorktreeCard
            worktree={worktree}
            busy={restoreBusyWorktreeId === worktree.id}
            error={missingRestoreError}
            onRestore={(worktreeId) => onRestoreWorktree?.(worktreeId)}
          />
        ) : readOnly ? (
          <SupervisorReadOnlyWorktreeCard
            repo={repo}
            worktree={worktree}
            onCreateWorktree={onCreateWorktree}
            onSelectWorktree={onSelectWorktree}
          />
        ) : locked && !hasActiveGoal && (
          <div className="sup-banner sup-banner--locked" role="status">
            <div className="sup-banner-text">
              <strong>当前工作目录已锁定（有任务正在执行）</strong>
              <span>同一时间只允许一个写入任务运行，当前任务结束或取消后可以再开始新目标。</span>
            </div>
          </div>
        )}

        {shownGoal && (
          <section className="sup-card sup-goal-card" aria-label="目标进度">
            <header className="sup-goal-header">
              <div className="sup-goal-header-main">
                <GoalChip state={shownGoal.state} />
                <h3>{goalDisplayTitle(shownGoal)}</h3>
              </div>
              <div className="sup-goal-header-side">
                <span className="sup-goal-rounds">
                  {isTimeboxed
                    ? `已跑 ${roundsExecutedCount} 轮 · 通过 ${roundsPassedCount} 轮`
                    : `第 ${roundsUsed} / ${roundsTotal} 轮`}
                </span>
                {canStop && !confirmStop && (
                  <button
                    type="button"
                    className="shell-button shell-button--danger sup-goal-stop-button"
                    onClick={() => setConfirmStop(true)}
                  >
                    停止
                  </button>
                )}
              </div>
            </header>

            {isTimeboxed && !goalFinished && (
              <div className="sup-goal-timebox-bar">
                {displayRemainingSeconds != null && (
                  <strong className="sup-goal-countdown" aria-live="polite">
                    {formatRemainingDuration(displayRemainingSeconds)}
                  </strong>
                )}
                <span className="sup-goal-mode-note">
                  {shownGoal.mode === 'continuous'
                    ? '持续改进模式 · 到点自动停止'
                    : '达标即停 · 到点自动停止'}
                </span>
              </div>
            )}

            {usageLine && <p className="sup-goal-usage">{usageLine}</p>}

            {shownGoal.state === 'waiting_quota' && (
              <div className="sup-banner sup-banner--waiting-quota" role="status">
                <div className="sup-banner-text">
                  <strong>模型额度暂时用完，先停下来等恢复</strong>
                  <span>{formatQuotaResumeClock(shownGoal.resume_at)}</span>
                </div>
              </div>
            )}

            {isTimeboxed && passedIterations.length > 0 && (
              <div className="sup-goal-passed-list" aria-label="已完成的改进">
                <strong>已完成的改进（{passedIterations.length}）</strong>
                <ul>
                  {passedIterations.map(round => (
                    <li key={round.n}>
                      <span className="sup-goal-passed-round">第 {round.n} 轮</span>
                      <span className="sup-goal-passed-title">
                        {round.round_title?.trim() || round.decision_reason?.trim() || '已完成本轮改进'}
                      </span>
                    </li>
                  ))}
                </ul>
              </div>
            )}

            {showRoundProgress && currentRound && (
              <GoalRoundProgress
                key={`${shownGoal.id}:${currentRound.n}`}
                apiCall={apiCall}
                iteration={currentRound}
                visible={visible}
              />
            )}

            {shownGoal.outcome.trim() && shownGoal.outcome.trim() !== shownGoal.title && (
              <p className="sup-goal-outcome-text">想要的结果：{shownGoal.outcome.trim()}</p>
            )}

            {!shownDetail && <p className="sup-muted-note">正在读取这一目标…</p>}

            {resultCopy ? (
              // 跑完了：结果卡说清楚这一步是怎么结束的、改动在哪，并给出去看改动 / 开始新目标的出口。
              <div className="sup-goal-result">
                <strong>{resultCopy.headline}</strong>
                <p>{resultCopy.main}</p>
                {resultCopy.extra && <p className="sup-goal-result-note">{resultCopy.extra}</p>}
                {lastTaskId && (
                  <p className="sup-goal-result-where">
                    改动在工作目录 <code>{worktree.branch}</code> 里{worktree.is_main ? '。' : '（还没有合并到主分支）。'}
                    {missing && ' 这个工作目录的文件夹丢了，先在 项目 里点「恢复工作目录」再合并。'}
                  </p>
                )}
                {integrityWarnings.length > 0 && (
                  <div className="sup-goal-integrity-note" role="note">
                    <strong>请复核：这个目标改动了验证相关文件</strong>
                    <p>检查结果可能不可靠。合并前先点「查看改动」看一下这些文件改了什么。</p>
                    <ul>
                      {integrityWarnings.map((line, index) => (
                        <li key={`${index}-${line}`}>{line}</li>
                      ))}
                    </ul>
                  </div>
                )}
                <div className="sup-goal-result-actions">
                  {lastTaskId && (
                    <button
                      type="button"
                      className="shell-button"
                      aria-expanded={changesOpen}
                      onClick={() => setChangesOpen(prev => !prev)}
                    >
                      查看改动
                    </button>
                  )}
                  {canOfferExtend && (
                    <button
                      type="button"
                      className="shell-button sup-goal-extend-button"
                      aria-expanded={extendOpen}
                      onClick={() => {
                        setExtendOpen(prev => !prev)
                        setExtendError('')
                      }}
                    >
                      再试几轮
                    </button>
                  )}
                  {!readOnly && (
                    <button type="button" className="shell-button primary sup-goal-new-button" onClick={handleStartNew}>
                      开始新目标
                    </button>
                  )}
                </div>
                {extendOpen && canOfferExtend && (
                  <form
                    className="sup-goal-extend"
                    aria-label="再试几轮"
                    onSubmit={event => {
                      void handleExtend(event)
                    }}
                  >
                    <div className="sup-goal-form-row">
                      <div className="sup-form-field sup-goal-rounds-field">
                        <label htmlFor="sup-goal-extend-rounds">再试几轮</label>
                        <input
                          id="sup-goal-extend-rounds"
                          aria-label="再试几轮"
                          type="number"
                          min={1}
                          max={10}
                          step={1}
                          value={extendRounds}
                          disabled={extending || readOnly}
                          onChange={e => setExtendRounds(e.target.value)}
                        />
                      </div>
                    </div>
                    <div className="sup-form-field">
                      <label htmlFor="sup-goal-extend-message">补充说明</label>
                      <textarea
                        id="sup-goal-extend-message"
                        aria-label="补充说明"
                        placeholder="补充说明（可选），例如：换个思路或重点检查哪里"
                        rows={3}
                        maxLength={2000}
                        value={extendMessage}
                        disabled={extending || readOnly}
                        onChange={e => setExtendMessage(e.target.value)}
                      />
                    </div>
                    {extendError && (
                      <div className="sup-banner sup-banner--error" role="alert">
                        <strong>没有继续成功</strong>
                        <span>{extendError}</span>
                      </div>
                    )}
                    <div className="sup-goal-extend-actions">
                      <button
                        type="submit"
                        className="shell-button primary"
                        disabled={extending || readOnly}
                      >
                        {extending ? '正在继续…' : '继续'}
                      </button>
                    </div>
                  </form>
                )}
                {changesOpen && (
                  <div ref={changesPanelRef} className="sup-goal-changes-panel">
                    <SupervisorDiffView diffState={goalDiff} />
                  </div>
                )}
                {canOfferMerge && (
                  <button
                    type="button"
                    className="shell-button sup-goal-merge-button"
                    aria-expanded={mergeOpen}
                    onClick={() => setMergeOpen(prev => !prev)}
                  >
                    合并到主分支…
                  </button>
                )}
                {mergeOpen && canOfferMerge && <SupervisorMerge apiCall={apiCall} worktree={worktree} />}
              </div>
            ) : (
              shownDetail?.summary.trim() && <p className="sup-goal-summary">{shownDetail.summary.trim()}</p>
            )}

            {stopError && (
              <div className="sup-banner sup-banner--error" role="alert">
                <strong>没有停止成功</strong>
                <span>{stopError}</span>
              </div>
            )}

            {confirmStop && canStop && (
              <div className="sup-banner sup-banner--warning sup-goal-confirm" role="alert">
                <div className="sup-banner-text">
                  <strong>确认停止这个目标？</strong>
                  <span>停止后当前这一轮会被取消，已做的改动保留在工作目录里。</span>
                </div>
                <div className="sup-goal-confirm-actions">
                  <button
                    type="button"
                    className="shell-button"
                    disabled={stopping}
                    onClick={() => setConfirmStop(false)}
                  >
                    继续跑
                  </button>
                  <button
                    type="button"
                    className="shell-button shell-button--danger"
                    disabled={stopping}
                    onClick={() => void handleStop()}
                  >
                    {stopping ? '正在停止…' : '确认停止'}
                  </button>
                </div>
              </div>
            )}

            {shownDetail?.state === 'waiting_user' && shownDetail.question.trim() && (
              <div className="sup-banner sup-banner--warning sup-goal-question" role="status">
                <div className="sup-banner-text">
                  <strong>需要你决定</strong>
                  <span>{shownDetail.question.trim()}</span>
                </div>
              </div>
            )}

            {shownDetail?.state === 'waiting_user' && (
              <form
                className="sup-goal-reply"
                onSubmit={event => {
                  event.preventDefault()
                  void handleReply(false)
                }}
              >
                <label htmlFor="sup-goal-reply-input" className="sr-only">补充说明或回答</label>
                <textarea
                  id="sup-goal-reply-input"
                  aria-label="补充说明或回答"
                  placeholder="补充说明或回答"
                  rows={3}
                  value={replyMessage}
                  disabled={replying}
                  onChange={e => setReplyMessage(e.target.value)}
                />
                {replyError && (
                  <div className="sup-banner sup-banner--error" role="alert">
                    <span>{replyError}</span>
                  </div>
                )}
                <div className="sup-goal-reply-actions">
                  <button
                    type="submit"
                    className="shell-button primary"
                    disabled={replying || !replyMessage.trim()}
                  >
                    {replying ? '正在提交…' : '继续'}
                  </button>
                  <button
                    type="button"
                    className="shell-button"
                    disabled={replying}
                    onClick={() => void handleReply(true)}
                  >
                    已经达成了
                  </button>
                </div>
              </form>
            )}

            <div className="sup-goal-timeline-head">
              <h4>每一轮在做什么</h4>
              {goalFinished ? (
                <button
                  type="button"
                  className="sup-goal-expand-button"
                  aria-expanded={showTimeline}
                  onClick={() => setTimelineOpen(prev => !prev)}
                >
                  {showTimeline ? '收起每一轮' : '查看每一轮'}
                </button>
              ) : (
                <span className="sup-card-hint">最新的一轮在最上面</span>
              )}
            </div>
            {!goalFinished && iterations.length === 0 && (
              <p className="sup-muted-note">正在准备第 1 轮，稍等几秒就会出现在这里。</p>
            )}
            {goalFinished && !showTimeline && iterations.length > 0 && (
              <p className="sup-muted-note">一共跑了 {iterations.length} 轮，点「查看每一轮」可以回看每一轮做了什么。</p>
            )}
            {showTimeline && iterations.length > 0 && (
              <ol className="sup-goal-timeline">
                {iterations
                  .slice()
                  .sort((a, b) => b.n - a.n)
                  .map(iteration => (
                    <GoalIterationRow
                      key={iteration.n}
                      iteration={iteration}
                      expanded={expandedRound === iteration.n}
                      goalRunning={shownGoal?.state === 'running'}
                      onToggleExpand={() => setExpandedRound(prev => (prev === iteration.n ? null : iteration.n))}
                      onOpenTask={onOpenTask}
                    />
                  ))}
              </ol>
            )}
          </section>
        )}

        {showForm && (
          <section className="sup-card sup-goal-form-card" aria-label="描述你想要的结果">
            <div className="sup-card-head">
              <h4>描述你想要的结果</h4>
              <span className="sup-card-hint">会一轮一轮地改、验证，直到达成</span>
            </div>
            <form
              className="sup-goal-form"
              onSubmit={event => {
                void handleStart(event)
              }}
            >
              <label htmlFor="sup-goal-outcome" className="sr-only">描述你想要的结果</label>
              <textarea
                id="sup-goal-outcome"
                aria-label="描述你想要的结果"
                placeholder="例如：首页加载时间降到 1 秒以内，并且所有测试通过"
                rows={4}
                value={outcome}
                disabled={readOnly || locked || creating}
                onChange={e => setOutcome(e.target.value)}
              />
              {/* N25: while a draft exists the owner can see it is kept on this device. */}
              {outcome.trim() && (
                <p className="sup-draft-hint" role="status">草稿已自动保存，刷新页面也不会丢；点「开始」后清除。</p>
              )}
              <div className="sup-goal-form-row">
                <div className="sup-goal-budget-row" role="group" aria-label="运行方式">
                  <div className="sup-goal-budget-tabs" role="radiogroup" aria-label="按轮数或按时间">
                    <button
                      type="button"
                      role="radio"
                      aria-checked={budgetKind === 'rounds'}
                      className={`sup-goal-segment-btn ${budgetKind === 'rounds' ? 'is-active' : ''}`}
                      disabled={readOnly || locked || creating}
                      onClick={() => setBudgetKind('rounds')}
                    >
                      按轮数
                    </button>
                    <button
                      type="button"
                      role="radio"
                      aria-checked={budgetKind === 'duration'}
                      className={`sup-goal-segment-btn ${budgetKind === 'duration' ? 'is-active' : ''}`}
                      disabled={readOnly || locked || creating}
                      onClick={() => setBudgetKind('duration')}
                    >
                      按时间
                    </button>
                  </div>

                  {budgetKind === 'rounds' ? (
                    <div className="sup-form-field sup-goal-rounds-field">
                      <label htmlFor="sup-goal-max-rounds">最多尝试几轮</label>
                      <input
                        id="sup-goal-max-rounds"
                        aria-label="最多尝试几轮"
                        type="number"
                        min={MIN_MAX_ROUNDS}
                        max={MAX_MAX_ROUNDS}
                        step={1}
                        value={maxRounds}
                        disabled={readOnly || locked || creating}
                        onChange={e => setMaxRounds(e.target.value)}
                      />
                    </div>
                  ) : (
                    <div className="sup-goal-duration-picker">
                      <div className="sup-goal-duration-presets" role="group" aria-label="运行时长">
                        {DURATION_PRESETS.map(preset => (
                          <button
                            key={preset.minutes}
                            type="button"
                            aria-pressed={durationPreset === preset.minutes}
                            className={`sup-goal-preset-btn ${durationPreset === preset.minutes ? 'is-active' : ''}`}
                            disabled={readOnly || locked || creating}
                            onClick={() => setDurationPreset(preset.minutes)}
                          >
                            {preset.label}
                          </button>
                        ))}
                        <button
                          type="button"
                          aria-pressed={durationPreset === 'custom'}
                          className={`sup-goal-preset-btn ${durationPreset === 'custom' ? 'is-active' : ''}`}
                          disabled={readOnly || locked || creating}
                          onClick={() => setDurationPreset('custom')}
                        >
                          自定义（分钟）
                        </button>
                      </div>
                      {durationPreset === 'custom' && (
                        <div className="sup-form-field sup-goal-custom-minutes">
                          <label htmlFor="sup-goal-duration-minutes">自定义时长（分钟）</label>
                          <input
                            id="sup-goal-duration-minutes"
                            aria-label="自定义时长（分钟）"
                            type="number"
                            min={MIN_DURATION_MINUTES}
                            max={MAX_DURATION_MINUTES}
                            step={1}
                            value={customMinutes}
                            disabled={readOnly || locked || creating}
                            onChange={e => setCustomMinutes(e.target.value)}
                          />
                        </div>
                      )}
                    </div>
                  )}
                </div>
              </div>

              <label className="sup-goal-continuous-check">
                <input
                  type="checkbox"
                  checked={continuousMode}
                  disabled={readOnly || locked || creating}
                  onChange={e => setContinuousMode(e.target.checked)}
                />
                <span>达成后继续找下一个改进（持续改进）</span>
              </label>

              <SupervisorRoleBar
                capabilities={capabilities}
                effectiveRoles={effectiveRoles}
                onChangeRole={onChangeRole}
                disabled={readOnly || locked || creating}
                apiCall={apiCall}
                workersData={workersData}
              />

              <SupervisorChecks
                apiCall={apiCall}
                repo={repo}
                onSummaryChange={handleChecksSummary}
                onSaved={onRefreshRepositories}
              />

              {checksMissing && (
                <p className="sup-checks-warning" role="status">
                  还没有设置自动检查，每一轮做完都会停下来请你检查。
                </p>
              )}

              {createError && (
                <div className="sup-banner sup-banner--error" role="alert">
                  <strong>没有开始成功</strong>
                  <span>{createError}</span>
                  {createErrorCode === 'executor_check_failed' && onOpenWorkers && (
                    <button type="button" className="sup-role-guidance-link" onClick={onOpenWorkers}>
                      去执行者页面测试
                    </button>
                  )}
                </div>
              )}

              <div className="sup-dispatch-footer">
                <span className="sup-dispatch-context-tag">
                  在这里改：<code>{repo.name}</code> / <code>{worktree.branch}</code>
                </span>
                <button
                  type="submit"
                  className="shell-button primary"
                  disabled={!outcome.trim() || creating || readOnly || locked}
                >
                  {creating ? '正在开始…' : '开始'}
                </button>
              </div>
              <p className="sup-goal-form-hint">会一轮一轮地改、验证，直到达成；需要你判断时会停下来问你。</p>
            </form>
          </section>
        )}

        <GoalHistory goals={finishedGoals} pinnedGoalId={pinnedGoalId} onSelect={handleSelectFinished} />
      </div>
    </div>
  )
}
