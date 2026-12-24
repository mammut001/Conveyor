import type { FormEvent, RefObject } from 'react';
import { VoiceRecorder } from '../components/VoiceRecorder';
import type { ChatError } from './types';
import { MAX_LENGTH, COUNTER_FROM } from './labels';

export type ChatComposerProps = {
  mentionAgents?: { id: string; name: string }[];
  onAddressAgent?: (agentId: string, remainder: string) => void;
  textareaRef: RefObject<HTMLTextAreaElement | null>;
  input: string;
  setInput: (value: string) => void;
  placeholder: string;
  displayName: string;
  note?: string;
  touchKeyboard: boolean;
  agentSessionId?: string;
  handleNewChat: () => void;
  handleSend: (e?: FormEvent, audio?: Blob) => Promise<void>;
  busy: boolean;
  voiceDisabled?: boolean;
  onComposingChange?: (on: boolean) => void;
  setError: (error: ChatError | null) => void;
};

export function ChatComposer({
  mentionAgents,
  onAddressAgent,
  textareaRef,
  input,
  setInput,
  placeholder,
  displayName,
  note,
  touchKeyboard,
  agentSessionId,
  handleNewChat,
  handleSend,
  busy,
  voiceDisabled = false,
  onComposingChange,
  setError,
}: ChatComposerProps) {
  return (
  <form className="composer chat-composer" onSubmit={handleSend}>
    <div className="chat-composer-box">
      {mentionAgents && /^@\S*$/.test(input) && (
        <div className="chat-mention-list" role="listbox" aria-label="选择助手">
          {mentionAgents.filter(agent => {
            const query = input.slice(1).toLowerCase();
            return !query || agent.name.toLowerCase().includes(query);
          }).slice(0, 6).map(agent => (
            <button key={agent.id} type="button" role="option" onClick={() => { onAddressAgent?.(agent.id, ''); setInput(''); }}>
              @{agent.name}
            </button>
          ))}
        </div>
      )}
      <textarea
        ref={textareaRef}
        value={input}
        onChange={e => setInput(e.target.value)}
        placeholder={placeholder}
        rows={1}
        aria-label={`给 ${displayName} 发消息`}
        onCompositionStart={() => onComposingChange?.(true)}
        onCompositionEnd={() => onComposingChange?.(false)}
        onKeyDown={e => {
          if (e.nativeEvent.isComposing || e.nativeEvent.keyCode === 229) return;
          if (touchKeyboard) return;
          if (e.key === 'Enter' && !e.shiftKey) {
            e.preventDefault();
            e.currentTarget.form?.requestSubmit();
          }
        }}
      />
      {input.length >= COUNTER_FROM && (
        <div className={`chat-composer-count ${input.length >= MAX_LENGTH ? 'is-limit' : ''}`} role="status">
          {input.length.toLocaleString('en-US')} / {MAX_LENGTH.toLocaleString('en-US')}
          {input.length > MAX_LENGTH && ` · 超出 ${(input.length - MAX_LENGTH).toLocaleString('en-US')} 字，请删减后再发送`}
        </div>
      )}
      <div className="chat-composer-bar">
        {!agentSessionId && (
          <button type="button" className="chat-new-button" title="开始一段新的对话" onClick={handleNewChat} disabled={busy}>
            <span aria-hidden="true">＋</span>新会话
          </button>
        )}
        <span className="chat-composer-hint" role={note ? 'status' : undefined}>
          {note ?? (!touchKeyboard && <>Enter 发送<span className="chat-hint-newline"> · Shift + Enter 换行</span></>)}
        </span>
        <VoiceRecorder disabled={busy || voiceDisabled} onAudio={audio => { void handleSend(undefined, audio); }} onError={message => setError({ message })} />
        <button className="chat-send-button" type="submit" disabled={!input.trim() || busy || input.length > MAX_LENGTH}
          // Tapping 发送 must not pull focus off the message box: on a phone that closes the
          // keyboard, the layout shifts and the tap misses the button.
          onPointerDown={e => e.preventDefault()}
          onMouseDown={e => e.preventDefault()}>
          发送
        </button>
      </div>
    </div>
  </form>
  );
}
