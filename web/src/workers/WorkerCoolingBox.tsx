import { formatRelativeTime } from './format'
import type { Worker } from './types'

export function WorkerCoolingBox({
  worker,
  coolingReason,
  isResetting,
  resetQuota,
}: {
  worker: Worker
  coolingReason: { text: string; raw: string | null }
  isResetting: boolean
  resetQuota: (id: string) => Promise<void>
}) {
  return (
    <div className="worker-cooling-box">
      <div className="worker-cooling-row">
        <div className="worker-cooling-info">
          <span className="guard-sub">预计恢复时间：{formatRelativeTime(worker.quota.reset_at)}</span>
          {coolingReason.text && <span className="guard-sub worker-cooling-reason">{coolingReason.text}</span>}
          {coolingReason.raw && (
            <details className="guard-tech-details">
              <summary>技术详情</summary>
              <span className="guard-tech">{coolingReason.raw}</span>
            </details>
          )}
        </div>
        <div className="worker-cooling-action">
          <button
            type="button"
            className="guard-btn guard-btn-small guard-btn-quiet worker-reset-btn"
            disabled={isResetting}
            onClick={() => { void resetQuota(worker.id) }}
          >
            {isResetting ? '处理中…' : '我已处理，立即重试'}
          </button>
          <span className="guard-sub">只会清掉这里的冷却标记；如果额度还没恢复，下一个任务还会失败。</span>
        </div>
      </div>
    </div>
  )
}
