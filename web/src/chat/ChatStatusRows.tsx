import { FormattedText } from '../components/FormattedText';
import type { ChatError, SubagentProgress } from './types';
import { SubagentCardGroup } from './SubagentCards';
import { Avatar } from './Avatar';

export type ChatStatusRowsProps = {
  subagents: SubagentProgress[];
  streamingDelta: string;
  busy: boolean;
  statusText: string;
  resumeWaiting: boolean;
  historyLoading: boolean;
  hasMessages: boolean;
  notice: string;
  setNotice: (notice: string) => void;
  error: ChatError | null;
  setError: (error: ChatError | null) => void;
  retryError: () => void;
  agentColor?: string;
  canStop?: boolean;
  stopping?: boolean;
  onStop?: () => void;
};

export function ChatStatusRows({
  subagents,
  streamingDelta,
  busy,
  statusText,
  resumeWaiting,
  historyLoading,
  hasMessages,
  notice,
  setNotice,
  error,
  setError,
  retryError,
  agentColor,
  canStop = false,
  stopping = false,
  onStop,
}: ChatStatusRowsProps) {
  const stopButton = canStop ? (
    <button
      type="button"
      className="shell-button chat-stop-button"
      disabled={stopping}
      onClick={onStop}
    >
      {stopping ? '正在停止…' : '停止'}
    </button>
  ) : null;
  return (
    <>
    {subagents.length > 0 && (
      <article className="transcript-message role-assistant live-streaming chat-turn">
        <Avatar agentColor={agentColor} />
        <div className="transcript-body">
          <SubagentCardGroup tasks={subagents} live />
        </div>
      </article>
    )}

    {streamingDelta && (
      <article className="transcript-message role-assistant live-streaming chat-turn">
        <Avatar agentColor={agentColor} />
        <div className="transcript-body">
          <div className="transcript-content">
            <FormattedText content={streamingDelta} />
            <span className="typing-cursor" aria-hidden="true">▌</span>
          </div>
          <footer className="transcript-footer chat-meta">
            <span className="chat-live-label">{statusText || '正在回复…'}</span>
            {stopButton}
          </footer>
        </div>
      </article>
    )}

    {busy && !streamingDelta && (
      <div className="chat-thinking" role="status">
        <Avatar agentColor={agentColor} />
        <span className="chat-thinking-dots" aria-hidden="true"><i /><i /><i /></span>
        <span>{statusText || '正在思考…'}</span>
        {stopButton}
      </div>
    )}

    {resumeWaiting && !busy && (
      <div className="chat-thinking" role="status">
        <Avatar agentColor={agentColor} />
        <span>还在回复，好了会自动显示…</span>
        {stopButton}
      </div>
    )}

    {historyLoading && !hasMessages && !busy && (
      <div className="chat-thinking" role="status">
        <Avatar agentColor={agentColor} />
        <span>正在读取记录…</span>
      </div>
    )}

    {notice && (
      <div className="chat-inline-error chat-inline-notice" role="status">
        <div className="chat-inline-error-body"><p>{notice}</p></div>
        <div className="chat-inline-error-actions">
          <button type="button" onClick={() => setNotice('')}>关闭</button>
        </div>
      </div>
    )}

    {error && (
      <div className="chat-inline-error" role="alert">
        <svg className="chat-inline-error-icon" aria-hidden="true" viewBox="0 0 20 20" width="18" height="18" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round">
          <circle cx="10" cy="10" r="7.5" /><path d="M10 6v4.5M10 13.6v.2" />
        </svg>
        <div className="chat-inline-error-body">
          <p>{error.message}</p>
          {error.detail && (
            <details>
              <summary>详情</summary>
              <code>{error.detail}</code>
            </details>
          )}
        </div>
        <div className="chat-inline-error-actions">
          {error.action && <button type="button" className="chat-retry-button" onClick={retryError} disabled={busy}>重试</button>}
          <button type="button" onClick={() => setError(null)}>关闭</button>
        </div>
      </div>
    )}
    </>
  );
}
