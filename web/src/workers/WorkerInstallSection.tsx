import type { Dispatch, SetStateAction } from 'react'
import type { Problem, Worker } from './types'

export function WorkerInstallSection({
  worker,
  installEnabled,
  isConfirmingInstall,
  isInstalling,
  copiedCommand,
  copyFailure,
  setConfirmInstallId,
  setActionProblem,
  installWorker,
  copyCommand,
}: {
  worker: Worker
  installEnabled: boolean
  isConfirmingInstall: boolean
  isInstalling: boolean
  copiedCommand: string
  copyFailure: string
  setConfirmInstallId: Dispatch<SetStateAction<string>>
  setActionProblem: Dispatch<SetStateAction<Problem | null>>
  installWorker: (worker: Worker) => Promise<void>
  copyCommand: (text: string, origin?: HTMLElement | null) => Promise<void>
}) {
  return (
    <>
      {worker.install_supported && installEnabled && worker.install_command ? (
        <div className="worker-install-section">
          {!isConfirmingInstall ? (
            <div className="worker-install-action">
              <button
                type="button"
                className="guard-btn guard-btn-small"
                onClick={() => { setConfirmInstallId(worker.id); setActionProblem(null) }}
              >
                安装
              </button>
            </div>
          ) : (
            <div className="guard-inline-confirm" role="group" aria-label={`确认安装 ${worker.label}`}>
              <div className="worker-install-confirm-text">
                <p>将从官方渠道下载并安装 {worker.label}，大约需要几分钟，期间请保持页面打开。</p>
                <details className="worker-command-details">
                  <summary>查看将运行的命令</summary>
                  <code className="worker-code">{worker.install_command}</code>
                </details>
              </div>
              <div className="guard-inline-confirm-actions">
                <button
                  type="button"
                  className="guard-btn guard-btn-small"
                  disabled={isInstalling}
                  onClick={() => setConfirmInstallId('')}
                >
                  取消
                </button>
                <button
                  type="button"
                  className="guard-btn guard-btn-small guard-btn-primary"
                  disabled={isInstalling}
                  onClick={() => { void installWorker(worker) }}
                >
                  {isInstalling ? '安装中…' : '确认安装'}
                </button>
              </div>
            </div>
          )}
        </div>
      ) : worker.install_command ? (
        <div className="worker-command-box">
          <p className="guard-sub">在运行 Conveyor 的电脑上打开终端，运行下面这条命令安装：</p>
          <div className="worker-command-row">
            <code className="worker-code">{worker.install_command}</code>
            <button
              type="button"
              className="guard-btn guard-btn-small"
              onClick={event => { void copyCommand(worker.install_command!, event.currentTarget) }}
            >
              {copiedCommand === worker.install_command ? '已复制' : '复制'}
            </button>
          </div>
          {copyFailure === worker.install_command && (
            <p role="alert" className="guard-feedback guard-feedback-error">复制没有成功，请选中后手动复制。</p>
          )}
        </div>
      ) : (
        <div className="worker-manual-hint">
          <p className="guard-sub">{worker.id === 'agy' ? '请从 Antigravity 官方渠道安装' : '需要手动安装，暂时没有一键安装'}</p>
        </div>
      )}
    </>
  )
}
