import { useState } from 'react'
import { DiffStat } from './TaskParts'
import './chatCards.css'

export type ChangeCard = {
  job_id: string
  files: number
  additions: number
  deletions: number
  state?: string
  outcome?: string
}

export type DelegationCard = {
  id?: string
  from_agent: string
  to_agent: string
  from_name?: string
  to_name?: string
  status: string
  result?: string
}

function delegationLabel(status: string): string {
  if (status === 'done' || status === '完成') return '完成'
  if (status === 'failed') return '没完成'
  if (status === 'dead') return '已停止'
  return '进行中'
}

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
  const [detail, setDetail] = useState('')
  const [busy, setBusy] = useState(false)
  const files = card.files || 0

  const loadDiff = async () => {
    if (diffOpen) { setDiffOpen(false); return }
    setDiffOpen(true)
    if (diff || diffError) return
    try {
      const response = await fetch(`/api/jobs/${encodeURIComponent(card.job_id)}/diff`, {
        headers: { Authorization: `Bearer ${token}` },
      })
      const body = await response.json().catch(() => ({}))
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
      setOutcome(action === 'apply'
        ? '已经交给你确认。批准之后才会写进项目。'
        : '已经交给你确认。批准之后才会丢掉这些改动。')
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
      <p className="chat-stream-card-title">改了 {files} 个文件 <DiffStat additions={stats.additions} deletions={stats.deletions} /></p>
      <div className="chat-stream-card-actions">
        <button type="button" onClick={() => void loadDiff()} aria-expanded={diffOpen}>看差异</button>
        <button type="button" className="primary" disabled={busy} onClick={() => void post('apply')}>应用</button>
        <button type="button" disabled={busy} onClick={() => void post('discard')}>丢弃</button>
        <button type="button" onClick={onContinue}>继续改</button>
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

export function DelegationCardView({ card }: { card: DelegationCard }) {
  const from = who(card.from_name, card.from_agent)
  const to = who(card.to_name, card.to_agent)
  const label = delegationLabel(card.status)
  const result = (card.result || '').trim()
  return (
    <section className="chat-stream-card" aria-label="委派">
      <p className="chat-stream-card-title">{from} 交给 {to} · {label}</p>
      {result && (
        <details className="chat-stream-card-result">
          <summary>查看结果</summary>
          <pre>{result}</pre>
        </details>
      )}
    </section>
  )
}
