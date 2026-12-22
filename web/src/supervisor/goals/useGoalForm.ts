import { type FormEvent, useCallback, useEffect, useState } from 'react'
import type { SupervisorChecksSummary } from '../../components/SupervisorChecks'
import { readGoalDraft, writeGoalDraft } from '../../components/supDrafts'
import type { RoleOverrides, SupervisorRepo, SupervisorRoleKey, SupervisorWorktree } from '../types'
import { goalChineseError } from './text'
import type { Goal } from './types'

const ROLE_KEYS: SupervisorRoleKey[] = ['analyst', 'implementer', 'reviewer']

export const DEFAULT_MAX_ROUNDS = 5
export const MIN_MAX_ROUNDS = 1
export const MAX_MAX_ROUNDS = 20
export const MIN_DURATION_MINUTES = 30
export const MAX_DURATION_MINUTES = 1440

function clampRounds(raw: string): number {
  const parsed = Number.parseInt(raw, 10)
  if (!Number.isFinite(parsed)) return DEFAULT_MAX_ROUNDS
  return Math.min(MAX_MAX_ROUNDS, Math.max(MIN_MAX_ROUNDS, parsed))
}

/**
 * 表单里填的东西。必须一直挂在 SupervisorGoals 上：表单会藏起来再出来（跑目标、开始新目标），
 * 填过的轮数 / 时间 / 持续改进都要还在。
 */
export function useGoalFormFields(repo: SupervisorRepo, contextKey: string) {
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
  return {
    checksMissing, handleChecksSummary,
    outcome, setOutcome,
    maxRounds, setMaxRounds,
    budgetKind, setBudgetKind,
    durationPreset, setDurationPreset,
    customMinutes, setCustomMinutes,
    continuousMode, setContinuousMode,
  }
}

export type GoalFormFields = ReturnType<typeof useGoalFormFields>

/** 「开始」：校验、拼请求、清草稿、重新读一遍目标。 */
export function useGoalStart({
  apiCall,
  repo,
  worktree,
  readOnly,
  locked,
  missing,
  effectiveRoles,
  fields,
  setFormRequested,
  refresh,
}: {
  apiCall: <T>(path: string, init?: RequestInit) => Promise<T>
  repo: SupervisorRepo
  worktree: SupervisorWorktree
  readOnly: boolean
  locked: boolean
  missing?: boolean
  effectiveRoles: RoleOverrides
  fields: GoalFormFields
  setFormRequested: (requested: boolean) => void
  refresh: () => Promise<void>
}) {
  const { outcome, setOutcome, maxRounds, budgetKind, durationPreset, customMinutes, continuousMode } = fields
  const [creating, setCreating] = useState(false)
  const [createError, setCreateError] = useState('')
  // When the start is rejected because the executor failed its pre-flight check, remember the
  // code so the error area can offer a shortcut to the 执行者 page.
  const [createErrorCode, setCreateErrorCode] = useState('')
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
  return { creating, createError, createErrorCode, handleStart }
}

export type GoalStart = ReturnType<typeof useGoalStart>
