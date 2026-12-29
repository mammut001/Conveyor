import { useEffect, useState } from 'react'
import { replyBody } from '../replyBody'
import { DiffStat } from './TaskParts'
import './chatCards.css'

export type ChangeCard = {
  job_id: string
  files: number
  additions: number
  deletions: number
  state?: string
  /** '' | pending | applied | discarded | rejected — the newest Apply/Discard decision. */
  decision?: string
  outcome?: string
  /** Raw result text from the apply step. Shown only under 技术细节. */
  detail?: string
}

export type DelegationCard = {
  id?: string
  /** The assistant whose conversation shows this card; cancel acts as that assistant. */
  agent_id?: string
  cancellable?: boolean
  from_agent: string
  to_agent: string
  from_name?: string
  to_name?: string
  status: string
  result?: string
}

function delegationLabel(status: string): string {
  if (status === 'done' || status === '完成') return '完成'
  if (status === 'queued') return '排队中'
  if (status === 'failed') return '没完成，会再试'
  if (status === 'dead') return '已停止'
  return '进行中'
}

/** A decision on the server, or one this card just asked for, hides 应用 / 丢弃. */
const DECIDED = new Set(['pending', 'applied', 'discarded'])

function who(name: string | undefined, id: string): string {
  const text = (name || '').trim()
  return text || (id === 'default' ? '默认助手' : id || '助手')
}

export function ChangeCardView({ card, token, onDecided, onContinue }: {
  card: ChangeCard
  token: string
  onDecided?: () => void
  onContinue?: () => void
}) {
  const [stats, setStats] = useState({ additions: card.additions || 0, deletions: card.deletions || 0 })
  const [diff, setDiff] = useState('')
  const [diffOpen, setDiffOpen] = useState(false)
  const [diffError, setDiffError] = useState('')
  const [outcome, setOutcome] = useState(card.outcome || '')
  const [decision, setDecision] = useState(card.decision || '')
  const [detail, setDetail] = useState(card.detail || '')
  const [busy, setBusy] = useState(false)
  const files = card.files || 0

  // History refreshes carry the server's newest decision (approved in 待处理, rejected, expired).
  useEffect(() => {
    setDecision(card.decision || '')
    setOutcome(card.outcome || '')
    setDetail(card.detail || '')
  }, [card.decision, card.outcome, card.detail])

  const loadDiff = async () => {
    if (diffOpen) { setDiffOpen(false); return }
    setDiffOpen(true)
    if (diff || diffError) return
    try {
      const response = await fetch(`/api/jobs/${encodeURIComponent(card.job_id)}/diff`, {
        headers: { Authorization: `Bearer ${token}` },
      })
      const body = await replyBody(response)
      if (!response.ok) {
        setDiffError('差异没读出来。')
        setDetail(String(body.error || body.message || ''))
        return
      }
      const additions = Number(body.stats?.additions || 0)
      const deletions = Number(body.stats?.deletions || 0)
      if (additions || deletions) setStats({ additions, deletions })
      const text = String(body.diff || '')
      setDiff(text.length > 8000 ? `${text.slice(0, 8000)}\n…后面省略了` : text)
    } catch (reason) {
      setDiffError('差异没读出来。')
      setDetail(reason instanceof Error ? reason.message : '')
    }
  }

  const post = async (action: 'apply' | 'discard') => {
    setBusy(true)
    setDetail('')
    try {
      const response = await fetch(`/api/jobs/${encodeURIComponent(card.job_id)}/${action}`, {
        method: 'POST',
        headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' },
        body: '{}',
      })
      const body = await response.json().catch(() => ({}))
      if (!response.ok) {
        setOutcome(action === 'apply' ? '没能提交应用。' : '没能提交丢弃。')
        setDetail(String(body.error || body.message || ''))
        return
      }
      setDecision('pending')
      setOutcome(action === 'apply'
        ? '等你确认：在待处理里批准后才会写进项目。'
        : '等你确认：在待处理里批准后才会丢掉这些改动。')
      onDecided?.()
    } catch (reason) {
      setOutcome(action === 'apply' ? '没能提交应用。' : '没能提交丢弃。')
      setDetail(reason instanceof Error ? reason.message : '')
    } finally {
      setBusy(false)
    }
  }

  return (
    <section className="chat-stream-card" aria-label="改动">
      <p className="chat-stream-card-title">
        {files > 0 ? `改了 ${files} 个文件` : '代码改动'}
        {(stats.additions > 0 || stats.deletions > 0) && <> <DiffStat additions={stats.additions} deletions={stats.deletions} /></>}
      </p>
      <div className="chat-stream-card-actions">
        {files > 0 && <button type="button" onClick={() => void loadDiff()} aria-expanded={diffOpen}>看差异</button>}
        {files > 0 && !DECIDED.has(decision) && <>
          <button type="button" className="primary" disabled={busy} onClick={() => void post('apply')}>应用</button>
          <button type="button" disabled={busy} onClick={() => void post('discard')}>丢弃</button>
        </>}
        {decision !== 'discarded' && <button type="button" onClick={onContinue}>继续改</button>}
      </div>
      {outcome && <p className="chat-stream-card-outcome" role="status">{outcome}</p>}
      {diffOpen && (
        diffError
          ? <p className="chat-stream-card-outcome" role="status">{diffError}</p>
          : <pre className="chat-stream-card-diff">{diff || '正在读取差异…'}</pre>
      )}
      {detail && (
        <details className="chat-stream-card-tech">
          <summary>技术细节</summary>
          <code>{detail}</code>
        </details>
      )}
    </section>
  )
}

export function DelegationCardView({ card, token }: { card: DelegationCard; token?: string }) {
  const from = who(card.from_name, card.from_agent)
  const to = who(card.to_name, card.to_agent)
  const [status, setStatus] = useState(card.status)
  const [stopping, setStopping] = useState(false)
  const [error, setError] = useState<{ text: string; detail: string } | null>(null)
  useEffect(() => { setStatus(card.status) }, [card.status])
  const label = delegationLabel(status)
  const result = (card.result || '').trim()
  const canStop = Boolean(card.cancellable && card.id && card.agent_id && token)
    && ['queued', 'leased', 'failed'].includes(status)

  const stop = async () => {
    if (!card.id || !card.agent_id || !token) return
    setStopping(true)
    setError(null)
    try {
      const response = await fetch('/api/agent-screens/cancel', {
        method: 'POST',
        headers: {
          Authorization: `Bearer ${token}`,
          'Content-Type': 'application/json',
          'X-Requested-With': 'XMLHttpRequest',
        },
        body: JSON.stringify({ agent_id: card.agent_id, task_id: card.id }),
      })
      const body = await response.json().catch(() => ({}))
      if (!response.ok) {
        setError({ text: '没能停止这次委派，请再试一次。', detail: String(body.error || `HTTP ${response.status}`) })
        return
      }
      // false means it already finished or was stopped elsewhere; the next refresh shows which.
      if (body.cancelled) setStatus('dead')
    } catch (reason) {
      setError({ text: '没能停止这次委派，请再试一次。', detail: reason instanceof Error ? reason.message : '' })
    } finally {
      setStopping(false)
    }
  }

  return (
    <section className="chat-stream-card" aria-label="委派">
      <p className="chat-stream-card-title">{from} 交给 {to} · {label}</p>
      {canStop && (
        <div className="chat-stream-card-actions">
          <button type="button" disabled={stopping} onClick={() => void stop()}>
            {stopping ? '正在停止…' : '停止委派'}
          </button>
        </div>
      )}
      {error && (
        <div className="chat-stream-card-outcome" role="alert">
          <p>{error.text}</p>
          {error.detail && <details className="chat-stream-card-tech"><summary>技术细节</summary><code>{error.detail}</code></details>}
        </div>
      )}
      {result && (
        <details className="chat-stream-card-result">
          <summary>查看结果</summary>
          {/* Another assistant's output: text only, never HTML or markdown. */}
          <pre>{result}</pre>
        </details>
      )}
    </section>
  )
}
