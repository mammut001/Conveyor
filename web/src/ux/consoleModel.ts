import type { JobEvent as EventItem } from '../jobEvents'
import type { TranscriptMessage } from '../runtime'

export type Job = {
  id: string; state: string; mode: string; channel: string; chat_id: string; operator_id?: string
  created_at: string; updated_at?: string; started_at?: string; finished_at?: string
  prompt_preview: string; metadata?: Record<string, unknown>; latest_event?: EventItem
  error?: string
  changed_files?: { status: string; path: string }[]
  runtime?: Record<string, unknown>
}
export type ActiveRefinement = {
  chain_id: string; state: string; turn_count: number
  root_queue_job_id?: string; latest_queue_job_id?: string
  latest_runtime_job_id?: string; updated_at?: string
}
export type RunSummary = {
  id: string; state: string; mode: string; created_at?: string; updated_at?: string
  finished_at?: string; prompt_preview?: string; refinement_intent: boolean; refinement_turn?: number
}
export type Session = {
  id: string; channel?: string; title?: string; created_at: string; updated_at?: string; last_activity: string
  operator_id?: string; source_chat_id?: string; job_count: number; message_count?: number; latest_job?: Job
  active_refinement?: ActiveRefinement | null
  /** kind of the newest stored message: 'error' means the last turn failed (QA N30). */
  last_message_kind?: string | null
}
export type SessionDetail = Session & { messages?: TranscriptMessage[]; jobs?: Job[]; runs?: RunSummary[]; messages_total?: number; messages_truncated?: boolean }
// Chat-only sessions stay in Chat; promoted conversations with jobs also appear in Tasks.
export const isChatSessionId = (id: string) => id.includes(':webchat-') || id.startsWith('webchat-')
export const isChatSession = (session: Session) => isChatSessionId(session.id) || (session.source_chat_id || '').startsWith('webchat-')
// 项目 (Supervisor) worktree conversations: read-only in chat and belong to the 项目 page.
// They never join the 任务 / 对话 lists, so the owner is never dropped into one that
// answers 409 (N17 / N21).
export const isSupervisorWorktreeSessionId = (id: string) => id.includes('supwt-')
export const isSupervisorWorktreeSession = (session: Session) => isSupervisorWorktreeSessionId(session.id)
export const taskSessionsOnly = (items: Session[]) => items.filter(item =>
  !isSupervisorWorktreeSession(item) && (!isChatSession(item) || item.job_count > 0 || Boolean(item.latest_job)))
// 对话 lists every web conversation that already has messages, including the chat-only
// sessions the 任务 list leaves out. A session with no messages is not worth reopening,
// so the empty state only shows when nothing was ever said.
export const chatSessionsOnly = (items: Session[]) => items.filter(item =>
  !isSupervisorWorktreeSession(item)
  && (item.channel || 'web') === 'web' && ((item.message_count || 0) > 0 || (item.job_count || 0) > 0))
export type Approval = {
  id: string
  kind?: 'job' | 'tool'
  job_id?: string
  tool_name?: string
  arg?: string
  summary?: string
  session_id?: string
  action?: string
  status: string
  created_at?: string
  expires_at?: number
}
export type NodeInfo = {
  id: string; name: string; type: string; status: string; last_seen_at?: string
  capabilities: string[]; metadata?: Record<string, unknown>
}
export type SystemStatus = {
  uptime_seconds: number; load_average: number[]; cpu_count: number
  memory: { total: number | null; available: number | null }
  disk: { total: number; used: number; free: number }
  queue: { depth: number; paused: boolean; states: Record<string, number> }
  channels: Record<string, { configured: boolean }>; nodes: NodeInfo[]
  features?: {
    long_term_memory?: boolean
    routines?: boolean
    webhooks?: boolean
    approval_inbox?: boolean
    skills?: boolean
    workflows?: boolean
    provider_key_scoping?: boolean
    mobile_ui?: boolean
    pwa?: boolean
    mcp?: boolean
    teammate?: boolean
    agents?: boolean
    workers?: boolean
    agent_supervisor?: boolean
    /** The server already has a usable chat model (saved in 模型设置 or from .env). */
    chat_model_configured?: boolean
  }
}
export type ComputerStatus = {
  armed: boolean; arm_remaining_seconds: number; active_task?: Record<string, unknown> | null
  screenshots: { artifact_id: string; created_at?: string; width?: number; height?: number; node_id?: string }[]
  screen_preview_enabled?: boolean
  screen_request?: {
    request_id: string; status: string; created_at?: string; upload_status?: string | null; error?: string | null
  } | null
}
export type ProviderConfig = {
  provider_id: string; provider_name: string; model: string; reasoning_effort: string
  base_url: string; wire_api: 'responses' | 'chat'; env_key: string
  api_key_configured: boolean; api_key_hint: string; config_path: string
  /** Any usable chat model on the server, including one configured by env vars. */
  chat_model_configured?: boolean
  /** Every provider the owner has added; exactly one is `active` (the one chat uses). */
  saved_providers?: SavedProvider[]
}
export type SavedProvider = {
  provider_id: string; provider_name: string; base_url: string; wire_api: 'responses' | 'chat'; env_key: string
  api_key_configured: boolean; api_key_hint: string; model: string; active: boolean
}
export const statusOrder = ['running', 'queued', 'interrupted', 'failed', 'cancelled', 'completed']

// zh-CN times: 刚刚 / 5 分钟前 / 今天 14:05 / 昨天 14:05 / 11月3日 14:05 / 2025年11月3日 14:05
export function formatTime(value?: string) {
  if (!value) return '—'
  const date = new Date(value)
  if (Number.isNaN(date.valueOf())) return value
  const now = new Date()
  const ago = now.getTime() - date.getTime()
  if (ago >= -60_000 && ago < 60_000) return '刚刚'
  if (ago > 0 && ago < 3_600_000) return `${Math.floor(ago / 60_000)} 分钟前`
  const clock = `${String(date.getHours()).padStart(2, '0')}:${String(date.getMinutes()).padStart(2, '0')}`
  const day = (offset: number) => { const d = new Date(now); d.setDate(d.getDate() - offset); return d.toDateString() }
  if (date.toDateString() === day(0)) return `今天 ${clock}`
  if (date.toDateString() === day(1)) return `昨天 ${clock}`
  const monthDay = `${date.getMonth() + 1}月${date.getDate()}日`
  return date.getFullYear() === now.getFullYear() ? `${monthDay} ${clock}` : `${date.getFullYear()}年${monthDay} ${clock}`
}
export function bytes(value: number | null) {
  if (value == null) return '—'
  const units = ['B', 'KB', 'MB', 'GB', 'TB']; let n = value; let i = 0
  while (n >= 1024 && i < units.length - 1) { n /= 1024; i++ }
  return `${n.toFixed(i > 1 ? 1 : 0)} ${units[i]}`
}
export const STATE_LABELS: Record<string, string> = {
  queued: '排队中', running: '运行中', completed: '已完成', failed: '失败', cancelled: '已取消',
  interrupted: '已中断', idle: '空闲', pending: '等待中', claimed: '处理中', expired: '已过期',
  unknown: '未知', waiting_for_human: '等待人工', human_active: '人工处理中', approved: '已批准',
  rejected: '已拒绝', accepted: '已接受', applied: '已应用', discarded: '已放弃', paused: '已暂停',
}
export function stateLabel(state?: string) {
  const key = state || 'unknown'
  return STATE_LABELS[key] || key.replaceAll('_', ' ')
}
export function sessionLabel(session: Session | undefined) {
  return session?.title || session?.latest_job?.prompt_preview || '新会话'
}
// A session whose last turn failed is marked in the list, so it never reads like a finished one (N30).
export function sessionListTitle(session: Session) {
  const base = session.title || '未命名会话'
  return session.last_message_kind === 'error' ? `${base}（没有完成）` : base
}
export function storedToken() {
  try { return localStorage.getItem('conveyor-token') || '' } catch { return '' }
}
export function forgetToken() {
  try { localStorage.removeItem('conveyor-token') } catch { /* storage unavailable */ }
}
// Why a host screenshot failed, for the codes the Mac helper reports most often.
export const SCREEN_REQUEST_ERRORS: Record<string, string> = {
  screen_recording_permission_required: 'Mac 还没有允许屏幕录制',
  desktop_agent_offline: 'Mac 不在线',
  desktop_node_disabled: '电脑节点没有开启',
  screenshot_helper_timeout: '截图超时',
  human_takeover_active: '人工接管期间不能截屏',
}
export function hostScreenRequestLabel(request: ComputerStatus['screen_request']) {
  if (!request) return ''
  if (request.status === 'pending') return '等待 Mac 响应…'
  if (request.status === 'claimed') return '正在 Mac 上截屏…'
  if (request.status === 'completed' && ['pending', 'claimed'].includes(request.upload_status || '')) return '正在生成缩略图…'
  if (request.status === 'completed' && request.upload_status === 'completed') return '最新截图已就绪'
  if (request.status === 'completed' && request.upload_status === 'failed') return '已截屏，但缩略图没有传上来'
  if (request.status === 'completed') return '已在 Mac 上截屏，预览无法上传'
  if (request.status === 'failed') {
    const reason = request.error ? SCREEN_REQUEST_ERRORS[request.error] : ''
    return '截屏失败' + (reason ? `：${reason}` : '')
  }
  if (request.status === 'expired') return '截屏请求已过期'
  if (request.status === 'cancelled') return '截屏请求已取消'
  return '截屏 · ' + stateLabel(request.status)
}
/** An unknown failure code is shown only as a muted technical detail under the sentence. */
export function hostScreenRequestDetail(request: ComputerStatus['screen_request']) {
  if (request?.status !== 'failed' || !request.error || SCREEN_REQUEST_ERRORS[request.error]) return ''
  return request.error
}
export function hostScreenRequestPending(request: ComputerStatus['screen_request']) {
  return Boolean(request && (
    ['pending', 'claimed'].includes(request.status)
    || (request.status === 'completed' && ['pending', 'claimed'].includes(request.upload_status || ''))
  ))
}
