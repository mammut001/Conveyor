import { Suspense, useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { requestError, send } from '../http/request'
import { formatWhen, friendlyError } from '../ux/knowledgeKit'
import {
  approvalAsIsBody, markInboxRead, postApprovalInbox, postError, postInboxApproval,
  type ApprovalDecideInput,
} from '../pending/actions'
import {
  applyHandled, rowsFromApprovals, rowsFromBrowser, rowsFromGoals, rowsFromInbox, splitRows, UNHEARD,
  type PendingActionKind, type PendingG3Preview, type PendingRow,
} from '../pending/rows'
import { pendingAnchorFromLocation, type PendingAnchor } from '../ux/shellNav'
import { OutboundDraftCard, type DraftOutcome } from './OutboundDraftCard'

export type PendingFlags = {
  inbox: boolean
  approvals: boolean
  goals: boolean
  browser: boolean
}

export type PendingCounts = {
  inbox?: number
  approvals?: number
  goals?: number
  browser?: number
}

type SourceName = 'inbox' | 'approvals' | 'goals' | 'browser'

const SOURCE_LABEL: Record<SourceName, string> = {
  inbox: '收件箱', approvals: '审批', goals: '目标', browser: '网站授权',
}

type Problem = { text: string; detail?: string }

function decideOutcome(
  toolName: string | undefined,
  status: string,
  result: string,
  executed?: boolean,
): { outcome: string } | { error: string } {
  // Handle blocked, expired, and already-resolved statuses before 'rejected'/'accepted'
  // so a blocked reject is never shown as 已拒绝.
  if (status === 'unavailable') return { error: result || '审批状态暂时不可验证，请稍后重试。' }
  if (status === 'kill_switch_on') return { error: result || '紧急开关已开启，未执行' }
  if (status === 'unauthorized') return { error: result || '无权处理这条审批' }
  if (status === 'unknown') return { error: result || '审批状态未知，未执行' }
  if (status === 'already_decided') return { outcome: result || '已在别处处理' }
  if (status === 'lane_busy') return { error: result || '现在有别的任务在执行，还没有删除任何东西。等它结束后再点一次「批准」；如果卡片过期了，请重新发一次删除请求。' }
  if (status === 'expired') return { outcome: '已过期' }
  if (status === 'failed') return { error: result || '删除没有完成，请先检查，再重新发送删除请求。' }
  if (status === 'rejected') {
    if (executed === false) return { error: result || '拒绝未执行' }
    if (executed === undefined) {
      if (result.startsWith('审批状态暂时不可验证')) return { error: result }
      if (result.startsWith('该审批已在其他端处理')) return { outcome: result }
      if (result.startsWith('确认已过期或无效') || result.startsWith('没有待确认的操作')) return { outcome: '已过期' }
    }
    return { outcome: '已拒绝' }
  }
  if (status !== 'accepted') return { outcome: '结果不确定' }
  if (executed === true) return { outcome: '已批准' }
  if (executed === false) {
    if (toolName === 'browser.g3_dispatch' && /needs_reconciliation|browser submit uncertain/i.test(result)) {
      return { outcome: `结果不确定，请勿重试：${result}` }
    }
    return { outcome: result ? `已批准，但没有执行：${result}` : '已批准，但没有执行' }
  }
  // Older servers omit `executed`; keep the existing text-based fallback.
  if (result.startsWith('审批状态暂时不可验证')) return { error: result }
  if (result.startsWith('该审批已在其他端处理')) return { outcome: '已在别处处理' }
  if (result.startsWith('确认已过期或无效')) return { outcome: '已过期' }
  if (toolName === 'browser.g3_dispatch' && result) {
    if (/needs_reconciliation|browser submit uncertain/i.test(result)) {
      return { outcome: `结果不确定，请勿重试：${result}` }
    }
    if (/^G3 submit completed/i.test(result)) return { outcome: '已批准' }
    return { outcome: `未提交：${result}` }
  }
  return { outcome: '已批准' }
}

async function readList(token: string, path: string, key: string): Promise<unknown[]> {
  const res = await send(token, path, { cache: 'no-store' })
  if (res.status === 409) return []
  if (!res.ok) throw await requestError(res)
  const data = await res.json().catch(() => null)
  if (!data || typeof data !== 'object') throw new Error('bad shape')
  const list = (data as Record<string, unknown>)[key]
  if (!Array.isArray(list)) throw new Error('bad shape')
  return list
}

function problemFrom(failed: { label: string; raw: string }[]): Problem | null {
  if (!failed.length) return null
  const text = failed.length === 1
    ? `${failed[0].label}没加载出来，其他的还在。`
    : '有几项没加载出来，其他的还在。'
  const detail = failed
    .map(item => item.raw.trim())
    .filter(Boolean)
    .join('\n')
  return { text, detail: detail || undefined }
}

export function PendingPanel({
  token, flags, onCounts, onReplyGoal, onOpenBrowser, routines,
}: {
  token: string
  flags: PendingFlags
  onCounts?: (counts: PendingCounts) => void
  onReplyGoal?: (goal: { id: string; repoId: string }) => void
  onOpenBrowser?: () => void
  /** 定时任务 / 提醒。Folded away so the list stays one page. */
  routines?: ReactNode
}) {
  const [inbox, setInbox] = useState<unknown[]>([])
  const [approvals, setApprovals] = useState<unknown[]>([])
  const [goals, setGoals] = useState<unknown[]>([])
  const [browser, setBrowser] = useState<unknown[]>([])
  const [approvalRaw, setApprovalRaw] = useState<Record<string, ApprovalDecideInput>>({})
  const [problem, setProblem] = useState<Problem | null>(null)
  const [loaded, setLoaded] = useState(false)
  const [handled, setHandled] = useState<PendingRow[]>([])
  const [busyKey, setBusyKey] = useState('')
  const [rowError, setRowError] = useState<{ key: string; text: string; detail?: string } | null>(null)
  const [historyOpen, setHistoryOpen] = useState(false)
  // Stay mounted after the first open so a half-typed routine survives folding.
  const [routinesMounted, setRoutinesMounted] = useState(false)
  const [locatedId, setLocatedId] = useState('')
  const fetchGen = useRef(0)
  const onCountsRef = useRef(onCounts)
  onCountsRef.current = onCounts

  const load = useCallback(async () => {
    const gen = ++fetchGen.current
    const failed: { label: string; raw: string }[] = []
    const take = async (name: SourceName, enabled: boolean, path: string, key: string) => {
      if (!enabled) return [] as unknown[]
      try {
        return await readList(token, path, key)
      } catch (err) {
        const friendly = friendlyError(err, `${SOURCE_LABEL[name]}没加载出来`)
        failed.push({ label: SOURCE_LABEL[name], raw: friendly.detail || friendly.raw || '' })
        return null
      }
    }
    const [inboxItems, approvalItems, goalItems, browserItems] = await Promise.all([
      take('inbox', flags.inbox, '/api/inbox?limit=50', 'items'),
      take('approvals', flags.approvals, '/api/approval-inbox', 'items'),
      take('goals', flags.goals, '/api/supervisor/goals', 'goals'),
      take('browser', flags.browser, '/api/browser/approvals', 'approvals'),
    ])
    if (gen !== fetchGen.current) return
    if (inboxItems) setInbox(inboxItems)
    if (approvalItems) {
      setApprovals(approvalItems)
      const raw: Record<string, ApprovalDecideInput> = {}
      for (const item of approvalItems) {
        if (item && typeof item === 'object' && 'id' in item) raw[String((item as { id: unknown }).id)] = item as ApprovalDecideInput
      }
      setApprovalRaw(raw)
    }
    if (goalItems) setGoals(goalItems)
    if (browserItems) setBrowser(browserItems)
    setProblem(problemFrom(failed))
    setLoaded(true)
    const counts: PendingCounts = {}
    if (inboxItems) counts.inbox = rowsFromInbox(inboxItems).filter(row => row.open).length
    if (approvalItems) counts.approvals = rowsFromApprovals(approvalItems).length
    if (goalItems) counts.goals = rowsFromGoals(goalItems).length
    if (browserItems) counts.browser = rowsFromBrowser(browserItems).filter(row => row.open).length
    if (!flags.inbox) counts.inbox = 0
    if (!flags.approvals) counts.approvals = 0
    if (!flags.goals) counts.goals = 0
    if (!flags.browser) counts.browser = 0
    onCountsRef.current?.(counts)
  }, [token, flags.inbox, flags.approvals, flags.goals, flags.browser])

  useEffect(() => {
    void load()
    const timer = window.setInterval(() => {
      if (document.visibilityState === 'visible') void load()
    }, 15_000)
    return () => window.clearInterval(timer)
  }, [load])

  const { open, history } = useMemo(() => {
    const live = [
      ...rowsFromInbox(inbox),
      ...rowsFromApprovals(approvals),
      ...rowsFromGoals(goals),
      ...rowsFromBrowser(browser),
    ]
    return splitRows(applyHandled(live, handled))
  }, [inbox, approvals, goals, browser, handled])

  const anchor = pendingAnchorFromLocation()
  const anchorSource = anchor?.source
  const anchorId = anchor?.id
  const anchorKey = anchor ? `${anchor.source}:${anchor.id || ''}` : ''
  // A push link scrolls to its row once. Polls reorder the list, so the effect re-runs, but
  // the same link never scrolls twice; a new hash or ?approval= is a new key.
  const locatedAnchor = useRef('')
  useEffect(() => {
    if (!loaded || !anchorKey || locatedAnchor.current === anchorKey) return
    const row = locateRow(anchorSource ? { source: anchorSource, id: anchorId } : null, open, history)
    if (!row) {
      setLocatedId('')
      return
    }
    locatedAnchor.current = anchorKey
    if (!row.open) setHistoryOpen(true)
    setLocatedId(row.domId)
  }, [loaded, anchorKey, anchorSource, anchorId, open, history])

  // Scroll once the row is on screen (a 历史 row renders only after its section opens).
  useEffect(() => {
    if (!locatedId) return
    document.getElementById(locatedId)?.scrollIntoView({ block: 'center' })
  }, [locatedId])

  const finish = (row: PendingRow, outcome: string, uncertain = false) => {
    setHandled(prev => [...prev.filter(item => item.key !== row.key), { ...row, open: false, outcome, uncertain }])
    setRowError(null)
  }

  /** The press reached the server, but its reply was cut off. The lists on the page are older than
   *  the press: only one that is read after it can say that the row still waits. */
  const finishUnheard = (row: PendingRow) => {
    finish(row, UNHEARD, true)
    const without = (rowsFrom: (items: unknown) => PendingRow[]) => (items: unknown[]) =>
      items.filter(item => !rowsFrom([item]).some(other => other.approvalId === row.approvalId))
    setInbox(without(rowsFromInbox))
    setApprovals(without(rowsFromApprovals))
    setBrowser(without(rowsFromBrowser))
  }

  // An uncertain send is not 已处理: the card keeps its warning up, and the next poll turns the
  // row into the server's read-only incident instead of a duplicate send. If the draft is gone
  // from the list by then, 历史 keeps the warning.
  const onDraftFinished = (row: PendingRow, outcome: DraftOutcome) => {
    if (outcome === 'needs_reconciliation') {
      finish(row, '结果不确定，请到对方那里核对，不要重试', true)
      return
    }
    finish(row, outcome === 'sent' ? '已发送' : '已拒绝')
    void load()
  }

  const run = async (row: PendingRow, kind: PendingActionKind) => {
    if (busyKey) return
    setBusyKey(row.key)
    setRowError(null)
    try {
      if (kind === 'reply' && row.goalId) {
        onReplyGoal?.({ id: row.goalId, repoId: row.repoId || '' })
        return
      }
      if (kind === 'open' && row.inboxId != null) {
        const posted = await markInboxRead(token, row.inboxId)
        if (!posted.ok) throw postError(posted)
        finish(row, '已读')
      } else if (kind === 'open' && row.source === 'browser') {
        finish(row, '已查看')
        onOpenBrowser?.()
        return
      } else if ((kind === 'approve' || kind === 'reject') && row.approvalId) {
        const inApprovals = row.source === 'approval'
        const raw = inApprovals ? approvalRaw[row.approvalId] : undefined
        let seen = {}
        if (inApprovals && kind === 'approve') {
          // The approval inbox checks that what is approved is what the page showed.
          if (!raw) throw new Error('这条审批已经不在了')
          const built = approvalAsIsBody(raw)
          if ('error' in built) throw new Error(built.error)
          seen = built.body
        }
        const posted = inApprovals
          ? await postApprovalInbox(token, row.approvalId, kind, seen)
          : await postInboxApproval(token, row.approvalId, kind === 'approve')
        if (posted.status === 404) {
          // Gone. After a reply that was cut off, that may as well be our own first press.
          const pressedBefore = handled.some(item => item.key === row.key && item.uncertain)
          finish(row, pressedBefore ? UNHEARD : '已过期')
        } else if (!posted.ok) {
          throw postError(posted)
        } else if (!posted.data) {
          finishUnheard(row)
        } else {
          const { data } = posted
          const status = typeof data.status === 'string' ? data.status : inApprovals ? '' : (kind === 'approve' ? 'accepted' : 'rejected')
          const result = typeof data.result === 'string' ? data.result : ''
          const executed = typeof data.executed === 'boolean' ? data.executed : undefined
          const decided = decideOutcome(raw?.tool_name, status, result, executed)
          if ('error' in decided) {
            setRowError({ key: row.key, text: decided.error })
            await load()
            return
          }
          finish(row, decided.outcome)
        }
      } else if (kind === 'open') {
        finish(row, '已查看')
      }
      await load()
    } catch (err) {
      const friendly = friendlyError(err, '没处理成，请重试')
      setRowError({ key: row.key, text: friendly.message, detail: friendly.detail || friendly.raw || undefined })
    } finally {
      setBusyKey('')
    }
  }

  const openCount = open.length
  useEffect(() => {
    if (!loaded) return
    onCountsRef.current?.({
      inbox: open.filter(row => row.source === 'inbox').length,
      approvals: open.filter(row => row.source === 'approval').length,
      goals: open.filter(row => row.source === 'goal').length,
      browser: open.filter(row => row.source === 'browser').length,
    })
  }, [loaded, openCount, open])

  return <div className="pending-page">
    {problem && <div className="pending-alert" role="alert">
      <p>{problem.text}</p>
      {problem.detail && <details className="pending-tech">
        <summary>技术细节</summary>
        <pre>{problem.detail}</pre>
      </details>}
    </div>}
    {!loaded && <p className="pending-empty">加载中…</p>}
    {loaded && open.length === 0 && <p className="pending-empty">现在没有要处理的事。</p>}
    {open.length > 0 && <ul className="pending-list" aria-label="待处理">
      {open.map(row => <Row key={row.key} row={row} token={token} located={locatedId === row.domId} busy={busyKey === row.key} error={rowError?.key === row.key ? rowError : null} onAction={kind => void run(row, kind)} onDraftDone={outcome => onDraftFinished(row, outcome)} />)}
    </ul>}
    <details className="pending-history" open={historyOpen} onToggle={event => setHistoryOpen((event.currentTarget as HTMLDetailsElement).open)}>
      <summary>历史{history.length > 0 ? `（${history.length}）` : ''}</summary>
      {history.length === 0
        ? <p className="pending-empty">还没有处理过的事。</p>
        : <ul className="pending-list" aria-label="历史">
          {history.map(row => <Row key={row.key} row={row} token={token} located={locatedId === row.domId} busy={false} error={null} onAction={kind => void run(row, kind)} onDraftDone={outcome => onDraftFinished(row, outcome)} />)}
        </ul>}
    </details>
    {routines && <details className="pending-routines" onToggle={event => {
      if ((event.currentTarget as HTMLDetailsElement).open) setRoutinesMounted(true)
    }}>
      <summary>定时任务</summary>
      {/* Own boundary: this panel is lazy, and suspending here would blank the whole page. */}
      {routinesMounted && <Suspense fallback={<p className="kn-loading">加载中…</p>}>{routines}</Suspense>}
    </details>}
  </div>
}

function locateRow(anchor: PendingAnchor | null, open: PendingRow[], history: PendingRow[]): PendingRow | null {
  if (!anchor) return null
  const rows = [...open, ...history]
  if (anchor.source === 'approval') {
    if (anchor.id) return rows.find(row => row.approvalId === anchor.id || row.domId === `pwa-review-${anchor.id}`) || null
    return rows.find(row => row.source === 'approval') || null
  }
  return rows.find(row => row.source === 'inbox') || null
}

function Row({ row, token, located, busy, error, onAction, onDraftDone }: {
  row: PendingRow
  token: string
  located: boolean
  busy: boolean
  error: { text: string; detail?: string } | null
  onAction: (kind: 'approve' | 'reject' | 'open' | 'reply') => void
  onDraftDone: (outcome: DraftOutcome) => void
}) {
  const when = row.at ? formatWhen(row.at) : ''
  // 批准 posts the preview hash, so a missing preview must stop it, not just be mentioned.
  const approveDisabled = busy || Boolean(row.approveBlocked)
  const card = row.draftCard
  return <li id={row.domId} className={`pending-row${row.open ? '' : ' is-history'}${located ? ' is-located' : ''}`} data-source={row.source} data-open={row.open ? 'true' : 'false'}>
    <div className="pending-row-copy">
      <div className="pending-row-head">
        <span className="pending-source">{row.sourceLabel}</span>
        <strong>{row.who}</strong>
        {when && <time dateTime={new Date(row.at).toISOString()}>{when}</time>}
      </div>
      <p>{row.detail}</p>
      {row.preview && <G3Preview preview={row.preview} readOnly={Boolean(row.reconciliation)} />}
      {row.approveBlocked && <p className="pending-blocked" role="status">{row.approveBlocked}</p>}
      {row.extra && row.extra.length > 0 && <details className="pending-detail">
        <summary>查看详情</summary>
        <dl>
          {row.extra.map(item => <div key={item.label}>
            <dt>{item.label}</dt>
            <dd>{item.long ? <pre className="pending-value-long">{item.value}</pre> : item.value}</dd>
          </div>)}
        </dl>
      </details>}
      {row.outcome && <span className="pending-outcome">{row.outcome}</span>}
      {row.technical && <details className="pending-tech">
        <summary>技术细节</summary>
        <pre>{row.technical}</pre>
      </details>}
      {!error && row.uncertain && row.primary?.kind === 'approve' && <p className="pending-row-error" role="alert">
        处理的结果没有传回来。这条还在等你处理，可以再点一次。
      </p>}
      {error && <p className="pending-row-error" role="alert">
        {error.text}
        {error.detail && <details className="pending-tech"><summary>技术细节</summary><pre>{error.detail}</pre></details>}
      </p>}
    </div>
    {card && row.approvalId && row.open && <div className="pending-draft">
      {/* Send / deny go to the draft endpoint, which /approve and /reject refuse. */}
      <OutboundDraftCard
        item={{
          id: row.approvalId,
          tool_name: card.toolName,
          draft: card.draft,
          draft_hash: card.hash,
          expires_at: card.expiresAt,
          save_only: card.saveOnly,
          repo_editable: card.repoEditable,
        }}
        token={token}
        onDone={onDraftDone}
      />
    </div>}
    {row.primary && <div className="pending-actions">
      {row.secondary && <button type="button" className="pending-button" disabled={busy} onClick={() => onAction(row.secondary!.kind)}>{busy ? '处理中…' : row.secondary.label}</button>}
      <button type="button" className="pending-button pending-button-primary" disabled={approveDisabled} onClick={() => onAction(row.primary!.kind)}>
        {busy ? '处理中…' : row.primary.label}
      </button>
    </div>}
  </li>
}

/** The exact form the server holds: target, method, the field values it sends, the hash and the shot. */
function G3Preview({ preview, readOnly }: { preview: PendingG3Preview; readOnly: boolean }) {
  return <div className="pending-preview">
    <p><strong>提交地址</strong> {preview.method} {preview.target}</p>
    {preview.url && <p><strong>来源页面</strong> {preview.url}</p>}
    {preview.fields.length > 0 && <>
      <p><strong>{readOnly ? '当时提交的字段' : '将原样提交的字段'}</strong></p>
      <dl className="pending-fields">
        {preview.fields.map(([name, value], index) => <div key={`${name}-${index}`}>
          <dt>{name}</dt>
          <dd>{value}</dd>
        </div>)}
      </dl>
    </>}
    <p className="pending-hash"><strong>SHA-256</strong> {preview.hash}</p>
    <img src={preview.screenshot} alt="批准前截取的页面截图" />
  </div>
}
