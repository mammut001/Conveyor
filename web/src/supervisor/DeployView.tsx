import { formatShortTime, shortSha } from './format'
import {
  DEPLOY_STAGE_ORDER,
  supPrStatusLabel,
  supStageLabel,
  supStateLabel,
} from './labels'
import type {
  DeploymentStageKey,
  SupervisorCapabilities,
  SupervisorDeployment,
  SupervisorRepo,
  SupervisorTask,
  SupervisorWorktree,
} from './types'

export function MachineIcon({ kind }: { kind: 'laptop' | 'network' | 'server' }) {
  if (kind === 'laptop') {
    return (
      <svg className="sup-machine-icon" width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
        <rect x="4" y="5" width="16" height="11" rx="2" />
        <path d="M2.5 19h19" />
        <path d="M9.5 10l-1.5 1.5 1.5 1.5M14.5 10l1.5 1.5-1.5 1.5" />
      </svg>
    )
  }
  if (kind === 'network') {
    return (
      <svg className="sup-machine-icon" width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
        <circle cx="7" cy="12" r="2.2" />
        <circle cx="12" cy="7" r="2.2" />
        <circle cx="17" cy="12" r="2.2" />
        <circle cx="12" cy="17" r="2.2" />
        <path d="M8.8 10.5l1.6-1.8M13.6 8.7l1.6 1.8M15.2 13.5l-1.6 1.8M10.4 15.3l-1.6-1.8" />
      </svg>
    )
  }
  return (
    <svg className="sup-machine-icon" width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <rect x="4" y="4" width="16" height="7" rx="1.8" />
      <rect x="4" y="13" width="16" height="7" rx="1.8" />
      <circle cx="8" cy="7.5" r="0.9" fill="currentColor" />
      <circle cx="8" cy="16.5" r="0.9" fill="currentColor" />
      <path d="M12 7.5h5M12 16.5h5" />
    </svg>
  )
}

export function resolveStageStatus(deployment: SupervisorDeployment | null, stageKey: DeploymentStageKey): {
  status: string
  detail?: string
  started_at?: string
  finished_at?: string
} {
  if (!deployment) return { status: 'unknown' }
  const matched = (deployment.stages || []).find(s => s.stage === stageKey)
  if (matched && matched.status) {
    return {
      status: matched.status,
      detail: matched.detail,
      started_at: matched.started_at,
      finished_at: matched.finished_at,
    }
  }
  // Never infer completed/success for missing or unrecorded stages.
  if (deployment.stage === stageKey && deployment.status) {
    return { status: deployment.status }
  }
  return { status: 'unknown' }
}

export function stageTone(status: string): 'ok' | 'running' | 'failed' | 'pending' | 'unknown' {
  const key = (status || 'unknown').trim().toLowerCase()
  if (['completed', 'succeeded', 'ok', 'passed'].includes(key)) return 'ok'
  if (['running', 'in_progress', 'dispatched', 'claimed'].includes(key)) return 'running'
  if (['failed', 'error', 'cancelled', 'rejected'].includes(key)) return 'failed'
  if (['pending', 'queued', 'ready'].includes(key)) return 'pending'
  return 'unknown'
}

export function SupervisorDeployView({
  repo,
  worktree,
  selectedTask,
  capabilities,
  deployments,
  deployBusy,
  deployError,
  onStartDeploy,
}: {
  repo: SupervisorRepo | null
  worktree: SupervisorWorktree | null
  selectedTask: SupervisorTask | null
  capabilities: SupervisorCapabilities | null
  deployments: SupervisorDeployment[]
  deployBusy: boolean
  deployError: string
  onStartDeploy: () => void
}) {
  const activeDeployment = deployments[0] || null
  const deployCaps = capabilities?.deployment
  const canStart = Boolean(deployCaps?.configured && deployCaps?.can_start)

  const isUnconfigured = !deployCaps || !deployCaps.configured
  const unconfiguredPrimaryText = '尚未配置部署目标和传输流程'

  let disableReason = ''
  let technicalDetail = ''

  if (isUnconfigured) {
    disableReason = unconfiguredPrimaryText
    if (deployCaps?.reason && deployCaps.reason.trim() !== unconfiguredPrimaryText) {
      technicalDetail = deployCaps.reason.trim()
    }
  } else if (!deployCaps.can_start) {
    disableReason = deployCaps.reason?.trim() || '部署运行器当前处于不可用状态，暂不能发起部署。'
  } else if (!selectedTask) {
    disableReason = '请先在当前工作目录中选择或完成一项任务后再发起部署。'
  }

  const sourceMachine =
    activeDeployment?.source_machine?.trim()
    || deployCaps?.source_machine?.trim()
    || repo?.source_machine?.trim()
    || capabilities?.source_machine?.trim()
    || '未指定来源主机'

  const targetMachine =
    activeDeployment?.target_machine?.trim()
    || deployCaps?.target_machine?.trim()
    || '未指定目标服务器'

  const buildVersion = activeDeployment?.build_version?.trim() || '未知'
  const liveVersion = activeDeployment?.live_version?.trim() || '未知'
  const activeStageText = activeDeployment?.stage ? supStageLabel(activeDeployment.stage) : '未知'
  const deploymentRunning = Boolean(activeDeployment && ['running', 'queued', 'pending', 'in_progress'].includes((activeDeployment.status || '').toLowerCase()))

  const stageLogItems = (activeDeployment?.stages || []).filter(
    s => Boolean(s.detail || s.started_at || s.finished_at || (s.status && s.status !== 'unknown')),
  )

  return (
    <div className="sup-deploy-view" aria-label="部署视图">
      <div className="sup-deploy-header-card">
        <div>
          <h3>部署流水线</h3>
          <p className="sup-deploy-subtitle">
            来源：{sourceMachine} → Tailscale 传输通道 → 目标：{targetMachine}
          </p>
        </div>
        <div className="sup-deploy-cta-group">
          {canStart ? (
            <button
              type="button"
              className="shell-button primary"
              disabled={deployBusy || !selectedTask || deploymentRunning}
              onClick={onStartDeploy}
            >
              {deployBusy ? '正在启动部署…' : deploymentRunning ? '部署进行中…' : '开始部署'}
            </button>
          ) : (
            <button type="button" className="shell-button" disabled aria-disabled="true">
              部署不可用
            </button>
          )}
        </div>
      </div>

      {disableReason && (
        <div className="sup-banner sup-banner--muted" role="status">
          <div className="sup-banner-text">
            <strong>当前无法启动部署</strong>
            <span>{disableReason}</span>
          </div>
          {technicalDetail && (
            <details className="sup-tech-details sup-deploy-tech-details">
              <summary className="sup-tech-summary">
                <span>技术诊断信息（运维查看）</span>
              </summary>
              <div className="sup-tech-body">
                <code>{technicalDetail}</code>
              </div>
            </details>
          )}
        </div>
      )}

      {deployError && (
        <div className="sup-banner sup-banner--error" role="alert">
          <strong>部署请求失败</strong>
          <span>{deployError}</span>
        </div>
      )}

      {activeDeployment?.error && (
        <div className="sup-banner sup-banner--error" role="alert">
          <strong>部署阶段执行失败</strong>
          <span>{activeDeployment.error}</span>
        </div>
      )}

      <div className="sup-topology-card" role="region" aria-label="部署拓扑与传输路径">
        <div className="sup-topology-node">
          <div className="sup-topology-icon-wrap">
            <MachineIcon kind="laptop" />
          </div>
          <strong>{sourceMachine}</strong>
          <small>来源构建机</small>
          <span className="sup-topology-meta">构建版本：{shortSha(buildVersion) || buildVersion}</span>
        </div>

        <div className="sup-topology-connector" aria-hidden="true">
          <span className="sup-topology-line" />
        </div>

        <div className="sup-topology-node sup-topology-node--transport">
          <div className="sup-topology-icon-wrap">
            <MachineIcon kind="network" />
          </div>
          <strong>Tailscale</strong>
          <small>私有网络连接与传输</small>
        </div>

        <div className="sup-topology-connector" aria-hidden="true">
          <span className="sup-topology-line" />
        </div>

        <div className="sup-topology-node">
          <div className="sup-topology-icon-wrap">
            <MachineIcon kind="server" />
          </div>
          <strong>{targetMachine}</strong>
          <small>目标服务器</small>
          <span className="sup-topology-meta">当前线上：{shortSha(liveVersion) || liveVersion}</span>
        </div>
      </div>

      <ol className="sup-stage-stepper" aria-label="部署五阶段状态">
        {DEPLOY_STAGE_ORDER.map((item, idx) => {
          const resolved = resolveStageStatus(activeDeployment, item.key)
          const tone = stageTone(resolved.status)
          const isCurrent = activeDeployment?.stage === item.key
          return (
            <li
              key={item.key}
              className={`sup-stage-step sup-stage-step--${tone} ${isCurrent ? 'is-active-stage' : ''}`}
              data-stage={item.key}
              data-status={resolved.status}
            >
              <div className="sup-stage-step-indicator">
                <span className="sup-stage-step-num">{idx + 1}</span>
                <span className="sup-stage-step-status">{supStateLabel(resolved.status)}</span>
              </div>
              <strong className="sup-stage-step-label">{item.label}</strong>
              {resolved.detail && <small className="sup-stage-step-detail">{resolved.detail}</small>}
            </li>
          )
        })}
      </ol>

      <div className="sup-deploy-meta-grid">
        <div className="sup-meta-card">
          <h4>本次部署上下文</h4>
          <div className="sup-kv-list">
            <div><span>仓库</span><strong>{repo?.name || '未选'}</strong></div>
            <div><span>工作目录</span><strong>{worktree?.branch || '未选'}</strong></div>
            <div><span>关联任务</span><strong>{selectedTask?.id || activeDeployment?.task_id || '无'}</strong></div>
            <div><span>当前阶段</span><strong>{activeStageText}</strong></div>
            <div><span>总体状态</span><strong>{activeDeployment ? supStateLabel(activeDeployment.status) : '未开始'}</strong></div>
          </div>
        </div>

        <div className="sup-meta-card">
          <h4>版本与状态边界</h4>
          <div className="sup-kv-list">
            <div><span>构建版本</span><code>{buildVersion}</code></div>
            <div><span>线上版本</span><code>{liveVersion}</code></div>
            <div><span>任务完成状态</span><strong>{selectedTask ? supStateLabel(selectedTask.state) : '未执行'}</strong></div>
            <div><span>PR 合并状态</span><strong>{supPrStatusLabel(selectedTask?.metadata?.pr_status)}</strong></div>
            <div><span>生产部署状态</span><strong>{activeDeployment ? supStateLabel(activeDeployment.status) : '未部署'}</strong></div>
          </div>
          <p className="sup-separation-note">
            状态说明：任务完成 ≠ PR 已合并 ≠ 已部署上线。缺失或未上报的阶段保持「未知」，不会推断为成功。
          </p>
        </div>
      </div>

      <details className="sup-tech-details sup-deploy-logs">
        <summary className="sup-tech-summary">
          <span>查看阶段日志与详情（可选展开）</span>
          <span className="sup-tech-meta">{stageLogItems.length ? `${stageLogItems.length} 个阶段记录` : '暂无记录'}</span>
        </summary>
        <div className="sup-tech-body">
          {stageLogItems.length === 0 ? (
            <p className="sup-muted-note">暂无阶段日志输出。</p>
          ) : (
            <ul className="sup-stage-log-list">
              {DEPLOY_STAGE_ORDER.map(stageMeta => {
                const info = resolveStageStatus(activeDeployment, stageMeta.key)
                if (info.status === 'unknown' && !info.detail && !info.started_at && !info.finished_at) return null
                return (
                  <li key={stageMeta.key} className="sup-stage-log-item">
                    <div className="sup-stage-log-head">
                      <strong>{stageMeta.label}（{stageMeta.key}）</strong>
                      <span>{supStateLabel(info.status)}</span>
                      {info.started_at && <time>{formatShortTime(info.started_at)}</time>}
                    </div>
                    {info.detail && <pre className="sup-exec-output">{info.detail}</pre>}
                  </li>
                )
              })}
            </ul>
          )}
        </div>
      </details>
    </div>
  )
}
