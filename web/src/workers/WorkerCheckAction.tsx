import { formatCheckAgo, formatWorkerCheckTarget } from './format'
import type { Worker, WorkerCheck } from './types'

export function WorkerCheckAction({
  worker,
  check,
  isChecking,
  showCheckButton,
  runCheck,
}: {
  worker: Worker
  check: WorkerCheck | null
  isChecking: boolean
  showCheckButton: boolean
  runCheck: (workerId: string) => Promise<void>
}) {
  return (
    <div className="worker-check-action">
      {isChecking && <span className="guard-sub worker-check-running" role="status">正在测试…</span>}
      {!isChecking && check === null && <span className="guard-sub worker-check-none">还没测试过</span>}
      {!isChecking && check !== null && check.ok === true && (
        <span className="worker-check-ok" role="status" title={formatCheckAgo(check.checked_at) || undefined}>
          可以用 · {formatWorkerCheckTarget(check, worker.provider)}
        </span>
      )}
      {!isChecking && check !== null && check.ok === null && (
        <span className="guard-sub worker-check-none">{check.message || '这个执行者暂时不能测试。'}</span>
      )}
      {showCheckButton && (
        <button
          type="button"
          className="guard-btn guard-btn-small worker-check-btn"
          disabled={isChecking}
          aria-busy={isChecking || undefined}
          title={isChecking ? '最多等 45 秒' : undefined}
          onClick={() => { void runCheck(worker.id) }}
        >
          {isChecking ? '正在测试…' : '测试'}
        </button>
      )}
    </div>
  )
}

export function WorkerCheckResult({ check }: { check: WorkerCheck }) {
  return (
    <div className="worker-check-result">
      <div className="worker-check-failed" role="alert">
        <span className="worker-check-failed-msg">{check.message || '这次测试没有通过。'}</span>
        {check.detail && (
          <details className="guard-tech-details">
            <summary>技术细节</summary>
            <span className="guard-tech">{check.detail}</span>
          </details>
        )}
      </div>
    </div>
  )
}
