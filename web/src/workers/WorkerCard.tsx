import { memo, type Dispatch, type DragEvent as ReactDragEvent, type PointerEvent as ReactPointerEvent, type SetStateAction } from 'react'
import { PiProviderBox } from './PiProviderBox'
import { ThresholdControl } from './ThresholdControl'
import { UsageBlock } from './UsageBlock'
import { WorkerCheckAction, WorkerCheckResult } from './WorkerCheckAction'
import { WorkerRoleChip, WorkerStatusChip } from './WorkerChips'
import { WorkerCoolingBox } from './WorkerCoolingBox'
import { WorkerInstallSection } from './WorkerInstallSection'
import { WorkerLoginBox } from './WorkerLoginBox'
import { WorkerModelBox } from './WorkerModelBox'
import { humanCoolingReason } from './format'
import type { LoginSessionState, Problem, Worker, WorkerModelsData } from './types'

export const WorkerCard = memo(function WorkerCard({
  worker,
  index,
  workers,
  activeWorkerId,
  installEnabled,
  isDragged,
  dropClass,
  dragDy,
  cardRef,
  confirmInstallId,
  installingId,
  resettingId,
  installOutput,
  loginSessions,
  checkingId,
  savingThresholdId,
  copiedCommand,
  copyFailure,
  startingLoginId,
  workerModels,
  modelStatus,
  modelFilter,
  savingModelId,
  savedModelTickId,
  onHandleDragStart,
  endDrag,
  onHandlePointerDown,
  toggleWorker,
  moveWorker,
  runCheck,
  saveThreshold,
  setConfirmInstallId,
  setActionProblem,
  installWorker,
  copyCommand,
  startLogin,
  cancelLogin,
  submitCode,
  setLoginSessions,
  setModelFilter,
  loadModels,
  setWorkerModel,
  resetQuota,
}: {
  worker: Worker
  index: number
  workers: Worker[]
  activeWorkerId: string | null
  installEnabled: boolean
  isDragged: boolean
  dropClass: string
  dragDy: number
  cardRef: (el: HTMLLIElement | null) => void
  confirmInstallId: string
  installingId: string
  resettingId: string
  installOutput: Record<string, { ok: boolean; output: string }>
  loginSessions: Record<string, LoginSessionState>
  checkingId: string
  savingThresholdId: string
  copiedCommand: string
  copyFailure: string
  startingLoginId: string
  workerModels: Record<string, WorkerModelsData>
  modelStatus: Record<string, 'loading' | 'failed'>
  modelFilter: Record<string, string>
  savingModelId: string
  savedModelTickId: string
  onHandleDragStart: (event: ReactDragEvent, id: string) => void
  endDrag: () => void
  onHandlePointerDown: (event: ReactPointerEvent, id: string) => void
  toggleWorker: (id: string) => void
  moveWorker: (index: number, direction: -1 | 1) => void
  runCheck: (workerId: string) => Promise<void>
  saveThreshold: (id: string, percent: number) => Promise<void>
  setConfirmInstallId: Dispatch<SetStateAction<string>>
  setActionProblem: Dispatch<SetStateAction<Problem | null>>
  installWorker: (worker: Worker) => Promise<void>
  copyCommand: (text: string, origin?: HTMLElement | null) => Promise<void>
  startLogin: (workerId: string) => Promise<void>
  cancelLogin: (workerId: string) => Promise<void>
  submitCode: (workerId: string) => Promise<void>
  setLoginSessions: Dispatch<SetStateAction<Record<string, LoginSessionState>>>
  setModelFilter: Dispatch<SetStateAction<Record<string, string>>>
  loadModels: (workerId: string, force?: boolean) => Promise<void>
  setWorkerModel: (workerId: string, model: string | null) => Promise<void>
  resetQuota: (id: string) => Promise<void>
}) {
  const pv = [worker.version, worker.path].filter(Boolean).join(' · ')
  const isConfirmingInstall = confirmInstallId === worker.id
  const isInstalling = installingId === worker.id
  const isResetting = resettingId === worker.id
  const out = installOutput[worker.id]
  const session = loginSessions[worker.id]
  const cooling = worker.quota?.state === 'cooling'
  const coolingReason = humanCoolingReason(worker.quota?.reason ?? null)
  const showUsage = worker.installed && Boolean(worker.usage)
  const showThreshold = worker.installed && typeof worker.threshold_percent === 'number' && worker.usage?.available === true && (worker.usage?.windows?.length ?? 0) > 0
  // 测试：装好的执行者都能测；测不了的（kind: unsupported）不显示按钮。
  const check = worker.last_check ?? null
  const isChecking = checkingId === worker.id
  const showCheckButton = worker.installed && check?.kind !== 'unsupported'
  const hasBody =
    !worker.installed ||
    Boolean(worker.installed && worker.models_supported) ||
    (Boolean(worker.login_supported) && (worker.auth === 'needs_login' || worker.auth === 'unknown')) ||
    Boolean(session) ||
    worker.auth === 'needs_login' ||
    worker.id === 'pi' ||
    cooling ||
    showUsage ||
    showThreshold ||
    Boolean(out)
  return (
    <li
      ref={cardRef}
      className={`worker-card ${activeWorkerId === worker.id ? 'is-active' : ''} ${isDragged ? 'is-dragged' : ''} ${dropClass}`}
      style={isDragged && dragDy ? { transform: `translateY(${dragDy}px)` } : undefined}
      aria-label={worker.label}
    >
      <div className="worker-card-head">
        <div className="worker-meta">
          <span
            className="worker-drag-handle"
            draggable
            role="img"
            aria-label={`拖动调整 ${worker.label} 的顺序`}
            title="按住拖动，调整优先级"
            onDragStart={event => onHandleDragStart(event, worker.id)}
            onDragEnd={endDrag}
            onPointerDown={event => onHandlePointerDown(event, worker.id)}
          >
            ⠿
          </span>
          <span className="worker-priority" title={`优先级第 ${index + 1}`}>#{index + 1}</span>
          <strong className="worker-label">{worker.label}</strong>
          <WorkerStatusChip worker={worker} />
          <WorkerRoleChip worker={worker} activeWorkerId={activeWorkerId} />
        </div>
        <div className="worker-controls">
          <label className="worker-toggle" title={worker.enabled ? '已启用，参与轮换' : '已停用，不参与轮换'}>
            <input
              type="checkbox"
              checked={worker.enabled}
              onChange={() => toggleWorker(worker.id)}
              aria-label={`启用 ${worker.label}`}
            />
            <span className="worker-toggle-slider" aria-hidden="true" />
            <span className="worker-toggle-text">{worker.enabled ? '已启用' : '已停用'}</span>
          </label>
          <div className="worker-order-btns" role="group" aria-label={`${worker.label} 顺序调整`}>
            <button
              type="button"
              className="guard-btn guard-btn-small worker-order-btn"
              disabled={index === 0}
              aria-label={`上移 ${worker.label}`}
              onClick={() => moveWorker(index, -1)}
            >
              <span aria-hidden="true">↑</span> 上移
            </button>
            <button
              type="button"
              className="guard-btn guard-btn-small worker-order-btn"
              disabled={index === workers.length - 1}
              aria-label={`下移 ${worker.label}`}
              onClick={() => moveWorker(index, 1)}
            >
              <span aria-hidden="true">↓</span> 下移
            </button>
          </div>
          {worker.installed && (
            <WorkerCheckAction
              worker={worker}
              check={check}
              isChecking={isChecking}
              showCheckButton={showCheckButton}
              runCheck={runCheck}
            />
          )}
        </div>
      </div>

      {worker.installed && check !== null && check.ok === false && (
        <WorkerCheckResult check={check} />
      )}

      {pv && (
        <details className="guard-tech-details worker-tech">
          <summary>技术详情</summary>
          <span className="guard-tech worker-path-version">{pv}</span>
        </details>
      )}

      {hasBody && (
        <div className="worker-body">
          {(showUsage || showThreshold) && (
            <div className="worker-usage-section">
              <UsageBlock worker={worker} />
              {showThreshold && (
                <ThresholdControl
                  worker={worker}
                  saving={savingThresholdId === worker.id}
                  onSave={saveThreshold}
                />
              )}
            </div>
          )}

          {!worker.installed && (
            <WorkerInstallSection
              worker={worker}
              installEnabled={installEnabled}
              isConfirmingInstall={isConfirmingInstall}
              isInstalling={isInstalling}
              copiedCommand={copiedCommand}
              copyFailure={copyFailure}
              setConfirmInstallId={setConfirmInstallId}
              setActionProblem={setActionProblem}
              installWorker={installWorker}
              copyCommand={copyCommand}
            />
          )}

          {out && (
            <details className="worker-details" open>
              <summary>详情</summary>
              <pre className="worker-pre">{out.output}</pre>
            </details>
          )}

          {worker.installed && (worker.login_supported || session) && (worker.auth === 'needs_login' || worker.auth === 'unknown' || session) && (
            <WorkerLoginBox
              worker={worker}
              session={session}
              startingLoginId={startingLoginId}
              startLogin={startLogin}
              cancelLogin={cancelLogin}
              submitCode={submitCode}
              setLoginSessions={setLoginSessions}
            />
          )}

          {worker.installed && worker.id !== 'pi' && !worker.login_supported && !session && worker.auth === 'needs_login' && (
            <div className="worker-login-box">
              <p className="guard-sub">在运行 Conveyor 的电脑上打开终端，运行下面这条命令并按提示在浏览器登录，完成后点「重新检测」：</p>
              {worker.login_command && (
                <div className="worker-command-row">
                  <code className="worker-code">{worker.login_command}</code>
                  <button
                    type="button"
                    className="guard-btn guard-btn-small"
                    onClick={event => { void copyCommand(worker.login_command!, event.currentTarget) }}
                  >
                    {copiedCommand === worker.login_command ? '已复制' : '复制'}
                  </button>
                </div>
              )}
              {copyFailure === worker.login_command && (
                <p role="alert" className="guard-feedback guard-feedback-error">复制没有成功，请选中后手动复制。</p>
              )}
            </div>
          )}

          {worker.installed && <PiProviderBox worker={worker} />}

          <WorkerModelBox
            worker={worker}
            workerModels={workerModels}
            modelStatus={modelStatus}
            modelFilter={modelFilter}
            setModelFilter={setModelFilter}
            savingModelId={savingModelId}
            savedModelTickId={savedModelTickId}
            loadModels={loadModels}
            setWorkerModel={setWorkerModel}
          />

          {worker.installed && cooling && (
            <WorkerCoolingBox
              worker={worker}
              coolingReason={coolingReason}
              isResetting={isResetting}
              resetQuota={resetQuota}
            />
          )}
        </div>
      )}
    </li>
  )
})
