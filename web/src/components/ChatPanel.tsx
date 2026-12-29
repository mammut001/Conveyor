import { type FormEvent, useCallback, useEffect, useLayoutEffect, useReducer, useRef, useState } from 'react';
import { flushSync } from 'react-dom';
import { replyBody } from '../http/replyBody';
import { replyProblem, send } from '../http/request';
import { type TaskSuggestion } from './taskDraftHandoff';
import { useMediaQuery } from '../ux/shellNav';
import {
  ChatRequestError, STREAM_INTERRUPTED, describeChatError, looksLikeRawError,
} from './chatFormat';
import type {
  SubagentProgress, ChatMessage, ActionCardButton, ActionCard,
  HistoryMessage, ChatError, FailedSend, ChatPanelProps,
} from '../chat/types';
import { VOICE_PLACEHOLDER, INTERRUPTED_NOTICE, MAX_LENGTH } from '../chat/labels';
import { mapHistoryMessages } from '../chat/history';
import { DiscoverControls } from '../chat/DiscoverControls';
import { ChatMessageList } from '../chat/ChatMessageRow';
import { ChatStatusRows } from '../chat/ChatStatusRows';
import { ChatComposer } from '../chat/ChatComposer';
import { useChatScroll } from '../chat/useChatScroll';
import { useBackgroundSync } from '../chat/useBackgroundSync';
import { useResumeWait } from '../chat/useResumeWait';
import {
  draftStorageKey,
  nextNewConversationPanelId,
  queueNewConversationSend,
  registerNewConversationPanel,
  setNewConversationComposing,
  setNewConversationText,
  takeNewConversation,
  useNewConversation,
} from '../chat/newConversation';

/** Done, but the reply was cut off: only the stored conversation knows what came of it. */
const RESULT_LOST: ChatError = { message: '操作的结果没有传回来，点「重试」重新读取对话就能看到。', action: 'history' };

function findMentionedAgent(
  text: string,
  mentionAgents?: { id: string; name: string }[],
): { target: { id: string; name: string }; remainder: string } | null {
  if (!mentionAgents?.length) return null;
  const named = text.match(/^@(\S+)(?:\s+([\s\S]*))?$/);
  if (!named) return null;
  const query = named[1].toLowerCase();
  const target = mentionAgents.find(item => item.name.toLowerCase() === query)
    || (query ? mentionAgents.find(item => item.name.toLowerCase().startsWith(query)) : undefined);
  return target ? { target, remainder: (named[2] || '').trim() } : null;
}

export type { SubagentProgress, ChatMessage, ActionCardButton, ActionCard, ChatPanelProps } from '../chat/types';
export type { TaskSuggestion };

export function ChatPanel({ token, active = true, onPrepareTask, onApprovalDecided, onSessionChange, initialInput, onInitialInputConsumed, agentSessionId, agentName, agentColor, onBusyChange, setupChecklist, openSessionRequest, onMessageSent, onOpenModelSettings, onOpenIntentSettings, discussionOnly = false, discussionHandoffHint = '', onMakeGoal, makeGoalDisabledReason = '', onOpenSupervisorProject, onOpenWorkers, recentProjectName = '', hasRunningGoal = false, onSupervisorActivity, mentionAgents, onAddressAgent }: ChatPanelProps) {
  const [sessionId, setSessionId] = useState<string>(() => agentSessionId || localStorage.getItem('conveyor-chat-session') || '');
  const sessionIdRef = useRef(sessionId);
  sessionIdRef.current = sessionId;
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const messagesRef = useRef(messages);
  messagesRef.current = messages;
  // Reading a restored conversation must not flash the welcome state first.
  const [historyLoading, setHistoryLoading] = useState(false);
  const draftKey = draftStorageKey(agentSessionId);
  const [input, setInput] = useState(() => {
    try { return sessionStorage.getItem(draftKey) || ''; }
    catch { return ''; }
  });
  useEffect(() => {
    try {
      if (input) sessionStorage.setItem(draftKey, input);
      else sessionStorage.removeItem(draftKey);
    } catch { /* Typing still works if browser storage is unavailable. */ }
  }, [draftKey, input]);
  const [busy, setBusy] = useState(false);
  // Set below by useResumeWait; the initial history load calls it through this ref.
  const checkResumeWaitingRef = useRef<(msgs: ChatMessage[]) => Promise<void>>(async () => {});
  useEffect(() => { onBusyChange?.(busy); }, [busy, onBusyChange]);
  const [error, setError] = useState<ChatError | null>(null);
  // Not an error: tells the owner that a reply cut off by leaving the page was put back in the box.
  const [notice, setNotice] = useState('');
  // Return is a line break on touch keyboards (no Shift+Enter there); 发送 is the way to send.
  const touchKeyboard = useMediaQuery('(pointer: coarse)');
  const [streamingDelta, setStreamingDelta] = useState('');
  const [statusText, setStatusText] = useState('');
  const [activeJob, setActiveJob] = useState<{ id: string; sessionId: string } | null>(null);
  const activeJobRef = useRef<{ id: string; sessionId: string } | null>(null);
  const [stoppingJobId, setStoppingJobId] = useState('');
  const stoppingJobIdRef = useRef('');
  const [subagents, setSubagents] = useState<SubagentProgress[]>([]);
  const subagentsRef = useRef<SubagentProgress[]>([]);
  subagentsRef.current = subagents;
  const [approvalsInProgress, setApprovalsInProgress] = useState<Record<string, boolean>>({});
  const [actionsInProgress, setActionsInProgress] = useState<Record<string, boolean>>({});
  const streamRef = useRef<HTMLDivElement>(null);
  const contentRef = useRef<HTMLDivElement>(null);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const sendingRef = useRef(false);
  const requestRef = useRef<AbortController | null>(null);
  const historyVersionRef = useRef(0);
  const failedSendRef = useRef<FailedSend | null>(null);
  const [examplesOpen, setExamplesOpen] = useState(false);
  const examplesWrapRef = useRef<HTMLDivElement>(null);
  const examplesLinkRef = useRef<HTMLButtonElement>(null);
  const displayName = agentName || 'Conveyor';
  const activeRef = useRef(active);
  activeRef.current = active;
  const mentionAgentsRef = useRef(mentionAgents);
  mentionAgentsRef.current = mentionAgents;
  const panelIdRef = useRef<number | null>(null);
  if (panelIdRef.current === null) panelIdRef.current = nextNewConversationPanelId();
  const panelId = panelIdRef.current;
  const appendInput = useCallback((text: string) => {
    setInput(cur => cur ? `${cur}\n${text}` : text);
  }, []);
  useEffect(() => {
    if (discussionOnly) return;
    return registerNewConversationPanel(panelId, agentSessionId, () => activeRef.current, appendInput);
  }, [discussionOnly, panelId, agentSessionId, appendInput]);
  const handoff = useNewConversation();
  const activeHandoff = !discussionOnly && handoff && !handoff.failed ? handoff : null;
  const arrivalId = activeHandoff && activeHandoff.ownerId !== undefined
    && activeHandoff.sessionId !== undefined
    && activeHandoff.sessionId === agentSessionId
    ? activeHandoff.id
    : undefined;
  const pending = activeHandoff && (activeHandoff.ownerId === panelId || arrivalId !== undefined)
    ? activeHandoff
    : null;
  // useSyncExternalStore subscribes after paint; bump locally so early keys re-render.
  const [, bumpHandoff] = useReducer((count: number) => count + 1, 0);
  const setPendingText = useCallback((text: string) => {
    setNewConversationText(text);
    bumpHandoff();
  }, []);
  const composerText = pending ? pending.text : input;
  const setComposerText = pending ? setPendingText : setInput;

  const fillComposer = useCallback((text: string) => {
    setComposerText(text);
    window.setTimeout(() => {
      const node = textareaRef.current;
      if (!node) return;
      node.focus();
      const end = text.length;
      node.setSelectionRange(end, end);
    }, 0);
  }, [setComposerText]);

  useEffect(() => {
    if (discussionOnly || messages.length >= 3) {
      setExamplesOpen(false);
    }
  }, [discussionOnly, messages.length]);

  useEffect(() => {
    if (!examplesOpen) return;
    const onPointerDown = (event: PointerEvent) => {
      const target = event.target as Node | null;
      if (target && examplesWrapRef.current?.contains(target)) return;
      setExamplesOpen(false);
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        setExamplesOpen(false);
        examplesLinkRef.current?.focus();
      }
    };
    document.addEventListener('pointerdown', onPointerDown);
    document.addEventListener('keydown', onKeyDown);
    return () => {
      document.removeEventListener('pointerdown', onPointerDown);
      document.removeEventListener('keydown', onKeyDown);
    };
  }, [examplesOpen]);
  useEffect(() => {
    // A reload or tab close cancels the request too; mark it as ours so the pending message is kept for next time.
    const leaving = () => { requestRef.current?.abort(); };
    window.addEventListener('pagehide', leaving);
    return () => {
      window.removeEventListener('pagehide', leaving);
      requestRef.current?.abort();
    };
  }, []);

  // A message sent while the reply was still streaming is remembered per conversation until the
  // reply ends. Leaving mid-reply (switching assistant, reload) aborts the request and the server
  // stores nothing, so on return the words go back into the box instead of vanishing.
  const inflightKey = `conveyor-chat-inflight:v1:${agentSessionId || 'free-chat'}`;
  const takeInflight = useCallback((): string => {
    try {
      const pending = sessionStorage.getItem(inflightKey) || '';
      sessionStorage.removeItem(inflightKey);
      return pending;
    } catch {
      return '';
    }
  }, [inflightKey]);
  const restoreInterrupted = useCallback((pending: string, stored: HistoryMessage[] | null) => {
    // A new message was already sent while history loaded: that is not an interrupted one.
    if (!pending || sendingRef.current) return;
    // The server did keep that turn after all: nothing was lost, so do not offer it again.
    const lastUser = [...(stored || [])].reverse().find(m => m.role === 'user');
    if (lastUser && lastUser.text.trim() === pending.trim()) return;
    setInput(current => current || pending);
    setNotice(INTERRUPTED_NOTICE);
  }, []);

  useEffect(() => {
    if (initialInput) {
      setInput(initialInput);
      onInitialInputConsumed?.();
    }
  }, [initialInput, onInitialInputConsumed]);

  const onSessionChangeRef = useRef(onSessionChange);
  onSessionChangeRef.current = onSessionChange;

  const loadHistory = useCallback(async (sid: string): Promise<HistoryMessage[] | null> => {
    if (!sid) {
      setMessages([]);
      return [];
    }
    const version = ++historyVersionRef.current;
    setError(null);
    setHistoryLoading(true);
    // The panel says which conversation it is showing, so the 会话 sidebar can highlight it.
    onSessionChangeRef.current?.(sid);
    try {
      const res = await send(token, `/api/chat/history?session_id=${encodeURIComponent(sid)}`);
      if (version !== historyVersionRef.current) return null;
      if (!res.ok) throw new ChatRequestError((await replyProblem(res)).text, res.status);
      const data = await res.json();
      if (version !== historyVersionRef.current) return null;
      if (Array.isArray(data.messages)) {
        setMessages(mapHistoryMessages(data.messages as HistoryMessage[]));
        return data.messages as HistoryMessage[];
      }
    } catch (err) {
      if (version === historyVersionRef.current) {
        const human = describeChatError(err);
        setError(err instanceof ChatRequestError && err.status === 401
          ? { message: human.message, detail: human.detail }
          : { message: '暂时无法读取聊天记录', detail: human.detail, action: 'history' });
      }
    } finally {
      if (version === historyVersionRef.current) setHistoryLoading(false);
    }
    return null;
  }, [token]);

  // Load history once for the session restored from localStorage. Sessions
  // assigned mid-request (SSE `session` event) must not trigger a reload:
  // that raced the first persisted turn and wiped the in-flight messages.
  const initialSessionId = useRef(sessionId);
  useEffect(() => {
    const pending = takeInflight();
    if (initialSessionId.current) {
      const startVersion = historyVersionRef.current + 1;
      void loadHistory(initialSessionId.current).then(stored => {
        if (historyVersionRef.current === startVersion) {
          restoreInterrupted(pending, stored);
          if (stored) void checkResumeWaitingRef.current(mapHistoryMessages(stored));
        }
      });
    } else {
      restoreInterrupted(pending, null);
    }
  }, [loadHistory, takeInflight, restoreInterrupted]);

  const { resumeWaiting, resumeJobId, resumeWaitById, startResumeWait } = useResumeWait({
    sessionId,
    busy,
    token,
    sendingRef,
    checkResumeWaitingRef,
    setMessages,
    loadHistory,
  });

  const { showLatest, unseen, jumpToLatest, resetFollow, streamHandlers } = useChatScroll({
    streamRef,
    contentRef,
    textareaRef,
    active,
    input: composerText,
    messages,
    streamingDelta,
    statusText,
    subagents,
    error,
  });

  const clearActiveJob = useCallback((keepStoppingForId = '') => {
    activeJobRef.current = null;
    setActiveJob(null);
    if (!keepStoppingForId || stoppingJobIdRef.current !== keepStoppingForId) {
      stoppingJobIdRef.current = '';
      setStoppingJobId('');
    }
  }, []);

  // Open a conversation another surface asked for (a 会话 sidebar row in 对话):
  // the panel becomes that session and reads its messages.
  const openConversation = useCallback((sid: string) => {
    historyVersionRef.current++;
    resetFollow();
    failedSendRef.current = null;
    clearActiveJob();
    setNotice('');
    setError(null);
    setInput('');
    setStreamingDelta('');
    setStatusText('');
    setSubagents([]);
    subagentsRef.current = [];
    setSessionId(sid);
    if (!agentSessionId) localStorage.setItem('conveyor-chat-session', sid);
    onSessionChangeRef.current?.(sid);
    const startVersion = historyVersionRef.current + 1;
    void loadHistory(sid).then(stored => {
      if (stored && historyVersionRef.current === startVersion && sessionIdRef.current === sid) {
        void checkResumeWaitingRef.current(mapHistoryMessages(stored));
      }
    });
    textareaRef.current?.focus();
  }, [agentSessionId, clearActiveJob, loadHistory]);
  const openedNonceRef = useRef(0);
  useEffect(() => {
    // An agent's conversation is fixed, and a reply in flight is never interrupted.
    const request = openSessionRequest;
    if (!request || agentSessionId || request.nonce === openedNonceRef.current || busy) return;
    openedNonceRef.current = request.nonce;
    openConversation(request.id);
  }, [openSessionRequest, agentSessionId, busy, openConversation]);

  useBackgroundSync({
    active,
    sessionId,
    busy,
    resumeWaiting: resumeWaiting && !resumeWaitById,
    token,
    sendingRef,
    historyVersionRef,
    setMessages,
  });

  const handleNewChat = () => {
    historyVersionRef.current++;
    resetFollow();
    failedSendRef.current = null;
    clearActiveJob();
    setNotice('');
    setSessionId('');
    setInput('');
    localStorage.removeItem('conveyor-chat-session');
    setMessages([]);
    setHistoryLoading(false);
    setStreamingDelta('');
    setStatusText('');
    setSubagents([]);
    subagentsRef.current = [];
    setError(null);
    if (onSessionChange) onSessionChange('');
    textareaRef.current?.focus();
  };

  // Reading the conversation again would wipe words that only this page has: an answer that is
  // being written, or the half of one that broke off.
  const hasUnstored = () => sendingRef.current || messagesRef.current.some(m => m.interrupted);
  const readResult = async () => {
    const version = historyVersionRef.current + 1;
    if (hasUnstored() || (!await loadHistory(sessionIdRef.current) && historyVersionRef.current === version)) setError(RESULT_LOST);
  };

  const handleApprovalDecision = async (approvalId: string, approve: boolean) => {
    setApprovalsInProgress(prev => ({ ...prev, [approvalId]: true }));
    setError(null);
    const settle = (status: string, result?: string) => setMessages(prev => prev.flatMap(m => {
      if (m.pendingApproval?.id !== approvalId) return [m];
      const { tool_name, arg, summary } = m.pendingApproval;
      const settled: ChatMessage = { ...m, pendingApproval: undefined, resolvedApproval: { tool_name, arg, summary, status } };
      return result ? [settled, { id: `result-${approvalId}`, role: 'assistant', text: result, created_at: new Date().toISOString() }] : [settled];
    }));
    try {
      const res = await send(token, `/api/approvals/${encodeURIComponent(approvalId)}/${approve ? 'approve' : 'reject'}`, { json: {} });
      if (res.status === 404) {
        // Expired, or decided elsewhere: the stored conversation knows which.
        settle('expired');
        onApprovalDecided?.();
        if (!hasUnstored()) await loadHistory(sessionIdRef.current);
        return;
      }
      if (!res.ok) throw new ChatRequestError((await replyProblem(res)).text, res.status);
      const data = await replyBody(res, 'POST');
      if (!data) {
        settle('closed');
        onApprovalDecided?.();
        await readResult();
        return;
      }
      if (data.status === 'lane_busy') {
        // Nothing ran and the approval is still pending: keep the card and both buttons.
        setMessages(prev => [...prev, { id: `busy-${approvalId}-${Date.now()}`, role: 'assistant', text: data.result, created_at: new Date().toISOString() }]);
        return;
      }
      // 'failed' was approved; the deletion did not finish and the result text says why.
      settle(data.status === 'accepted' || data.status === 'failed' ? 'approved' : data.status === 'rejected' ? 'denied' : 'expired', data.result);
      onApprovalDecided?.();
    } catch (err) {
      const human = describeChatError(err, {
        fallback: approve ? '没能批准这个操作，请再试一次' : '没能拒绝这个操作，请再试一次',
        network: '网络中断，操作没有完成，请再试一次',
      });
      setError({ message: human.message, detail: human.detail });
    } finally {
      setApprovalsInProgress(prev => ({ ...prev, [approvalId]: false }));
    }
  };

  const handleSend = async (
    e?: FormEvent,
    audio?: Blob,
    retry?: FailedSend,
    options?: { overrideText?: string; skipUserBubble?: boolean },
  ) => {
    if (e) e.preventDefault();
    const voice = retry ? retry.audio : audio;
    let text = retry ? retry.text : options?.overrideText ? options.overrideText : voice ? VOICE_PLACEHOLDER : input.trim();
    if (!voice && !retry && !options?.overrideText && mentionAgents?.length) {
      const mention = findMentionedAgent(text, mentionAgents);
      if (mention) {
        if (mention.target.name !== agentName && onAddressAgent) {
          onAddressAgent(mention.target.id, mention.remainder);
          setInput('');
          return;
        }
        if (mention.target.name === agentName) {
          text = mention.remainder;
          if (!text) return;
        }
      }
    }
    const skipUserBubble = Boolean(options?.skipUserBubble);
    if (!text || sendingRef.current) return;
    sendingRef.current = true;
    historyVersionRef.current++;
    setHistoryLoading(false);
    resetFollow();
    failedSendRef.current = null;
    const controller = new AbortController();
    requestRef.current = controller;
    let partialText = '';
    let receivedAnswer = false;
    let completed = false;
    let streamError = false;
    let handoffJobId = '';
    let failure: unknown = null;
    let runSessionId = sessionId;

    if (retry) {
      // The failed bubble is replaced by the retried one when nothing followed it.
      setMessages(prev => prev.length && prev[prev.length - 1].id === retry.messageId ? prev.slice(0, -1) : prev);
      // The failed text was put back in the box for editing; retrying sends it, so clear that copy.
      if (!voice) setInput(current => current.trim() === retry.text.trim() ? '' : current);
    } else if (!voice && !skipUserBubble && !options?.overrideText) {
      setInput('');
    }
    clearActiveJob();
    setBusy(true);
    onBusyChange?.(true);
    setError(null);
    setNotice('');
    if (!voice && !skipUserBubble) {
      try { sessionStorage.setItem(inflightKey, text); } catch { /* optional safety net */ }
    }
    setStatusText('');
    setStreamingDelta('');
    setSubagents([]);
    subagentsRef.current = [];

    const userMsg: ChatMessage = {
      id: `user-${Date.now()}`,
      role: 'user',
      text,
      created_at: new Date().toISOString(),
    };
    if (!skipUserBubble) {
      setMessages(prev => [...prev, userMsg]);
      // The owner has now sent a message: checklist step ③ ticks without waiting for a poll.
      onMessageSent?.();
    }

    try {
      const res = voice
        ? await send(token, `/api/chat/voice?session_id=${encodeURIComponent(sessionId)}`, {
          method: 'POST', signal: controller.signal, headers: { 'Content-Type': voice.type }, body: voice,
        })
        : await send(token, '/api/chat', {
          signal: controller.signal, json: { message: text, session_id: sessionId || undefined },
        });

      if (!res.ok) throw new ChatRequestError((await replyProblem(res)).text, res.status);
      if (!res.body) {
        throw new ChatRequestError('Response body stream not available');
      }

      const reader = res.body.getReader();
      const decoder = new TextDecoder();
      let buffer = '';

      while (true) {
        let chunk: ReadableStreamReadResult<Uint8Array>;
        try {
          chunk = await reader.read();
        } catch (readErr) {
          // The server had already started answering: the connection dropped, not the send.
          if (controller.signal.aborted) throw readErr;
          throw new Error(STREAM_INTERRUPTED);
        }
        const { value, done } = chunk;
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        const frames = buffer.split('\n\n');
        buffer = frames.pop() || '';

        for (const frame of frames) {
          const lines = frame.split('\n');
          let eventName = '';
          let dataStr = '';
          for (const line of lines) {
            if (line.startsWith('event: ')) {
              eventName = line.slice(7).trim();
            } else if (line.startsWith('data: ')) {
              dataStr = line.slice(6);
            }
          }
          if (!eventName || !dataStr) continue;

          try {
            const payload = JSON.parse(dataStr);
            if (eventName === 'session') {
              if (payload.session_id) {
                const previousRunSessionId = runSessionId;
                runSessionId = payload.session_id;
                if (activeJobRef.current && activeJobRef.current.sessionId === previousRunSessionId) {
                  const updated = { ...activeJobRef.current, sessionId: runSessionId };
                  activeJobRef.current = updated;
                  setActiveJob(updated);
                }
                setSessionId(payload.session_id);
                if (!agentSessionId) localStorage.setItem('conveyor-chat-session', payload.session_id);
                if (onSessionChange) onSessionChange(payload.session_id);
              }
            } else if (eventName === 'job') {
              if (typeof payload.job_id === 'string' && payload.job_id && !controller.signal.aborted) {
                const nextJob = { id: payload.job_id, sessionId: runSessionId };
                activeJobRef.current = nextJob;
                setActiveJob(nextJob);
              }
            } else if (eventName === 'heard') {
              const heard = payload.transcript
                ? `🎤 ${String(payload.transcript).trim()}`
                : String(payload.text || '').replace(/^🎤\s*(?:heard:|听到[：:])\s*/i, '🎤 ');
              setMessages(prev => prev.map(m => m.id === userMsg.id ? { ...m, text: heard } : m));
            } else if (eventName === 'delta') {
              if (payload.text !== undefined) {
                partialText = payload.text;
                setStreamingDelta(payload.text);
              }
            } else if (eventName === 'status') {
              if (payload.text) {
                setStatusText(payload.text);
              }
            } else if (eventName === 'subagent') {
              setSubagents(prev => {
                const existingIdx = prev.findIndex(item => item.call_id === payload.call_id && item.index === payload.index);
                let updated: SubagentProgress[];
                if (existingIdx >= 0) {
                  updated = [...prev];
                  updated[existingIdx] = { ...updated[existingIdx], ...payload };
                } else {
                  updated = [...prev, payload];
                }
                subagentsRef.current = updated;
                return updated;
              });
            } else if (eventName === 'approval') {
              receivedAnswer = true;
              partialText = '';
              setStreamingDelta('');
              setStatusText('');
              setMessages(prev => [
                ...prev,
                {
                  id: `appr-${payload.id}`,
                  role: 'assistant',
                  text: payload.text || '这个操作需要你确认',
                  created_at: new Date().toISOString(),
                  pendingApproval: payload,
                },
              ]);
            } else if (eventName === 'message' && looksLikeRawError(String(payload.text || ''))) {
              // The backend failed and its exception text came back as the "answer": a failed reply, not a bubble.
              partialText = '';
              setStreamingDelta('');
              setStatusText('');
              streamError = true;
              failure = new ChatRequestError(String(payload.text));
            } else if (eventName === 'message') {
              receivedAnswer = true;
              partialText = '';
              setStreamingDelta('');
              setStatusText('');
              const finishedSubagents = subagentsRef.current.length > 0 ? [...subagentsRef.current] : undefined;
              setMessages(prev => [
                ...prev,
                {
                  id: `asst-${Date.now()}`,
                  role: 'assistant',
                  text: payload.text,
                  notice: payload.kind === 'notice',
                  taskSuggestion: payload.task_suggestion,
                  actionCard: payload.action_card,
                  created_at: new Date().toISOString(),
                  subagents: finishedSubagents,
                  failure: payload.failure ? { text: String(payload.text || ''), detail: String(payload.failure.detail || '') || undefined } : undefined,
                },
              ]);
              setSubagents([]);
              subagentsRef.current = [];
              if (payload.action_card) {
                onSupervisorActivity?.();
              }
            } else if (eventName === 'error') {
              streamError = true;
              failure = new ChatRequestError(payload.error || '');
            } else if (eventName === 'done') {
              completed = true;
              if ((payload.outcome === 'background' || payload.outcome === 'queued') && activeJobRef.current?.id) {
                handoffJobId = activeJobRef.current.id;
              }
              setStreamingDelta('');
              setStatusText('');
            }
          } catch (parseErr) {
            console.error('Failed to parse SSE JSON', parseErr);
          }
        }
      }
      if (!completed) throw new Error(STREAM_INTERRUPTED);
    } catch (err) {
      if (!controller.signal.aborted) failure = failure || err;
    } finally {
      if (!controller.signal.aborted && partialText) {
        setMessages(prev => [...prev, {
          id: `partial-${Date.now()}`, role: 'assistant', text: partialText,
          created_at: new Date().toISOString(), interrupted: true,
        }]);
      }
      const unanswered = !receivedAnswer && (!completed || streamError);
      if (!controller.signal.aborted) {
        // The request ended on its own (answer or failure): nothing is in flight any more.
        try { sessionStorage.removeItem(inflightKey); } catch { /* ignore */ }
      }
      if (!controller.signal.aborted && failure) {
        // A stream error means the message arrived but the reply failed.
        const human = describeChatError(failure, streamError ? { fallback: '这次没有拿到回复，可以重试' } : {});
        const canRetry = human.retryable && unanswered;
        setError({ message: human.message, detail: human.detail, action: canRetry ? 'send' : undefined });
        failedSendRef.current = canRetry ? { text, audio: voice, messageId: userMsg.id } : null;
      }
      // A message that got no reply at all is not left in the transcript as if it had been answered:
      // the bubble goes away, the words return to the box, and 重试 sends them exactly once.
      if (!controller.signal.aborted && unanswered && failure && !partialText) {
        if (!skipUserBubble) {
          setMessages(prev => prev.filter(m => m.id !== userMsg.id));
          if (!voice) setInput(draft => draft || text);
        }
      }
      const handoff = !controller.signal.aborted && handoffJobId && runSessionId === sessionIdRef.current
        ? handoffJobId
        : '';
      sendingRef.current = false;
      requestRef.current = null;
      clearActiveJob(handoff);
      setBusy(false);
      setStreamingDelta('');
      setStatusText('');
      setSubagents([]);
      subagentsRef.current = [];
      if (handoff) {
        startResumeWait(handoff, runSessionId);
      }
    }
  };

  const handleSendRef = useRef(handleSend);
  handleSendRef.current = handleSend;

  const submitComposer = async (e?: FormEvent, audio?: Blob) => {
    if (pending && !audio) {
      e?.preventDefault();
      if (pending.text.trim() && pending.text.length <= MAX_LENGTH) {
        queueNewConversationSend();
        bumpHandoff();
      }
      return;
    }
    await handleSend(e, audio);
  };

  const pendingWaitId = pending && pending.sessionId !== agentSessionId ? pending.id : undefined;
  useLayoutEffect(() => {
    if (pendingWaitId === undefined || !active || touchKeyboard) return;
    textareaRef.current?.focus();
  }, [pendingWaitId, active, touchKeyboard]);

  useLayoutEffect(() => {
    if (arrivalId === undefined || touchKeyboard) return;
    const activeEl = document.activeElement;
    const inEditable = activeEl instanceof HTMLElement
      && (activeEl.matches('input, textarea') || activeEl.isContentEditable);
    const node = textareaRef.current;
    if (node && !inEditable) {
      node.focus();
      const end = node.value.length;
      node.setSelectionRange(end, end);
    }
  }, [arrivalId, touchKeyboard]);

  useEffect(() => {
    if (arrivalId === undefined) return;
    // Delay take by one tick so StrictMode cleanup can cancel the first pass.
    const timer = window.setTimeout(() => {
      flushSync(() => {
        const taken = takeNewConversation(arrivalId);
        if (!taken) return;
        const text = taken.text.trim();
        const mentionsKnown = Boolean(findMentionedAgent(text, mentionAgentsRef.current));
        if (taken.send && text && !mentionsKnown) {
          void handleSendRef.current(undefined, undefined, undefined, { overrideText: text });
        } else if (taken.text) {
          appendInput(taken.text);
        }
      });
    }, 0);
    return () => window.clearTimeout(timer);
  }, [arrivalId, appendInput]);

  const failedId = !discussionOnly && handoff?.failed && handoff.ownerId === panelId ? handoff.id : undefined;
  useEffect(() => {
    if (failedId === undefined) return;
    const taken = takeNewConversation(failedId);
    if (taken?.text) {
      appendInput(taken.text);
      setNotice('新对话没建成，刚才打的字已放回这里，还没有发送。');
    }
  }, [failedId, appendInput]);

  const stopJobId = (busy && activeJob && activeJob.sessionId === sessionId)
    ? activeJob.id
    : (resumeWaiting ? resumeJobId : '');
  const stopJobIdRef = useRef(stopJobId);
  stopJobIdRef.current = stopJobId;
  const stopping = Boolean(stopJobId) && stoppingJobId === stopJobId;
  useEffect(() => {
    if (stoppingJobIdRef.current && stoppingJobIdRef.current !== stopJobId) {
      stoppingJobIdRef.current = '';
      setStoppingJobId('');
    }
  }, [stopJobId]);

  const handleStop = async () => {
    const jobId = stopJobIdRef.current;
    const startedSession = sessionIdRef.current;
    if (!jobId || stoppingJobIdRef.current === jobId) return;
    stoppingJobIdRef.current = jobId;
    setStoppingJobId(jobId);
    try {
      const res = await send(token, `/api/jobs/${encodeURIComponent(jobId)}/cancel`, { json: {} });
      if (!res.ok) throw new ChatRequestError((await replyProblem(res)).text, res.status);
    } catch (err) {
      if (stopJobIdRef.current === jobId && sessionIdRef.current === startedSession) {
        const human = describeChatError(err, {
          fallback: '没能停止这个任务，可以稍后再试',
          network: '网络中断，没能停止这个任务',
        });
        setError({
          message: err instanceof ChatRequestError && err.status === 409
            ? '暂时无法停止这个任务，请稍后再试'
            : human.message,
          detail: human.detail,
        });
        stoppingJobIdRef.current = '';
        setStoppingJobId('');
      }
    }
  };

  const retryError = () => {
    if (error?.action === 'history') {
      void loadHistory(sessionId);
      return;
    }
    const failed = failedSendRef.current;
    if (failed) void handleSend(undefined, undefined, failed);
  };

  const openGoalForm = (goal: Record<string, unknown>) => onOpenSupervisorProject?.({
    repoId: typeof goal.repo_id === 'string' ? goal.repo_id : '',
    worktreeId: typeof goal.worktree_id === 'string' ? goal.worktree_id : undefined,
    tab: 'goals',
    goalOutcome: typeof goal.goal_outcome === 'string' ? goal.goal_outcome : undefined,
  });

  const fillInput = (text: string) => {
    setInput(text);
    window.setTimeout(() => textareaRef.current?.focus(), 0);
  };

  const handleCardAction = async (card: ActionCard, btn: ActionCardButton) => {
    const payload = btn.payload || {};
    if (btn.action === 'open_workers') {
      onOpenWorkers?.();
      return;
    }
    if (
      btn.action === 'open_project'
      || btn.action === 'open_goal_progress'
      || btn.action === 'open_code'
    ) {
      onOpenSupervisorProject?.({
        repoId: typeof payload.repo_id === 'string' ? payload.repo_id : '',
        worktreeId: typeof payload.worktree_id === 'string' ? payload.worktree_id : undefined,
        tab: payload.tab === 'goals' ? 'goals' : payload.tab === 'workspace' ? 'workspace' : undefined,
        goalOutcome: typeof payload.goal_outcome === 'string' ? payload.goal_outcome : undefined,
        goalId: typeof payload.goal_id === 'string' ? payload.goal_id : undefined,
        showChanges: payload.show_changes === true,
      });
      return;
    }

    if (!btn.id || card.used || actionsInProgress[card.id]) return;
    setActionsInProgress(prev => ({ ...prev, [card.id]: true }));
    try {
      const res = await send(token, '/api/chat/actions', { json: { action_id: btn.id } });
      if (!res.ok) {
        const msg = (await replyProblem(res)).text || '操作失败，请稍后再试';
        if (res.status === 409) {
          setMessages(prev => prev.map(m => (
            m.actionCard?.id === card.id
              ? { ...m, actionCard: { ...m.actionCard, used: true, outcome: m.actionCard.outcome || msg } }
              : m
          )));
        } else {
          setError({ message: msg });
        }
        return;
      }

      const data = await replyBody(res, 'POST');
      if (!data) {
        onSupervisorActivity?.();
        await readResult();
        // These buttons go on with a step on this page. The stored conversation does not name it.
        if (btn.action === 'edit_timed_goal') openGoalForm(payload);
        else if (btn.action === 'prefill_create_project') fillInput('帮我创建一个项目叫 ');
        else if (btn.action === 'prefill_timed_goal') fillInput(`${payload.repo_name ? `在 ${payload.repo_name} 上` : ''}持续改进 2 小时：`);
        else if (btn.action === 'reject_clarified_intent') setError({ message: '服务器的回复没有传回来，请把刚才那句话再发一次。' });
        return;
      }
      const updatedCard: ActionCard = data.card || {
        ...card,
        used: true,
        outcome: typeof data.outcome === 'string' ? data.outcome : card.outcome,
      };
      setMessages(prev => {
        const mapped = prev.map(m => (
          m.actionCard?.id === card.id ? { ...m, actionCard: updatedCard } : m
        ));
        if (data.follow_up_message && typeof data.follow_up_message.text === 'string') {
          mapped.push({
            id: `act-follow-${Date.now()}`,
            role: 'assistant',
            text: data.follow_up_message.text,
            actionCard: data.follow_up_message.action_card,
            created_at: data.follow_up_message.created_at || new Date().toISOString(),
          });
        }
        return mapped;
      });
      onSupervisorActivity?.();
      if (data.client_action?.type === 'prefill_chat' && typeof data.client_action.text === 'string') {
        fillInput(data.client_action.text);
      } else if (data.client_action?.type === 'normal_chat' && typeof data.client_action.text === 'string') {
        const rawText = data.client_action.text;
        window.setTimeout(() => {
          void handleSend(undefined, undefined, undefined, { overrideText: rawText, skipUserBubble: true });
        }, 0);
      } else if (data.client_action?.type === 'edit_timed_goal') {
        const named = data.client_action.payload;
        openGoalForm(named && typeof named === 'object' ? named : payload);
      }
    } catch {
      setError({ message: '操作暂时没连上服务，请稍后再试' });
    } finally {
      setActionsInProgress(prev => {
        const next = { ...prev };
        delete next[card.id];
        return next;
      });
    }
  };

  // Keep changing callbacks in one ref so the memoised message list stays stable.
  const callbacksRef = useRef({
    onApprovalDecided,
    onPrepareTask,
    onOpenModelSettings,
    onOpenIntentSettings,
    onMakeGoal,
    handleApprovalDecision,
    handleCardAction,
  });
  callbacksRef.current = {
    onApprovalDecided,
    onPrepareTask,
    onOpenModelSettings,
    onOpenIntentSettings,
    onMakeGoal,
    handleApprovalDecision,
    handleCardAction,
  };
  const stableOnApprovalDecided = useCallback(() => {
    callbacksRef.current.onApprovalDecided?.();
  }, []);
  const stableOnPrepareTask = useCallback((suggestion: TaskSuggestion) => {
    callbacksRef.current.onPrepareTask?.(suggestion);
  }, []);
  const stableOnOpenModelSettings = useCallback(() => {
    callbacksRef.current.onOpenModelSettings?.();
  }, []);
  const stableOnOpenIntentSettings = useCallback(() => {
    callbacksRef.current.onOpenIntentSettings?.();
  }, []);
  const stableOnMakeGoal = useCallback((draft: string) => {
    callbacksRef.current.onMakeGoal?.(draft);
  }, []);
  const stableHandleApprovalDecision = useCallback(
    (approvalId: string, approve: boolean) => callbacksRef.current.handleApprovalDecision(approvalId, approve),
    [],
  );
  const stableHandleCardAction = useCallback(
    (card: ActionCard, btn: ActionCardButton) => callbacksRef.current.handleCardAction(card, btn),
    [],
  );
  const stableOnContinueChangeCard = useCallback(() => {
    setNotice('在下面接着说要怎么改。');
    textareaRef.current?.focus();
  }, []);
  const findGoalRequest = useCallback((messageId: string) => {
    const list = messagesRef.current;
    const messageIndex = list.findIndex(m => m.id === messageId);
    for (let i = messageIndex - 1; i >= 0; i -= 1) {
      const prev = list[i];
      if (prev.role === 'user' && prev.text.trim() && prev.text !== VOICE_PLACEHOLDER) {
        return prev.text;
      }
    }
    return '';
  }, []);

  const dayKey = new Date().toDateString();
  const placeholder = `给 ${displayName} 发消息…`;
  const showWelcome = messages.length === 0 && !historyLoading && !streamingDelta && !busy && error?.action !== 'history';
  const showDiscover = !discussionOnly && !historyLoading && messages.length < 3 && error?.action !== 'history';

  return (
    <div className="chat-panel-container" style={{ display: 'flex', flexDirection: 'column', height: '100%' }}>
      <div className="chat-stream-wrap" style={{ position: 'relative', display: 'flex', flexDirection: 'column', flex: 1, minHeight: 0 }}>
      <div className="event-stream" ref={streamRef} style={{ flex: 1, overflowY: 'auto' }} {...streamHandlers}>
        <div ref={contentRef} className="chat-stream-content">
        {setupChecklist}
        {showWelcome && (
          <div className="welcome-state">
            <div className="chat-welcome-avatar" aria-hidden="true" style={agentColor ? { background: agentColor } : undefined}>
              <span aria-hidden="true">🤖</span>
            </div>
            {discussionOnly ? (
              <>
                <h2>{agentName ? `与 ${agentName} 讨论当前目录方案` : '讨论当前工作目录方案'}</h2>
                <p>此处仅用于需求梳理、方案讨论与任务拆解，不会直接执行命令或修改代码。</p>
                <p>{discussionHandoffHint || '确认方案后，可在「任务与结果」检查「当前任务目标」，再点击「开始执行」。'}</p>
              </>
            ) : (
              <>
                <h2>{agentName ? `和 ${agentName} 聊点什么？` : '想聊点什么？'}</h2>
                <p>可以帮你查资料、跑命令、改代码，删除等危险操作会先问你。</p>
                {showDiscover && (
                  <div className="chat-discover-area is-welcome">
                    <DiscoverControls
                      recentProjectName={recentProjectName}
                      hasRunningGoal={hasRunningGoal}
                      examplesOpen={examplesOpen}
                      setExamplesOpen={setExamplesOpen}
                      examplesWrapRef={examplesWrapRef}
                      examplesLinkRef={examplesLinkRef}
                      fillComposer={fillComposer}
                    />
                  </div>
                )}
                <details className="welcome-nightly-commands">
                  <summary>高级：夜间任务（不用也能正常使用）</summary>
                  <p>夜间任务只在预览环境运行，不碰生产；默认运行 1 小时，最多处理 12 个任务，达到时间限制或任务配额会自动停止，发现的 Issue 会保留，方便之后继续处理。</p>
                  <p>示例：<code>{'/nightly_start 检查预览环境并修复失败的测试'}</code></p>
                  <ul>
                    <li><code>{'/nightly_start <objective>'}</code> 启动夜间任务</li>
                    <li><code>{'/nightly_status <run ID>'}</code> 查看运行状态</li>
                    <li><code>{'/nightly_cancel <run ID>'}</code> 取消运行中的任务</li>
                  </ul>
                  <p>请保留 <code>/nightly_start</code> 返回的 run ID，之后用它查询运行状态或取消任务。</p>
                </details>
              </>
            )}
          </div>
        )}

        <ChatMessageList
          messages={messages}
          token={token}
          displayName={displayName}
          agentColor={agentColor}
          dayKey={dayKey}
          busy={busy}
          approvalsInProgress={approvalsInProgress}
          actionsInProgress={actionsInProgress}
          canPrepare={Boolean(onPrepareTask)}
          canOpenIntent={Boolean(onOpenIntentSettings)}
          canOpenModelSettings={Boolean(onOpenModelSettings)}
          canMakeGoal={Boolean(onMakeGoal)}
          makeGoalDisabledReason={makeGoalDisabledReason}
          onApprovalDecided={stableOnApprovalDecided}
          onPrepareTask={stableOnPrepareTask}
          onOpenModelSettings={stableOnOpenModelSettings}
          onOpenIntentSettings={stableOnOpenIntentSettings}
          onMakeGoal={stableOnMakeGoal}
          onContinueChangeCard={stableOnContinueChangeCard}
          handleApprovalDecision={stableHandleApprovalDecision}
          handleCardAction={stableHandleCardAction}
          findGoalRequest={findGoalRequest}
        />

        <ChatStatusRows
          subagents={subagents}
          streamingDelta={streamingDelta}
          busy={busy}
          statusText={statusText}
          resumeWaiting={resumeWaiting}
          historyLoading={historyLoading}
          hasMessages={messages.length > 0}
          notice={notice}
          setNotice={setNotice}
          error={error}
          setError={setError}
          retryError={retryError}
          agentColor={agentColor}
          canStop={Boolean(stopJobId)}
          stopping={stopping}
          onStop={() => void handleStop()}
        />
        </div>
      </div>

      {showLatest && (
        <button type="button" className={`chat-jump-latest ${unseen ? 'has-new' : ''}`} onClick={jumpToLatest}>
          <span aria-hidden="true">↓</span> {unseen ? '有新消息' : '回到最新'}
        </button>
      )}
      </div>

      {showDiscover && !showWelcome && (
        <div className="chat-discover-area is-composer">
          <DiscoverControls
            recentProjectName={recentProjectName}
            hasRunningGoal={hasRunningGoal}
            examplesOpen={examplesOpen}
            setExamplesOpen={setExamplesOpen}
            examplesWrapRef={examplesWrapRef}
            examplesLinkRef={examplesLinkRef}
            fillComposer={fillComposer}
          />
        </div>
      )}

      <ChatComposer
        mentionAgents={pending ? undefined : mentionAgents}
        onAddressAgent={onAddressAgent}
        textareaRef={textareaRef}
        input={composerText}
        setInput={setComposerText}
        placeholder={pending ? `正在新建和 ${pending.agentName} 的对话，可以先打字…` : placeholder}
        note={pending ? (pending.send ? '对话建好后会自动发送' : '正在新建对话，这里打的字会带过去') : undefined}
        displayName={pending ? pending.agentName : displayName}
        touchKeyboard={touchKeyboard}
        agentSessionId={agentSessionId}
        handleNewChat={handleNewChat}
        handleSend={submitComposer}
        busy={pending ? pending.send : busy}
        voiceDisabled={Boolean(pending)}
        onComposingChange={pending ? setNewConversationComposing : undefined}
        setError={setError}
      />
    </div>
  );
}
