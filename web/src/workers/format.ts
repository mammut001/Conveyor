import type { Problem, ServerError, SwitchLogEntry, Worker, WorkerCheck } from './types'

export const MODEL_SEARCH_MIN = 15
const QUOTA_TEXT = /RESOURCE_EXHAUSTED|quota|usage limit|rate limit|429|credit balance/i
export const CHAT_BRIDGE_PROVIDER = 'conveyor-chat'


export function formatBridgeProviderLabel(model?: string | null): string {
  const name = (model || '').trim()
  return name ? `和对话用同一个模型（${name}）` : '和对话用同一个模型'
}

export function formatWorkerCheckTarget(check: WorkerCheck, provider?: Worker['provider']): string {
  if (check.provider === CHAT_BRIDGE_PROVIDER) {
    return check.provider_name || provider?.provider_name || formatBridgeProviderLabel(check.model)
  }
  if (check.provider_name && check.provider_name.startsWith('和对话')) {
    return check.provider_name
  }
  if (!check.provider && !check.provider_name && !check.model) {
    if (provider?.provider_name) return `${provider.provider_name}/${provider.model || '默认模型'}`
    if (check.kind === 'real_run') return '最近一次真实任务跑通了'
  }
  const label = check.provider_name || check.provider || '未知服务商'
  return `${label}/${check.model || '默认模型'}`
}

export function formatCoolingChip(resetAt: number | null): string {
  if (!resetAt) return '额度用完·冷却中'
  const leftSec = resetAt - Date.now() / 1000
  if (leftSec <= 0) return '额度用完·即将恢复'
  const minutes = Math.round(leftSec / 60)
  if (minutes < 60) return `额度用完·约 ${Math.max(1, minutes)} 分钟后恢复`
  const hours = Math.round(minutes / 60)
  return `额度用完·约 ${Math.max(1, hours)} 小时后恢复`
}

export function formatRelativeTime(resetAt: number | null): string {
  if (!resetAt) return '冷却中'
  const leftSec = resetAt - Date.now() / 1000
  if (leftSec <= 0) return '即将恢复'
  const minutes = Math.round(leftSec / 60)
  if (minutes < 60) return `约 ${Math.max(1, minutes)} 分钟后恢复`
  const hours = Math.round(minutes / 60)
  if (hours < 24) return `约 ${Math.max(1, hours)} 小时后恢复`
  return `约 ${Math.round(hours / 24)} 天后恢复`
}

/** "3 小时后重置" style text for a usage window. */
export function formatResetIn(resetsAt: number | null): string {
  if (!resetsAt) return ''
  const leftSec = resetsAt - Date.now() / 1000
  if (leftSec <= 0) return '即将重置'
  const minutes = Math.round(leftSec / 60)
  if (minutes < 60) return `${Math.max(1, minutes)} 分钟后重置`
  const hours = Math.round(minutes / 60)
  if (hours < 24) return `${hours} 小时后重置`
  return `${Math.round(hours / 24)} 天后重置`
}

export function formatAgo(at: number | null): string {
  if (!at) return ''
  const minutes = Math.round((Date.now() / 1000 - at) / 60)
  if (minutes < 1) return '刚刚更新'
  if (minutes < 60) return `${minutes} 分钟前更新`
  const hours = Math.round(minutes / 60)
  if (hours < 24) return `${hours} 小时前更新`
  return `${Math.round(hours / 24)} 天前更新`
}

/** "5 分钟前" style, for the 测试 result line (no "更新" suffix).
 * `checked_at` arrives from the backend as an ISO 8601 string (e.g. "2026-11-15T16:54:10.613788+00:00"). */
export function formatCheckAgo(at: string | null): string {
  if (!at) return ''
  const ms = Date.parse(at)
  if (Number.isNaN(ms)) return ''
  const minutes = Math.round((Date.now() - ms) / 60000)
  if (minutes < 1) return '刚刚'
  if (minutes < 60) return `${minutes} 分钟前`
  const hours = Math.round(minutes / 60)
  if (hours < 24) return `${hours} 小时前`
  return `${Math.round(hours / 24)} 天前`
}

export function formatLogTime(at: number): string {
  const d = new Date(at * 1000)
  const hh = String(d.getHours()).padStart(2, '0')
  const mm = String(d.getMinutes()).padStart(2, '0')
  return `${d.getMonth() + 1}月${d.getDate()}日 ${hh}:${mm}`
}

export function windowName(name: string): string {
  const key = name.toLowerCase()
  if (key === '5h') return '5 小时'
  if (key === 'weekly' || key === 'week') return '本周'
  if (key === 'daily' || key === 'day') return '今日'
  if (key === 'monthly' || key === 'month') return '本月'
  return name
}

/**
 * The switch-log detail is raw backend text (e.g. "Codex 用量 96% 已达阈值 95%" or "weekly 95%").
 * The sentence already starts with the worker's name, so keep only the window and the percentage.
 */
function describeUsageDetail(detail: string | undefined): string {
  const text = detail || ''
  const percent = text.match(/(\d{1,3})\s*%/)?.[1]
  const windowKey = text.match(/\b(5h|weekly|daily|monthly)\b/i)?.[1]
  const scope = windowKey ? `${windowName(windowKey)}用量` : '用量'
  return percent ? `${scope}已用 ${percent}%` : `${scope}已达上限`
}

export function describeSwitch(entry: SwitchLogEntry, labelOf: (id: string | null) => string): string {
  const to = labelOf(entry.to)
  const from = entry.from ? labelOf(entry.from) : ''
  if (!from) return `开始使用 ${to}`
  if (entry.reason === 'threshold') return `${from} ${describeUsageDetail(entry.detail)}，换到 ${to}`
  if (entry.reason === 'quota_error') return `${from} 额度用完 → 换到 ${to}`
  if (entry.reason === 'unavailable') return `${from} 暂时不可用 → 换到 ${to}`
  return `${from} → 换到 ${to}`
}

/** When the over-threshold windows reset, i.e. when this worker is picked again. */
export function overThresholdResetAt(worker: Worker): number | null {
  const windows = worker.usage?.windows || []
  const limit = worker.threshold_percent ?? 95
  const over = windows.filter(w => w.used_percent >= limit && w.resets_at)
  const pool = over.length ? over : windows.filter(w => w.resets_at)
  if (pool.length === 0) return null
  return Math.max(...pool.map(w => w.resets_at as number))
}


export async function readError(response: Response): Promise<ServerError> {
  try {
    const body = await response.json()
    if (body && typeof body === 'object') {
      return {
        error: typeof body.error === 'string' ? body.error : undefined,
        code: typeof body.code === 'string' ? body.code : undefined,
        status: response.status,
      }
    }
  } catch {
    // ignore json parse error
  }
  return { error: `HTTP ${response.status}`, status: response.status }
}

export function describeServerError(err: ServerError, fallback: string): Problem {
  if (err.code === 'install_disabled') return { message: '这台电脑没有开启在线安装功能。', detail: err.code }
  if (err.code === 'install_unsupported') return { message: '该执行者不支持在线安装。', detail: err.code }
  if (err.code === 'confirm_required') return { message: '安装操作需要确认。', detail: err.code }
  if (err.code === 'unknown_worker') return { message: '未找到指定的执行者。', detail: err.code }
  if (err.code === 'bad_code') return { message: '登录码格式不正确，请检查后重新提交。', detail: err.code }
  if (err.code === 'unknown_model') return { message: '未找到指定的模型。', detail: err.code }
  if (err.code === 'models_unsupported') return { message: '该执行者不支持切换模型。', detail: err.code }
  if (err.code === 'bad_threshold') return { message: '换班线需要是 1 到 100 之间的整数。', detail: err.code }
  if (err.error === 'not found') return { message: '执行者功能未开启。' }
  return { message: fallback, detail: err.code || err.error }
}

export function humanCoolingReason(reason: string | null): { text: string; raw: string | null } {
  if (!reason) return { text: '', raw: null }
  if (QUOTA_TEXT.test(reason)) return { text: '这个账号的额度已经用完。', raw: reason }
  return { text: '这个执行者暂时不可用。', raw: reason }
}

/** Keep the owner's unsaved order and on/off switches when fresh data arrives. */
export function mergePending(prev: Worker[], next: Worker[]): Worker[] {
  const byId = new Map(next.map(w => [w.id, w]))
  const out: Worker[] = []
  for (const p of prev) {
    const n = byId.get(p.id)
    if (n) {
      out.push({ ...n, enabled: p.enabled })
      byId.delete(p.id)
    }
  }
  for (const n of next) if (byId.has(n.id)) out.push(n)
  return out
}

export function trimLabel(text: string, max: number): string {
  return text.length > max ? `${text.slice(0, max - 1)}…` : text
}


export function findScroller(from: HTMLElement | null): HTMLElement | null {
  let node = from?.parentElement || null
  while (node && node !== document.body) {
    const overflowY = getComputedStyle(node).overflowY
    if ((overflowY === 'auto' || overflowY === 'scroll') && node.scrollHeight > node.clientHeight + 1) return node
    node = node.parentElement
  }
  return null
}


export function guideText(workers: Worker[]): string | null {
  if (workers.length === 0) return null
  const anyInstalled = workers.some(w => w.installed)
  const usable = workers.filter(w => w.installed && w.runnable && w.enabled && w.auth !== 'needs_login')
  if (!anyInstalled) {
    return '第一步：先装好至少一个执行者。执行者就是替你干活的 AI 工具（比如 Codex、Claude Code），装好并登录后 Conveyor 才能用它。'
  }
  if (usable.length === 0) {
    // Pi is installed and enabled; its only missing piece is the provider saved in 模型设置, not a login.
    const piNeedsProvider = workers.some(w => w.id === 'pi' && w.installed && w.enabled && w.auth === 'needs_login')
    if (piNeedsProvider) {
      return '第一步：Pi 已安装，还差一步：去「设置 → 模型设置」填好服务商（服务商、接口地址、模型和密钥），Pi 就能用了。'
    }
    return '第一步：现在还没有能用的执行者。请先登录标着「需要登录」的执行者，或者打开「已停用」的开关。'
  }
  return '任务会交给排在最前面、能用的执行者；它的用量到了换班线，就自动换下一个。拖动 ⠿ 可以调整顺序，调完点「保存顺序」。'
}

