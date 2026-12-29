import { describeSwitch, formatLogTime } from './format'
import type { SwitchLogEntry, Worker } from './types'

export function WorkersSummary({
  activeWorker,
  guide,
  logEntries,
  labelOf,
}: {
  activeWorker: Worker | null
  guide: string | null
  logEntries: SwitchLogEntry[]
  labelOf: (id: string | null) => string
}) {
  return (
    <section className="workers-summary" aria-label="当前使用情况">
      <p className="workers-active" role="status">
        <span>当前使用：{activeWorker ? activeWorker.label : '暂时没有可用的执行者'}</span>
      </p>
      {guide && <p className={`workers-guide ${guide.startsWith('第一步') ? 'is-first-step' : ''}`}>{guide}</p>}
      <details className="workers-switch-log">
        <summary>切换记录{logEntries.length ? `（${logEntries.length}）` : ''}</summary>
        {logEntries.length === 0 ? (
          <p className="guard-sub">还没有换过执行者。</p>
        ) : (
          <ul>
            {logEntries.map((entry, i) => (
              <li key={`${entry.at}-${i}`}>
                <span className="switch-time">{formatLogTime(entry.at)}</span>{' '}
                <span>{describeSwitch(entry, labelOf)}</span>
              </li>
            ))}
          </ul>
        )}
      </details>
    </section>
  )
}
