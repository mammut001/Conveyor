import { useCallback, useState, type ReactNode } from 'react'
import type { WorkerCheck } from '../components/WorkersPanel'
import { ROLE_META, supCoordinatorLabel } from './labels'
import type {
  RoleOverrideEntry,
  RoleOverrides,
  SupervisorCapabilities,
  SupervisorExecutorInfo,
  SupervisorRoleKey,
  SupervisorWorkersData,
} from './types'

export function SupervisorRoleBar({
  capabilities,
  effectiveRoles,
  onChangeRole,
  onOpenWorkers,
  disabled,
  apiCall,
  workersData,
}: {
  capabilities: SupervisorCapabilities | null
  effectiveRoles: RoleOverrides
  onChangeRole: (role: SupervisorRoleKey, patch: Partial<RoleOverrideEntry>) => void
  onOpenWorkers?: () => void
  disabled?: boolean
  /** Runs POST /api/workers/pi/check for the inline 测试一下 link (optional). */
  apiCall?: <T>(path: string, init?: RequestInit) => Promise<T>
  /** Live workers payload from App.tsx; when present the Pi/pool badge reflects Pi's last 测试. */
  workersData?: SupervisorWorkersData
}) {
  const executors = capabilities?.executors || []
  // Pi (built-in) only serves 对话 and 任务, so it never appears here; say what the Supervisor needs instead.
  const noRoleExecutorReady = capabilities !== null && !executors.some(exec => exec.available)
  const coordinatorExec = capabilities?.coordinator?.executor || '当前主对话'
  const coordinatorModel = capabilities?.coordinator?.model || '默认模型'
  // The coordinator card shows the plain Chinese label; the raw executor code and model id are
  // technical detail (QA N29).
  const coordinatorLabel = supCoordinatorLabel(coordinatorExec)
  const coordinatorTech = [coordinatorExec, coordinatorModel].filter(Boolean).join(' · ')

  // Inline 测试一下: run it once and remember the result so the badge updates without a reload.
  // `undefined` = not overridden yet (read from workersData); `null`/value = the fresh result.
  const [piCheckOverride, setPiCheckOverride] = useState<WorkerCheck | null | undefined>(undefined)
  const [checkingPi, setCheckingPi] = useState(false)
  const piWorker = workersData?.workers?.find(w => w.id === 'pi') || null
  const piCheck = piCheckOverride !== undefined ? piCheckOverride : (piWorker?.last_check ?? null)
  const runPiCheck = useCallback(async () => {
    if (!apiCall) return
    setCheckingPi(true)
    try {
      const res = await apiCall<{ check?: WorkerCheck; workers?: Array<{ id: string; last_check?: WorkerCheck | null }> }>(
        '/api/workers/pi/check',
        { method: 'POST', body: JSON.stringify({}) },
      )
      const next = res?.check ?? res?.workers?.find(w => w.id === 'pi')?.last_check ?? null
      setPiCheckOverride(next ?? null)
    } catch {
      // Keep the previous badge; the owner can tap 测试一下 again.
    } finally {
      setCheckingPi(false)
    }
  }, [apiCall])

  const getExecutorInfo = (execName: string): SupervisorExecutorInfo | undefined =>
    executors.find(item => item.name === execName)

  const getRoleAvailability = (role: SupervisorRoleKey, selectedExecutor: string): { available: boolean; reason?: string } => {
    const execInfo = getExecutorInfo(selectedExecutor)
    const defaultRole = capabilities?.roles?.[role]
    if (execInfo) {
      return {
        available: execInfo.available,
        reason: execInfo.reason || (defaultRole?.executor === selectedExecutor ? defaultRole.reason : undefined),
      }
    }
    if (defaultRole && defaultRole.executor === selectedExecutor) {
      return { available: defaultRole.available, reason: defaultRole.reason }
    }
    return { available: Boolean(capabilities), reason: capabilities ? undefined : '能力元数据未就绪' }
  }

  return (
    <div className="sup-roles-panel" aria-label="谁来干活">
      {noRoleExecutorReady && (
        <p className="sup-role-guidance" role="status">
          {executors.some(exec => exec.name === 'pi')
            ? '内置 Pi 可以承担分析、改代码和检查，但需要先在「模型设置」里配置服务商密钥；配置完成前无法「开始执行」。'
            : '项目需要至少一个已就绪的执行者（执行者池、Pi、Claude Code、Antigravity 或 Command Code）。'}
          {onOpenWorkers && <> <button type="button" className="sup-role-guidance-link" onClick={onOpenWorkers}>去执行者页</button></>}
          {executors.find(exec => exec.name === 'pi' && !exec.available)?.reason && (
            <> {executors.find(exec => exec.name === 'pi')!.reason}</>
          )}
        </p>
      )}
      {!noRoleExecutorReady && (capabilities?.missing_search_tools?.length ?? 0) > 0 && (
        <p className="sup-role-guidance sup-search-tools-notice" role="status">
          这台服务器缺少代码搜索工具（ripgrep / fd），执行者只能整页读文件，用量会高很多。管理员可以运行：sudo apt-get install ripgrep fd-find
        </p>
      )}
      <div className="sup-roles-grid">
        <div className="sup-role-card sup-role-card--coordinator">
          <div className="sup-role-head">
            <span className="sup-role-title">讨论</span>
            <span className="sup-role-badge is-ok">先聊方案</span>
          </div>
          <div className="sup-role-Static">
            <strong>{coordinatorLabel}</strong>
            <small>用「模型设置」里的对话模型聊方案</small>
            <details className="sup-role-tech">
              <summary>技术详情</summary>
              <span>{coordinatorTech}</span>
            </details>
          </div>
        </div>

        {ROLE_META.map(({ key, label, hint }) => {
          const current = effectiveRoles[key]
          const status = getRoleAvailability(key, current.executor)
          const optionNames = new Set(executors.map(e => e.name))
          const extraOption = current.executor && !optionNames.has(current.executor) ? current.executor : null
          // When this role runs on Pi or the pool, the badge must be honest: 「已就绪」 only means
          // "installed", so derive it from Pi's last 测试 (once live workers data is available).
          const isPiOrPool = current.executor === 'pi' || current.executor === 'pool'
          const deriveFromCheck = Boolean(workersData) && isPiOrPool && status.available
          const checkOk = piCheck !== null && piCheck.ok === true
          const checkFailed = piCheck !== null && piCheck.ok === false
          let badgeNode: ReactNode
          if (deriveFromCheck && checkOk) {
            badgeNode = <span className="sup-role-badge is-ok">已测试可用</span>
          } else if (deriveFromCheck && checkFailed) {
            badgeNode = <span className="sup-role-badge is-err" title={piCheck!.message || '上次测试没有通过'}>上次测试失败</span>
          } else if (deriveFromCheck) {
            badgeNode = (
              <span className="sup-role-badge-wrap">
                <span className="sup-role-badge is-ok">已就绪</span>
                {apiCall && (
                  <button
                    type="button"
                    className="sup-role-test-link"
                    disabled={checkingPi || disabled}
                    onClick={() => { void runPiCheck() }}
                  >
                    {checkingPi ? '测试中…' : '测试一下'}
                  </button>
                )}
              </span>
            )
          } else {
            badgeNode = (
              <span className={`sup-role-badge ${status.available ? 'is-ok' : 'is-err'}`}>
                {status.available ? '已就绪' : '不可用'}
              </span>
            )
          }
          return (
            <div key={key} className={`sup-role-card ${!status.available ? 'is-unavailable' : ''}`}>
              <div className="sup-role-head">
                <label htmlFor={`sup-role-exec-${key}`} className="sup-role-title">{label}</label>
                {badgeNode}
              </div>
              <small className="sup-role-hint">{hint}</small>
              <select
                id={`sup-role-exec-${key}`}
                aria-label={`${label}执行器`}
                value={current.executor}
                disabled={disabled || (!executors.length && !extraOption)}
                onChange={e => {
                  const nextExec = e.target.value
                  const defaultRole = capabilities?.roles?.[key]
                  const nextModel = defaultRole && defaultRole.executor === nextExec ? (defaultRole.model || '') : ''
                  onChangeRole(key, { executor: nextExec, model: nextModel })
                }}
              >
                {extraOption && (
                  <option value={extraOption}>{extraOption}{!status.available ? '（不可用）' : ''}</option>
                )}
                {/* Unavailable executors are hidden unless this role currently uses them (then kept with the reason). */}
                {executors
                  .filter(exec => exec.available || exec.name === current.executor)
                  .map(exec => (
                    <option key={exec.name} value={exec.name}>
                      {exec.label || exec.name}{exec.name === 'pool' && exec.available ? '（推荐）' : ''}{!exec.available ? '（不可用）' : ''}
                    </option>
                  ))}
                {!extraOption && executors.length === 0 && (
                  <option value="">未配置执行器</option>
                )}
              </select>
              {!status.available && status.reason && (
                <small className="sup-role-reason" role="status">{status.reason}</small>
              )}
            </div>
          )
        })}
      </div>

      <details className="sup-role-advanced">
        <summary>高级设置</summary>
        <div className="sup-role-advanced-body">
          <div className="sup-model-overrides-grid">
            {ROLE_META.map(({ key, label }) => {
              const current = effectiveRoles[key]
              const execInfo = getExecutorInfo(current.executor)
              const fetchedModels = execInfo?.models && execInfo.models.length > 0 ? execInfo.models : null
              return (
                <div key={key} className="sup-form-field">
                  <label htmlFor={`sup-role-model-${key}`}>{label}模型（{current.executor || '未选'}）</label>
                  {fetchedModels ? (
                    <select
                      id={`sup-role-model-${key}`}
                      aria-label={`${label}模型`}
                      value={current.model}
                      disabled={disabled}
                      onChange={e => onChangeRole(key, { model: e.target.value })}
                    >
                      <option value="">默认模型{capabilities?.roles?.[key]?.model ? `（${capabilities.roles[key].model}）` : ''}</option>
                      {fetchedModels.map(m => (
                        <option key={m.id} value={m.id}>{m.name || m.id}</option>
                      ))}
                    </select>
                  ) : (
                    <input
                      id={`sup-role-model-${key}`}
                      aria-label={`${label}模型`}
                      type="text"
                      placeholder={capabilities?.roles?.[key]?.model ? `默认：${capabilities.roles[key].model}` : '留空使用默认模型，或输入模型名称'}
                      value={current.model}
                      disabled={disabled}
                      onChange={e => onChangeRole(key, { model: e.target.value })}
                    />
                  )}
                </div>
              )
            })}
          </div>
        </div>
      </details>
    </div>
  )
}
