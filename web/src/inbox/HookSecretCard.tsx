import { useState } from 'react';
import type { Dispatch, SetStateAction } from 'react';
import { copyText } from '../components/CopyButton';
import type { CreatedHookInfo } from './types';

const COPY_BY_HAND = '复制没有成功，请选中后手动复制。';

export type HookSecretCardProps = {
  createdHookInfo: CreatedHookInfo;
  setCreatedHookInfo: Dispatch<SetStateAction<CreatedHookInfo | null>>;
};

export function HookSecretCard({ createdHookInfo, setCreatedHookInfo }: HookSecretCardProps) {
  const [copiedSecret, setCopiedSecret] = useState(false);
  const [copiedCurl, setCopiedCurl] = useState(false);
  const [copyFailure, setCopyFailure] = useState<'secret' | 'curl' | ''>('');

  async function copyField(kind: 'secret' | 'curl', text: string, origin: HTMLElement) {
    try {
      await copyText(text, origin);
    } catch {
      if (kind === 'secret') setCopiedSecret(false);
      else setCopiedCurl(false);
      setCopyFailure(kind);
      return;
    }
    setCopyFailure(current => current === kind ? '' : current);
    if (kind === 'secret') {
      setCopiedSecret(true);
      setTimeout(() => setCopiedSecret(false), 2000);
    } else {
      setCopiedCurl(true);
      setTimeout(() => setCopiedCurl(false), 2000);
    }
  }

  const fullHookUrl = createdHookInfo
    ? (typeof window !== 'undefined' ? `${window.location.origin}${createdHookInfo.path}` : createdHookInfo.path)
    : '';
  const curlSnippet = createdHookInfo
    ? `BODY='{"event":"ping"}'\nSECRET='${createdHookInfo.secret}'\nSIG=$(printf '%s' "$BODY" | openssl dgst -sha256 -hmac "$SECRET" | awk '{print $NF}')\ncurl -X POST "${fullHookUrl}" \\\n  -H "Content-Type: application/json" \\\n  -H "X-Conveyor-Signature: sha256=$SIG" \\\n  -d "$BODY"`
    : '';

  return (
    <section className="kn-card kn-hook-card" aria-label="Webhook 信息">
      <div className="kn-hook-head">
        <div>
          <strong>“{createdHookInfo.routineName}”的 Webhook 信息</strong>
          <p className="kn-hook-warning">密钥只显示这一次，请现在复制保存。</p>
        </div>
        <button type="button" className="kn-btn" onClick={() => setCreatedHookInfo(null)}>关闭</button>
      </div>
      <div className="kn-hook-field">
        <span>Webhook 地址</span>
        <code>{fullHookUrl}</code>
      </div>
      <div className="kn-hook-field">
        <div className="kn-hook-field-head">
          <span>密钥</span>
          <button
            type="button"
            className="kn-btn kn-btn-small"
            onClick={event => { void copyField('secret', createdHookInfo.secret, event.currentTarget); }}
          >
            {copiedSecret ? '已复制' : '复制密钥'}
          </button>
        </div>
        <code>{createdHookInfo.secret}</code>
        {copyFailure === 'secret' && <p role="alert" className="kn-field-error">{COPY_BY_HAND}</p>}
      </div>
      <div className="kn-hook-field">
        <div className="kn-hook-field-head">
          <span>curl 示例（可直接复制）</span>
          <button
            type="button"
            className="kn-btn kn-btn-small"
            onClick={event => { void copyField('curl', curlSnippet, event.currentTarget); }}
          >
            {copiedCurl ? '已复制' : '复制 curl'}
          </button>
        </div>
        <pre>{curlSnippet}</pre>
        {copyFailure === 'curl' && <p role="alert" className="kn-field-error">{COPY_BY_HAND}</p>}
      </div>
    </section>
  );
}
