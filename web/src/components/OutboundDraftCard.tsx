import { useState } from 'react';
import { ChatRequestError, describeChatError, formatChatTime } from './chatFormat';
import { timeMs } from '../pending/rows';

const FIELD_LABELS: Record<string, string> = {
  to: '收件人', cc: '抄送', bcc: '密送', subject: '主题', body: '正文',
  repo: '仓库', number: '编号', title: '标题', payload: '内容',
};

/** What the draft endpoint answered: only the first is final, the last one may already have gone out. */
export type DraftOutcome = 'sent' | 'denied' | 'needs_reconciliation';

type Card = {
  id: string;
  tool_name?: string;
  draft?: Record<string, string> | null;
  draft_hash?: string;
  expires_at?: number | string;
  save_only?: boolean;
  repo_editable?: boolean;
};

export function OutboundDraftCard({ item, token, onDone }: {
  item: Card; token: string; onDone: (outcome: DraftOutcome) => void;
}) {
  const [draft, setDraft] = useState<Record<string, string>>({ ...(item.draft || {}) });
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [warning, setWarning] = useState('');
  const [uncertain, setUncertain] = useState(false);
  const expiry = timeMs(item.expires_at);
  const expiryMs = expiry > 0 ? expiry : 0;
  const expired = expiryMs > 0 && expiryMs <= Date.now();

  const submit = async (decision: 'send' | 'deny' | 'save') => {
    setBusy(true);
    setError('');
    try {
      const response = await fetch(`/api/approval-inbox/${encodeURIComponent(item.id)}/draft`, {
        method: 'POST',
        headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' },
        body: JSON.stringify({ expected_hash: item.draft_hash, draft, decision }),
      });
      const raw = await response.json().catch(() => null);
      const result = raw && typeof raw === 'object' ? raw as { error?: unknown; status?: unknown } : {};
      if (!response.ok) throw new ChatRequestError(typeof result.error === 'string' ? result.error : '', response.status);
      const status = result.status;
      if (status !== 'sent' && status !== 'denied') {
        if (decision === 'send' || status === 'needs_reconciliation') {
          // The write may have gone out: say so and keep the card, so nothing is sent twice.
          setWarning('无法确认是否已经发出。请不要重试，先到对方那里核对一下。');
          setUncertain(true);
          onDone('needs_reconciliation');
          return;
        }
        setError('返回结果无法确认，请刷新查看状态。');
        return;
      }
      onDone(status);
    } catch (e) {
      setError(describeChatError(e, { fallback: '草稿没有处理成功，请再试一次', network: '网络中断，草稿没有处理成功，请再试一次' }).message);
    } finally {
      setBusy(false);
    }
  };

  const locked = busy || expired || uncertain;

  return <article className="memory-card" style={{ padding: 16, display: 'flex', flexDirection: 'column', gap: 12 }}>
    <div style={{ display: 'flex', justifyContent: 'space-between', gap: 8 }}>
      <strong>待发送草稿 · {item.tool_name}</strong>
      <span className="memory-secondary">{expiryMs ? `${formatChatTime(expiryMs)} 前有效` : ''}</span>
    </div>
    <p className="memory-secondary">请检查或修改每一项。按「发送」之前不会发出任何内容，而且只能发送一次。</p>
    {Object.entries(draft).map(([name, value]) => (
      <label key={name} style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
        <span style={{ fontSize: 12, fontWeight: 600 }}>{FIELD_LABELS[name] || name}</span>
        {name === 'body' || name === 'payload' ?
          <textarea className="memory-input" style={{ minHeight: 120, width: '100%' }}
            value={value} disabled={locked}
            onChange={e => setDraft(d => ({ ...d, [name]: e.target.value }))} /> :
          <input className="memory-input" style={{ width: '100%' }} value={value}
            disabled={locked || (name === 'repo' && !item.repo_editable)}
            onChange={e => setDraft(d => ({ ...d, [name]: e.target.value }))} />
        }
      </label>
    ))}
    <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
      <button type="button" className="action-btn" disabled={locked}
        onClick={() => void submit('send')}>{busy ? '处理中…' : '发送'}</button>
      {item.save_only && <button type="button" className="action-btn" disabled={locked}
        onClick={() => void submit('save')}>只保存为草稿</button>}
      <button type="button" className="action-btn memory-btn-danger" disabled={locked}
        onClick={() => void submit('deny')}>拒绝发送</button>
    </div>
    {error && <div role="alert" className="memory-error">{error}</div>}
    {warning && <div role="alert" className="memory-error">{warning}</div>}
    {expired && <div role="alert" className="memory-error">草稿已过期，请重新生成。</div>}
  </article>;
}
