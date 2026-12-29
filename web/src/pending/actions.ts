/** Shared approve / reject / mark-read calls. The 待处理 list and the older panels use these. */
import { replyBody } from '../http/replyBody'
import { problemIn, send } from '../http/request'

export type ApprovalDecideInput = {
  id: string
  kind?: string
  tool_name?: string
  arg?: string
  g3_preview?: unknown
  g3_hash?: string
  g3_screenshot?: string
}

export type Posted = {
  ok: boolean
  status: number
  /** null: the server did it, but its reply was cut off. */
  data: { status?: string; result?: string; executed?: boolean } | null
}

async function postJson(token: string, path: string, body: unknown): Promise<Posted> {
  const res = await send(token, path, { json: body ?? {} })
  const data = await replyBody(res, 'POST')
  return { ok: res.ok, status: res.status, data: data && typeof data === 'object' ? data : null }
}

export function postError(posted: Posted): Error {
  return new Error(problemIn(posted.data).text || `HTTP ${posted.status}`)
}

/** Body for approving an approval-inbox item as it stands (no draft edit). */
export function approvalAsIsBody(item: ApprovalDecideInput): { error: string } | { body: Record<string, unknown> } {
  if (item.tool_name === 'browser.g3_dispatch' && (!item.g3_preview || !item.g3_hash || !item.g3_screenshot)) {
    return { error: '预览不可用，请拒绝后重新准备' }
  }
  if (item.tool_name === 'browser.g3_dispatch') {
    return { body: { expected_arg: item.kind === 'tool' ? item.arg : undefined, expected_hash: item.g3_hash } }
  }
  if (item.kind === 'tool') return { body: { expected_arg: item.arg } }
  return { body: {} }
}

export function markInboxRead(token: string, runId: number) {
  return postJson(token, `/api/inbox/${runId}/read`, {})
}

export function markInboxAllRead(token: string) {
  return postJson(token, '/api/inbox/read-all', {})
}

/** Inbox rows and website-approval requests decide through the existing approval route. */
export function postInboxApproval(token: string, approvalId: string, approve: boolean) {
  const action = approve ? 'approve' : 'reject'
  return postJson(token, `/api/approvals/${encodeURIComponent(approvalId)}/${action}`, {})
}

export function postApprovalInbox(token: string, id: string, action: 'approve' | 'reject', body: unknown) {
  return postJson(token, `/api/approval-inbox/${encodeURIComponent(id)}/${action}`, body)
}
