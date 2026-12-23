import type {
  DeploymentStageKey,
  SupervisorExecution,
  SupervisorRoleKey,
  SupervisorTask,
} from './types'

export const ROLE_META: { key: SupervisorRoleKey; label: string; hint: string }[] = [
  { key: 'analyst', label: '分析', hint: '先想清楚要改成什么样' },
  { key: 'implementer', label: '动手改', hint: '在工作目录里改代码并自测' },
  { key: 'reviewer', label: '检查', hint: '照验收标准逐条检查' },
]

export const DEPLOY_STAGE_ORDER: { key: DeploymentStageKey; label: string }[] = [
  { key: 'local_ci', label: '构建与测试' },
  { key: 'tailscale_transfer', label: '传输产物' },
  { key: 'vps_verify', label: '校验版本' },
  { key: 'service_switch', label: '切换服务' },
  { key: 'health_check', label: '健康检查' },
]

const SUP_STATE_LABELS: Record<string, string> = {
  created: '待派发',
  pending_dispatch: '待派发',
  pending: '等待中',
  queued: '排队中',
  dispatching: '派发中',
  dispatched: '已派发',
  running: '执行中',
  analyzing: '分析中',
  implementing: '实现中',
  reviewing: '审查中',
  verifying: '验收中',
  repair_pending: '待修复',
  repairing: '修复中',
  waiting_user: '等待确认',
  waiting_for_user: '等待确认',
  waiting_for_human: '等待人工',
  needs_attention: '需要处理',
  blocked: '受阻',
  cancelling: '取消中',
  cancelled: '已取消',
  completed: '已完成',
  succeeded: '已完成',
  ok: '已通过',
  passed: '已通过',
  failed: '失败',
  error: '失败',
  interrupted: '已中断',
  skipped: '已跳过',
  unknown: '未知',
}

const SUP_STAGE_LABELS: Record<string, string> = {
  created: '准备中',
  pending_dispatch: '待派发',
  queued: '排队等待',
  dispatching: '派发中',
  analysis: '需求分析',
  analyzing: '需求分析',
  analyst: '需求分析',
  plan: '规划方案',
  planning: '规划方案',
  implementation: '代码实现',
  implementing: '代码实现',
  implementer: '代码实现',
  coding: '代码实现',
  code: '代码实现',
  review: '代码审查',
  reviewing: '代码审查',
  reviewer: '代码审查',
  acceptance: '验收检查',
  verify: '验收检查',
  verification: '验收检查',
  repair_pending: '待修复',
  repair: '问题修复',
  repairing: '问题修复',
  waiting_user: '等待确认',
  waiting_for_user: '等待确认',
  completed: '已完成',
  done: '已完成',
  cancelled: '已取消',
  failed: '执行失败',
  interrupted: '已中断',
  recovered: '重启后已恢复',
  repair_limit_exceeded: '修复次数用完',
  supervisor_error: '调度出错',
  unexpected_error: '意外出错',
  coordinator: '讨论',
  failure_check: '失败检查',
  goal_evaluation: '目标评估',
  impl: '代码实现',
  implement: '代码实现',
  validation: '验收检查',
  local_ci: '构建与测试',
  tailscale_transfer: '传输产物',
  vps_verify: '校验版本',
  service_switch: '切换服务',
  health_check: '健康检查',
  needs_validation: '待配置自动检查',
}

export function supStateLabel(state?: string | null): string {
  const key = (state || 'unknown').trim().toLowerCase()
  return SUP_STATE_LABELS[key] || state || '未知'
}

const SUP_EXECUTOR_LABELS: Record<string, string> = {
  claude: 'Claude Code',
  antigravity: 'Antigravity',
  'command-code': 'Command Code',
  codex: 'Codex CLI',
  pool: '执行者池',
  pi: 'Pi（内置）',
  // The coordinator is the chat model itself: 讨论 never spawns a CLI (QA N29).
  chat: '内置对话模型',
}

export function supExecutorLabel(name?: string | null): string {
  const raw = (name || '').trim()
  if (!raw) return '未指定执行者'
  return SUP_EXECUTOR_LABELS[raw.toLowerCase()] || raw
}

/** Owner picked pool; progress line shows resolved worker without hiding pool intent. */
export function supResolvedRoleExecutorLabel(
  configured?: string | null,
  actual?: string | null,
): string {
  const configuredKey = (configured || '').trim().toLowerCase()
  const actualLabel = supExecutorLabel(actual)
  const actualKey = (actual || '').trim().toLowerCase()
  if (configuredKey === 'pool') {
    if (actualKey && actualKey !== 'pool') return `执行者池（${actualLabel}）`
    return '执行者池'
  }
  return actualLabel
}

export function supTaskRoleExecutors(
  roles: SupervisorTask['metadata'] extends { roles?: infer R } ? R : unknown,
): Partial<Record<SupervisorRoleKey, string>> {
  if (!roles || typeof roles !== 'object') return {}
  const out: Partial<Record<SupervisorRoleKey, string>> = {}
  for (const key of ROLE_META.map(m => m.key)) {
    const row = (roles as Record<string, unknown>)[key]
    if (typeof row === 'string') out[key] = row
    else if (row && typeof row === 'object' && 'executor' in row) {
      const exec = (row as { executor?: string }).executor
      if (exec) out[key] = exec
    }
  }
  return out
}

/**
 * The coordinator (讨论) is the chat model itself. The owner reads one plain Chinese line;
 * an executor we have no Chinese name for still reads 内置对话模型, and the raw code plus
 * the model id stay behind 技术详情 (QA N29).
 */
export function supCoordinatorLabel(executor?: string | null): string {
  const raw = (executor || '').trim()
  if (!raw) return '内置对话模型'
  const label = supExecutorLabel(raw)
  return /[\u4e00-\u9fff]/.test(label) ? label : '内置对话模型'
}

// Mirrors the worker pool's quota pattern (conveyor/agents/workers_state.py): only clear evidence
// counts. A bare "429" sits inside line numbers and test names, and a bare "quota" inside file
// names such as tests/test_quota.py, so either one alone would label an ordinary failure as a
// used-up quota and hide the real reason from the owner. Same for rate limits: the words count,
// but the underscore form only as an error code, so tests/test_rate_limit.py keeps its own reason.
const SUP_QUOTA_PATTERN = new RegExp(
  [
    String.raw`RESOURCE_EXHAUSTED`,
    String.raw`(?:exceeded|exhausted|reached|out of)\b[^.\n]{0,40}\bquota\b(?!\.py)`,
    String.raw`quota\s+(?:limit|exceeded|exhausted|reached)`,
    String.raw`insufficient[_\s-]quota`,
    String.raw`(?<![\w])rate[\s-]+limit`,
    String.raw`(?<![\w])rate_(?:limit_(?:error|exceeded)|limited)\b`,
    String.raw`usage\s+limit`,
    String.raw`credit\s+balance`,
    String.raw`额度|配额`,
    String.raw`(?:HTTP(?:/[\d.]+)?|status(?:\s+code)?|error(?:\s+code)?|code)\s*[:=]?\s*429\b`,
    String.raw`\(429\)`,
    String.raw`\b429\s+(?:status\s+code|Too\s+Many\s+Requests|You\s+exceeded|high\s+demand)`,
  ].join('|'),
  'i',
)

export function supIsQuotaFailure(text?: string | null): boolean {
  return SUP_QUOTA_PATTERN.test(String(text || ''))
}

function supIsFailedExecution(ex: SupervisorExecution): boolean {
  const key = (ex.status || '').trim().toLowerCase()
  return key === 'failed' || key === 'timeout'
}

// Derived from consecutive execution rows only (no extra persistence): when the row before
// row i failed for the same role on a different executor, row i gets a Chinese switch note.
export function supExecutionSwitchNotes(executions: SupervisorExecution[]): Map<number, string> {
  const notes = new Map<number, string>()
  for (let i = 1; i < executions.length; i += 1) {
    const prev = executions[i - 1]
    const cur = executions[i]
    if (!prev || !cur || typeof prev !== 'object' || typeof cur !== 'object') continue
    if (!supIsFailedExecution(prev)) continue
    if ((prev.role || '') !== (cur.role || '')) continue
    if (!prev.executor || !cur.executor || prev.executor === cur.executor) continue
    const from = supExecutorLabel(prev.executor)
    const to = supExecutorLabel(cur.executor)
    const cause = supIsQuotaFailure(prev.error) ? `${from} 额度用完` : `${from} 执行失败`
    notes.set(i, `${cause}，已换成 ${to}`)
  }
  return notes
}

// Maps raw backend failure strings (agent_supervisor.py / supervisor_service.py) to short Chinese
// causes. Order matters: the first matching rule wins. Unknown text falls back to a generic line.
export function supFriendlyTaskError(raw?: string | null): string {
  const text = String(raw || '').trim()
  if (!text) return '执行没有完成'
  if (supIsQuotaFailure(text)) return '执行者的额度或用量已用完，任务没有完成'
  if (/cancel/i.test(text)) return '任务已被取消'
  if (/timed out|timeout/i.test(text)) return '执行超时，任务没有完成'
  if (/unavailable|not found|not installed|not implemented|binary/i.test(text)) return '执行器不可用（未安装或暂时无法使用）'
  if (/verdict|invalid review|review executor|review produced|review envelope|reviewer/i.test(text)) return '审查结果无效或审查失败，任务没有通过审查'
  if (/max repair rounds/i.test(text)) return '自动修了几轮还是没通过检查'
  if (/validation/i.test(text)) return '自动验收检查没有通过'
  if (/worktree|\bgit\b|symlink|target identity|lock/i.test(text)) return '代码工作区（git worktree）出现问题'
  if (/restarted|gone|ended before|interrupted/i.test(text)) return '执行过程被意外中断'
  return '执行没有完成'
}

export const SUP_ROLE_SHORT_LABELS: Record<SupervisorRoleKey, string> = {
  analyst: '分析',
  implementer: '实现',
  reviewer: '审阅',
}

export function supStageLabel(stage?: string | null, fallbackState?: string | null): string {
  if (stage && stage.trim()) {
    const key = stage.trim().toLowerCase()
    if (SUP_STAGE_LABELS[key]) {
      return SUP_STAGE_LABELS[key]
    }
    // Key not in map
    if (/^[a-z0-9_]+$/.test(key)) {
      // Raw key format
      if (fallbackState && fallbackState.trim()) {
        const stateKey = fallbackState.trim().toLowerCase()
        if (SUP_STAGE_LABELS[stateKey]) return SUP_STAGE_LABELS[stateKey]
      }
      return '其他阶段'
    }
    // Human text
    return stage
  }
  // No stage, check fallback
  if (fallbackState && fallbackState.trim()) {
    const stateKey = fallbackState.trim().toLowerCase()
    if (SUP_STAGE_LABELS[stateKey]) return SUP_STAGE_LABELS[stateKey]
  }
  return '未指定阶段'
}

export function supPrStatusLabel(rawStatus?: string | null): string {
  if (!rawStatus) return '未核验'
  const s = String(rawStatus).trim()
  if (!s || s.toLowerCase() === 'unknown' || s.toLowerCase() === 'unverified') return '未核验'
  const lower = s.toLowerCase()
  if (lower === 'merged') return '已合并'
  if (lower === 'open') return '开放中'
  if (lower === 'closed') return '已关闭'
  if (lower === 'draft') return '草稿'
  return s
}
