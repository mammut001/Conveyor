/** Turn the four existing payloads into one row shape. No fetching. */

export type PendingSource = 'inbox' | 'approval' | 'goal' | 'browser'
export type PendingActionKind = 'approve' | 'reject' | 'open' | 'reply'

export type PendingAction = { kind: PendingActionKind; label: '批准' | '拒绝' | '去看' | '回复' }

/** The browser form the server will submit, as the server sent it. */
export type PendingG3Preview = {
  url: string
  method: string
  target: string
  fields: [string, string][]
  screenshot: string
  hash: string
}

/** An outbound draft: decided through the draft endpoint, never /approve. */
export type PendingDraftCard = {
  toolName: string
  draft: Record<string, string>
  hash: string
  /** The server's own value, epoch seconds or an ISO string. */
  expiresAt?: number | string
  saveOnly: boolean
  repoEditable: boolean
}

export type PendingDetail = {
  label: string
  value: string
  /** Shown in a block that scrolls, instead of one clipped line. */
  long?: boolean
}

export type PendingRow = {
  key: string
  source: PendingSource
  sourceLabel: string
  who: string
  detail: string
  /** English or raw server text. Shown only inside 技术细节. */
  technical?: string
  at: number
  open: boolean
  outcome?: string
  /** Pressed, but the reply that says what came of it was cut off: while the server lists the row, that counts. */
  uncertain?: boolean
  primary?: PendingAction
  secondary?: PendingAction
  domId: string
  approvalId?: string
  inboxId?: number
  goalId?: string
  repoId?: string
  browserId?: string
  /** browser.g3_dispatch only: the exact form the server holds. */
  preview?: PendingG3Preview
  /** A read-only incident: the outcome is unknown, so nothing may be approved or retried. */
  reconciliation?: boolean
  /** Why 批准 cannot be pressed, when the preview is missing or unreadable. */
  approveBlocked?: string
  /** draft_card rows: send / deny through /api/approval-inbox/<id>/draft. */
  draftCard?: PendingDraftCard
  /** Anything else the API said, reachable from the row. */
  extra?: PendingDetail[]
}

const CJK = /[\u3400-\u9fff]/

export function timeMs(value: unknown): number {
  if (typeof value === 'number' && Number.isFinite(value)) return value < 1e12 ? value * 1000 : value
  if (typeof value !== 'string') return 0
  const text = value.trim()
  if (!text) return 0
  if (/^\d+(\.\d+)?$/.test(text)) {
    const n = Number(text)
    return n < 1e12 ? n * 1000 : n
  }
  const parsed = Date.parse(text)
  return Number.isFinite(parsed) ? parsed : 0
}

function clip(text: string, max = 72): string {
  const line = text.replace(/\s+/g, ' ').trim()
  if (line.length <= max) return line
  return `${line.slice(0, max - 1)}…`
}

/** A Chinese sentence for the row, with any English original kept aside. */
function spoken(text: string, fallback: string): { line: string; technical?: string } {
  const clean = text.replace(/\s+/g, ' ').trim()
  if (!clean) return { line: fallback }
  if (CJK.test(clean)) return { line: clip(clean) }
  return { line: fallback, technical: clip(clean, 180) }
}

function asRecord(value: unknown): Record<string, unknown> | null {
  return value && typeof value === 'object' ? value as Record<string, unknown> : null
}

function asList(value: unknown): Record<string, unknown>[] {
  if (!Array.isArray(value)) return []
  return value.map(asRecord).filter((item): item is Record<string, unknown> => Boolean(item))
}

export function rowsFromInbox(items: unknown): PendingRow[] {
  const rows: PendingRow[] = []
  for (const item of asList(items)) {
    const id = Number(item.id)
    if (!Number.isFinite(id)) continue
    const approval = asRecord(item.approval)
    const approvalStatus = approval ? String(approval.status || '') : ''
    const status = String(item.status || '')
    const waiting = status === 'approval_pending' && (!approvalStatus || approvalStatus === 'pending')
    const unread = item.read_at == null || item.read_at === ''
    const open = waiting || (unread && status !== 'executed' && status !== 'denied')
    const who = String(item.routine_name || '定时任务')
    let detail = '定时任务有了结果。'
    let technical: string | undefined
    if (waiting) detail = '需要你批准才能继续。'
    else if (status === 'error') {
      const output = String(item.output || '')
      detail = /timed out|运行超时/i.test(output) ? '运行超时，已自动停止。' : '运行时出错了。'
      if (!CJK.test(output)) technical = clip(output, 180) || undefined
    } else if (status === 'escalate') detail = '这次需要你手动处理。'
    else if (status === 'unavailable') detail = '当时没有运行成功。'
    else {
      const said = spoken(String(item.output || ''), '定时任务有了结果。')
      detail = said.line
      technical = said.technical
    }
    const outcome = waiting ? undefined
      : status === 'executed' || approvalStatus === 'approved' ? '已批准'
        : status === 'denied' || approvalStatus === 'denied' ? '已拒绝'
          : !open ? '已读' : undefined
    rows.push({
      key: `inbox:${id}`,
      source: 'inbox',
      sourceLabel: '收件箱',
      who,
      detail,
      technical,
      at: timeMs(item.finished_at || item.started_at),
      open,
      outcome,
      primary: open ? (waiting ? { kind: 'approve', label: '批准' } : { kind: 'open', label: '去看' }) : undefined,
      secondary: open && waiting ? { kind: 'reject', label: '拒绝' } : undefined,
      domId: `pending-inbox-${id}`,
      approvalId: approval && approval.id ? String(approval.id) : undefined,
      inboxId: id,
    })
  }
  return rows
}

const APPROVAL_WHO: Record<string, string> = {
  chat: '对话', routine: '定时任务', webhook: '外部通知', job: '任务', telegram: 'Telegram', feishu: '飞书',
}

const DETAIL_LABELS: Record<string, string> = {
  kind: '类型', action: '操作', job_id: '任务编号', tool_name: '工具', danger: '风险',
  arg: '参数', draft: '草稿', routine_id: '定时任务编号', session_id: '会话',
  source: '来源', origin_channel: '来源渠道', redacted: '已遮盖', editable: '可编辑',
  expires_at: '过期时间',
}

const DETAIL_VALUES: Record<string, Record<string, string>> = {
  action: { apply: '应用改动', discard: '放弃改动' },
  danger: { write: '会写入', write_safe: '安全写入' },
  kind: { tool: '工具', job: '任务', relay: '中继', reconciliation: '结果不确定' },
}

/** A draft field keeps its Chinese name when 查看详情 shows it. */
const DRAFT_LABELS: Record<string, string> = {
  to: '收件人', cc: '抄送', bcc: '密送', subject: '主题', body: '正文',
  repo: '仓库', number: '编号', title: '标题', payload: '内容',
}

/** Preview the server will submit. Values are shown exactly as sent, masked ones stay masked. */
function g3Preview(item: Record<string, unknown>): PendingG3Preview | null {
  const raw = asRecord(item.g3_preview)
  const hash = typeof item.g3_hash === 'string' ? item.g3_hash : ''
  const screenshot = typeof item.g3_screenshot === 'string' ? item.g3_screenshot : ''
  if (!raw || !hash || !screenshot) return null
  const fields = Array.isArray(raw.fields)
    ? raw.fields.filter(Array.isArray).map(pair => [String(pair[0] ?? ''), String(pair[1] ?? '')] as [string, string])
    : []
  return {
    url: String(raw.url || ''),
    method: String(raw.method || ''),
    target: String(raw.target || ''),
    fields,
    screenshot,
    hash,
  }
}

function draftCardOf(item: Record<string, unknown>): PendingDraftCard | null {
  const draft = asRecord(item.draft)
  const hash = typeof item.draft_hash === 'string' ? item.draft_hash : ''
  if (!draft || !hash) return null
  const values: Record<string, string> = {}
  for (const [name, value] of Object.entries(draft)) values[name] = String(value ?? '')
  return {
    toolName: String(item.tool_name || ''),
    draft: values,
    hash,
    expiresAt: typeof item.expires_at === 'number' || typeof item.expires_at === 'string' ? item.expires_at : undefined,
    saveOnly: item.save_only === true,
    repoEditable: item.repo_editable === true,
  }
}

function formatDetailTime(value: unknown): string {
  const ms = timeMs(value)
  if (!ms) return ''
  const date = new Date(ms)
  return `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, '0')}-${String(date.getDate()).padStart(2, '0')} ${String(date.getHours()).padStart(2, '0')}:${String(date.getMinutes()).padStart(2, '0')}`
}

function reminderCancelSummary(item: Record<string, unknown>): string {
  if (item.tool_name !== 'reminders.cancel') return ''
  const summary = typeof item.summary === 'string' ? item.summary.trim() : ''
  return summary.startsWith('取消提醒 #') ? summary : ''
}

/** Everything the API said that the row does not already show. */
function otherDetails(item: Record<string, unknown>, withDraft: boolean): PendingDetail[] {
  const skip = new Set([
    'id', 'summary', 'created_at', 'g3_preview', 'g3_hash', 'g3_screenshot',
    'draft_hash', 'draft_card', 'save_only', 'repo_editable',
  ])
  const cancelSummary = reminderCancelSummary(item)
  const details: PendingDetail[] = []
  const add = (label: string, text: string) => {
    if (!text.trim()) return
    details.push({ label, value: text, long: text.includes('\n') || text.length > 60 })
  }
  for (const [name, value] of Object.entries(item)) {
    if (skip.has(name) || value == null || value === '') continue
    if (name === 'arg' && cancelSummary) {
      add('对象', cancelSummary.slice('取消提醒 '.length))
      continue
    }
    if (name === 'draft') {
      // A draft card shows every field as an editable input, so only list a plain draft here.
      const draft = asRecord(value)
      if (!draft || withDraft) continue
      for (const [field, fieldValue] of Object.entries(draft)) {
        if (fieldValue == null || fieldValue === '') continue
        add(DRAFT_LABELS[field] || field, String(fieldValue))
      }
      continue
    }
    if (typeof value === 'object') continue
    const text = typeof value === 'boolean'
      ? (value ? '是' : '否')
      : name.endsWith('_at')
        ? (formatDetailTime(value) || String(value))
        : String(value)
    add(DETAIL_LABELS[name] || name, DETAIL_VALUES[name]?.[text] || text)
  }
  return details
}

export function rowsFromApprovals(items: unknown): PendingRow[] {
  const rows: PendingRow[] = []
  for (const item of asList(items)) {
    const id = String(item.id || '')
    if (!id) continue
    const source = String(item.source || '')
    const who = String(item.routine_name || APPROVAL_WHO[source] || '一项操作')
    const card = draftCardOf(item)
    const preview = g3Preview(item)
    // A reconciliation incident may already have gone out, so it is read-only: no 批准 / 拒绝.
    const reconciliation = item.kind === 'reconciliation'
    const summary = String(item.summary || '')
    // The server's warning is English; the row speaks Chinese and keeps the original in 技术细节.
    const said = reconciliation
      ? { line: '结果不确定，请到对方那里核对，不要重试。', technical: CJK.test(summary) ? undefined : clip(summary, 180) || undefined }
      : spoken(summary || String(item.tool_name || ''), '有一项操作等你确认。')
    // The server checks the hash and the screenshot before it submits, so 批准 needs both.
    const blocked = !reconciliation && item.tool_name === 'browser.g3_dispatch' && !preview
      ? '预览数据缺失，不能批准；请拒绝后重新准备。'
      : undefined
    rows.push({
      key: `approval:${id}`,
      source: 'approval',
      sourceLabel: '审批',
      who,
      detail: said.line,
      technical: said.technical,
      at: timeMs(item.created_at),
      open: true,
      reconciliation,
      // A draft card carries its own 发送 / 拒绝发送 buttons and its own endpoint.
      primary: card || reconciliation ? undefined : { kind: 'approve', label: '批准' },
      secondary: card || reconciliation ? undefined : { kind: 'reject', label: '拒绝' },
      domId: `pwa-review-${id}`,
      approvalId: id,
      preview: preview || undefined,
      approveBlocked: blocked,
      draftCard: card || undefined,
      extra: otherDetails(item, Boolean(card)),
    })
  }
  return rows
}

export function rowsFromGoals(goals: unknown): PendingRow[] {
  const rows: PendingRow[] = []
  for (const goal of asList(goals)) {
    if (String(goal.state || '') !== 'waiting_user') continue
    const id = String(goal.id || '')
    if (!id) continue
    const said = spoken(String(goal.question || ''), '等你回复后才能继续。')
    rows.push({
      key: `goal:${id}`,
      source: 'goal',
      sourceLabel: '目标',
      who: String(goal.title || '一个目标'),
      detail: said.line,
      technical: said.technical,
      at: timeMs(goal.updated_at || goal.created_at),
      open: true,
      primary: { kind: 'reply', label: '回复' },
      domId: `pending-goal-${id}`,
      goalId: id,
      repoId: goal.repo_id ? String(goal.repo_id) : undefined,
    })
  }
  return rows
}

function browserPending(item: Record<string, unknown>): boolean {
  const status = String(item.status || '')
  return status === 'pending' || status === 'requested'
}

export function rowsFromBrowser(approvals: unknown): PendingRow[] {
  const rows: PendingRow[] = []
  for (const item of asList(approvals)) {
    const id = String(item.id || '')
    if (!id) continue
    const host = String(item.host || '一个网站')
    const path = String(item.path || '')
    const pending = browserPending(item)
    const where = path ? `${host}${path}` : host
    rows.push({
      key: `browser:${id}`,
      source: 'browser',
      sourceLabel: '网站授权',
      who: host,
      detail: pending ? `想访问 ${where}，等你决定。` : `已经允许访问 ${where}。`,
      at: timeMs(item.requested_at || item.created_at || item.granted_at || item.expires_at),
      open: pending,
      outcome: pending ? undefined : '已批准',
      primary: pending
        ? (item.approval_id ? { kind: 'approve', label: '批准' } : { kind: 'open', label: '去看' })
        : { kind: 'open', label: '去看' },
      secondary: pending && item.approval_id ? { kind: 'reject', label: '拒绝' } : undefined,
      domId: `pending-browser-${id}`,
      browserId: id,
      approvalId: pending && item.approval_id ? String(item.approval_id) : undefined,
    })
  }
  return rows
}

/** The outcome of a press whose reply was cut off. */
export const UNHEARD = '结果不确定'

/** What a routine asks for is in the inbox and in the approval inbox: show it once. */
export function dedupeRows(rows: PendingRow[]): PendingRow[] {
  const idsIn = (source: PendingRow['source'], list: PendingRow[]) =>
    new Set(list.filter(row => row.source === source && row.approvalId).map(row => row.approvalId))
  // Where the page did not hear the outcome, the inbox says how it stands: that was read afterwards.
  const inbox = idsIn('inbox', rows)
  const left = rows.filter(row => !(row.source === 'approval' && row.outcome === UNHEARD && inbox.has(row.approvalId)))
  const approvals = idsIn('approval', left)
  // A result that nobody has looked at yet stays.
  return left.filter(row => !(row.source === 'inbox' && approvals.has(row.approvalId) && (!row.open || row.primary?.kind === 'approve')))
}

export function orderRows(rows: PendingRow[]): PendingRow[] {
  return [...rows].sort((a, b) => b.at - a.at || (a.key < b.key ? 1 : a.key > b.key ? -1 : 0))
}

export function splitRows(rows: PendingRow[]): { open: PendingRow[]; history: PendingRow[] } {
  const ordered = orderRows(dedupeRows(rows))
  return { open: ordered.filter(row => row.open), history: ordered.filter(row => !row.open) }
}

/** Force rows the user already handled into 历史, and keep ones the server dropped. */
export function applyHandled(live: PendingRow[], handled: PendingRow[]): PendingRow[] {
  const pressed = new Map(handled.map(row => [row.key, row]))
  const merged = live.map(row => {
    const before = pressed.get(row.key)
    // A live reconciliation incident means the outcome is uncertain; never hide it behind an earlier click.
    if (!before || row.reconciliation) return row
    if (before.uncertain) return { ...row, uncertain: true }
    return { ...row, open: false, outcome: before.outcome || '已处理', primary: undefined, secondary: undefined }
  })
  const keys = new Set(merged.map(row => row.key))
  for (const row of handled) {
    if (!keys.has(row.key)) merged.push({ ...row, open: false, primary: undefined, secondary: undefined })
  }
  return merged
}
