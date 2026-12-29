import type { ApiCall } from '../../http/request'
import SupervisorChecks from '../../components/SupervisorChecks'
import { SupervisorRoleBar } from '../RoleBar'
import type {
  RoleOverrideEntry,
  RoleOverrides,
  SupervisorCapabilities,
  SupervisorRepo,
  SupervisorRoleKey,
  SupervisorWorkersData,
  SupervisorWorktree,
} from '../types'
import {
  MAX_DURATION_MINUTES,
  MAX_MAX_ROUNDS,
  MIN_DURATION_MINUTES,
  MIN_MAX_ROUNDS,
  type GoalFormFields,
  type GoalStart,
} from './useGoalForm'

const DURATION_PRESETS: Array<{ label: string; minutes: 60 | 180 | 600 }> = [
  { label: '1 小时', minutes: 60 },
  { label: '3 小时', minutes: 180 },
  { label: '10 小时', minutes: 600 },
]

export default function GoalForm({
  apiCall,
  repo,
  worktree,
  readOnly,
  locked,
  capabilities,
  effectiveRoles,
  onChangeRole,
  workersData,
  onRefreshRepositories,
  onOpenWorkers,
  fields,
  start,
}: {
  apiCall: ApiCall
  repo: SupervisorRepo
  worktree: SupervisorWorktree
  readOnly: boolean
  locked: boolean
  capabilities: SupervisorCapabilities | null
  effectiveRoles: RoleOverrides
  onChangeRole: (role: SupervisorRoleKey, patch: Partial<RoleOverrideEntry>) => void
  workersData?: SupervisorWorkersData
  onRefreshRepositories?: () => void
  onOpenWorkers?: () => void
  fields: GoalFormFields
  start: GoalStart
}) {
  const {
    checksMissing, handleChecksSummary,
    outcome, setOutcome,
    maxRounds, setMaxRounds,
    budgetKind, setBudgetKind,
    durationPreset, setDurationPreset,
    customMinutes, setCustomMinutes,
    continuousMode, setContinuousMode,
  } = fields
  const { creating, createError, createErrorCode, handleStart } = start
  return (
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
  )
}
