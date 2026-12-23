import { formatAgo, formatResetIn, windowName } from './format'
import type { Worker } from './types'

export function UsageBlock({ worker }: { worker: Worker }) {
  const usage = worker.usage
  if (!usage) return null
  const limit = worker.threshold_percent ?? 95
  if (!usage.available || usage.windows.length === 0) {
    return <p className="worker-usage-unavailable guard-sub">实时用量不可用，额度用完时自动切换</p>
  }
  return (
    <div className="worker-usage" role="group" aria-label={`${worker.label} 用量`}>
      {usage.windows.map(w => {
        const pct = Math.max(0, Math.min(100, Math.round(w.used_percent)))
        const tone = w.used_percent >= limit ? 'is-over' : w.used_percent >= limit - 15 ? 'is-warn' : 'is-ok'
        const reset = formatResetIn(w.resets_at)
        return (
          <div className="usage-row" key={w.name}>
            <span className="usage-label">{windowName(w.name)} <b>{pct}%</b></span>
            <div
              className={`usage-bar ${tone}`}
              role="progressbar"
              aria-label={`${windowName(w.name)}用量`}
              aria-valuemin={0}
              aria-valuemax={100}
              aria-valuenow={pct}
            >
              <span className="usage-fill" style={{ width: `${pct}%` }} />
              <i className="usage-limit" style={{ left: `${Math.min(100, limit)}%` }} aria-hidden="true" />
            </div>
            <span className="usage-reset">{reset}</span>
          </div>
        )
      })}
      <p className="worker-usage-meta guard-sub">
        {usage.plan ? `套餐：${usage.plan}` : ''}
        {usage.plan && usage.fetched_at ? ' · ' : ''}
        {formatAgo(usage.fetched_at)}
      </p>
    </div>
  )
}
