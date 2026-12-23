import { formatCoolingChip, formatRelativeTime, overThresholdResetAt } from './format'
import type { Problem, Worker } from './types'

/** One state chip per worker: what is wrong with it (or "可用"). */
export function WorkerStatusChip({ worker }: { worker: Worker }) {
  if (!worker.installed) {
    return <span className="guard-badge guard-badge-muted">未安装</span>
  }
  if (worker.quota?.state === 'cooling') {
    return <span className="guard-badge guard-badge-danger">{formatCoolingChip(worker.quota.reset_at)}</span>
  }
  if (worker.over_threshold) {
    const at = overThresholdResetAt(worker)
    return <span className="guard-badge guard-sev-warning">已达上限{at ? ` · ${formatRelativeTime(at)}` : ''}</span>
  }
  if (worker.auth === 'needs_login') {
    return <span className="guard-badge guard-sev-warning">{worker.id === 'pi' ? '未配置服务商' : '需要登录'}</span>
  }
  if (worker.auth === 'unknown') {
    return <span className="guard-badge guard-badge-muted">登录状态未知</span>
  }
  return <span className="guard-badge guard-badge-ok">可用</span>
}

/** One role chip per worker: how rotation treats it. Hidden when the state chip already says "can't use". */
export function WorkerRoleChip({ worker, activeWorkerId }: { worker: Worker; activeWorkerId: string | null }) {
  if (!worker.installed || worker.auth === 'needs_login') return null
  if (activeWorkerId === worker.id) return <span className="worker-role is-active">当前使用</span>
  if (!worker.runnable) return <span className="worker-role is-off">暂不支持轮换</span>
  if (!worker.enabled) return <span className="worker-role is-off">已停用</span>
  // Over the threshold or out of quota right now: rotation skips it until it recovers.
  if (worker.over_threshold || worker.quota?.state === 'cooling') return <span className="worker-role is-off">暂时跳过</span>
  return <span className="worker-role">参与轮换</span>
}

export function TechDetail({ problem }: { problem: Problem }) {
  if (!problem.detail) return null
  return (
    <details className="guard-tech-details">
      <summary>技术详情</summary>
      <span className="guard-tech">{problem.detail}</span>
    </details>
  )
}
