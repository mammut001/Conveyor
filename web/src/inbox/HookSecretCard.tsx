import { useState } from 'react';
import type { Dispatch, SetStateAction } from 'react';
import type { CreatedHookInfo } from './types';

export type HookSecretCardProps = {
  createdHookInfo: CreatedHookInfo;
  setCreatedHookInfo: Dispatch<SetStateAction<CreatedHookInfo | null>>;
};

export function HookSecretCard({ createdHookInfo, setCreatedHookInfo }: HookSecretCardProps) {
  const [copiedSecret, setCopiedSecret] = useState(false);
  const [copiedCurl, setCopiedCurl] = useState(false);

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
            onClick={() => {
              void navigator.clipboard.writeText(createdHookInfo.secret);
              setCopiedSecret(true);
              setTimeout(() => setCopiedSecret(false), 2000);
            }}
          >
            {copiedSecret ? '已复制' : '复制密钥'}
          </button>
        </div>
        <code>{createdHookInfo.secret}</code>
      </div>
      <div className="kn-hook-field">
        <div className="kn-hook-field-head">
          <span>curl 示例（可直接复制）</span>
          <button
            type="button"
            className="kn-btn kn-btn-small"
            onClick={() => {
              void navigator.clipboard.writeText(curlSnippet);
              setCopiedCurl(true);
              setTimeout(() => setCopiedCurl(false), 2000);
            }}
          >
            {copiedCurl ? '已复制' : '复制 curl'}
          </button>
        </div>
        <pre>{curlSnippet}</pre>
      </div>
    </section>
  );
}
