import { type FormEvent, useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { type TaskSuggestion } from './taskDraftHandoff';
import { useMediaQuery } from '../ux/shellNav';
import {
  ChatRequestError, STREAM_INTERRUPTED, describeChatError, looksLikeRawError,
} from './chatFormat';
import type {
  SubagentProgress, ChatMessage, ActionCardButton, ActionCard,
  HistoryMessage, ChatError, FailedSend, ChatPanelProps,
} from '../chat/types';
import { VOICE_PLACEHOLDER, INTERRUPTED_NOTICE } from '../chat/labels';
import { cardSignature, cardSignatureOf, mapHistoryMessages } from '../chat/history';
import { DiscoverControls } from '../chat/DiscoverControls';
import { ChatMessageRow } from '../chat/ChatMessageRow';
import { ChatStatusRows } from '../chat/ChatStatusRows';
import { ChatComposer } from '../chat/ChatComposer';

export type { SubagentProgress, ChatMessage, ActionCardButton, ActionCard, ChatPanelProps } from '../chat/types';
export type { TaskSuggestion };

export function ChatPanel({ token, active = true, onPrepareTask, onApprovalDecided, onSessionChange, initialInput, onInitialInputConsumed, agentSessionId, agentName, agentColor, onBusyChange, setupChecklist, openSessionRequest, onMessageSent, onOpenModelSettings, onOpenIntentSettings, discussionOnly = false, discussionHandoffHint = '', onMakeGoal, makeGoalDisabledReason = '', onOpenSupervisorProject, onOpenWorkers, recentProjectName = '', hasRunningGoal = false, onSupervisorActivity, mentionAgents, onAddressAgent }: ChatPanelProps) {
  const [sessionId, setSessionId] = useState<string>(() => agentSessionId || localStorage.getItem('conveyor-chat-session') || '');
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  // Reading a restored conversation must not flash the welcome state first.
  const [historyLoading, setHistoryLoading] = useState(false);
  const draftKey = `conveyor-chat-draft:v1:${agentSessionId || 'free-chat'}`;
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
  const [resumeWaiting, setResumeWaiting] = useState(false);
  // Set below, once checkResumeWaiting exists; the initial history load calls it through this ref.
  const checkResumeWaitingRef = useRef<(msgs: ChatMessage[]) => Promise<void>>(async () => {});
  useEffect(() => { onBusyChange?.(busy); }, [busy, onBusyChange]);
  const [error, setError] = useState<ChatError | null>(null);
  // Not an error: tells the owner that a reply cut off by leaving the page was put back in the box.
  const [notice, setNotice] = useState('');
  // Return is a line break on touch keyboards (no Shift+Enter there); 发送 is the way to send.
  const touchKeyboard = useMediaQuery('(pointer: coarse)');
  const [streamingDelta, setStreamingDelta] = useState('');
  const [statusText, setStatusText] = useState('');
  const [subagents, setSubagents] = useState<SubagentProgress[]>([]);
  const subagentsRef = useRef<SubagentProgress[]>([]);
  subagentsRef.current = subagents;
  const [approvalsInProgress, setApprovalsInProgress] = useState<Record<string, boolean>>({});
  const [actionsInProgress, setActionsInProgress] = useState<Record<string, boolean>>({});
  const streamRef = useRef<HTMLDivElement>(null);
  const contentRef = useRef<HTMLDivElement>(null);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const lastScrollTopRef = useRef(0);
  const lastClientHeightRef = useRef(0);
  const followStreamRef = useRef(true);
  const adjustingLayoutRef = useRef(false);
  const adjustingRafRef = useRef<number | null>(null);
  const lastUserScrollAtRef = useRef(0);
  const sendingRef = useRef(false);
  const requestRef = useRef<AbortController | null>(null);
  const historyVersionRef = useRef(0);
  const failedSendRef = useRef<FailedSend | null>(null);
  const [showLatest, setShowLatest] = useState(false);
  const [unseen, setUnseen] = useState(false);
  const [examplesOpen, setExamplesOpen] = useState(false);
  const examplesWrapRef = useRef<HTMLDivElement>(null);
  const examplesLinkRef = useRef<HTMLButtonElement>(null);
  const displayName = agentName || 'Conveyor';

  const fillComposer = useCallback((text: string) => {
    setInput(text);
    window.setTimeout(() => {
      const node = textareaRef.current;
      if (!node) return;
      node.focus();
      const end = text.length;
      node.setSelectionRange(end, end);
    }, 0);
  }, []);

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
      const res = await fetch(`/api/chat/history?session_id=${encodeURIComponent(sid)}`, {
        headers: { Authorization: `Bearer ${token}` },
      });
      if (version !== historyVersionRef.current) return null;
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        throw new ChatRequestError(body.error || '', res.status);
      }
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

  const checkResumeWaiting = useCallback(async (msgs: ChatMessage[]) => {
    const lastMessage = [...msgs].reverse().find(m => !m.notice);
    if (!lastMessage || lastMessage.role !== 'user') return;
    const now = new Date();
    const created = new Date(lastMessage.created_at);
    if (isNaN(created.getTime()) || (now.getTime() - created.getTime()) > 15 * 60 * 1000) return;

    try {
      const res = await fetch('/api/jobs', {
        headers: { Authorization: `Bearer ${token}` },
      });
      if (!res.ok) return;
      const data = await res.json();
      const job = data.jobs.find((j: any) => j.channel === 'web' && (j.state === 'queued' || j.state === 'running') && j.metadata?.original_text === lastMessage.text);
      if (job && !sendingRef.current) setResumeWaiting(true);
    } catch { }
  }, [token]);
  checkResumeWaitingRef.current = checkResumeWaiting;
  // A new message or another conversation ends the wait for the old reply.
  useEffect(() => { if (busy) setResumeWaiting(false); }, [busy]);
  useEffect(() => { setResumeWaiting(false); }, [sessionId]);

  useEffect(() => {
    if (!resumeWaiting) return;
    let alive = true;
    let startTime = Date.now();
    const interval = window.setInterval(async () => {
      if (Date.now() - startTime > 10 * 60 * 1000) {
        setResumeWaiting(false);
        return;
      }
      try {
        const res = await fetch(`/api/chat/history?session_id=${encodeURIComponent(sessionId)}`, {
          headers: { Authorization: `Bearer ${token}` },
        });
        if (!alive || !res.ok) return;
        const data = await res.json();
        const newMessages = mapHistoryMessages(data.messages);
        const lastMessage = [...newMessages].reverse().find(m => !m.notice);
        if (lastMessage && lastMessage.role === 'assistant') {
          setMessages(newMessages);
          setResumeWaiting(false);
          return;
        }

        const jobsRes = await fetch('/api/jobs', {
          headers: { Authorization: `Bearer ${token}` },
        });
        if (!jobsRes.ok) return;
        const jobsData = await jobsRes.json();
        const job = jobsData.jobs.find((j: any) => j.channel === 'web' && (j.state === 'queued' || j.state === 'running') && j.metadata?.original_text === [...newMessages].reverse().find(m => !m.notice)?.text);
        if (!job) {
          setResumeWaiting(false);
          void loadHistory(sessionId);
        }
      } catch { }
    }, 3000);
    return () => {
      alive = false;
      window.clearInterval(interval);
    };
  }, [resumeWaiting, sessionId, token, loadHistory]);

  // Open a conversation another surface asked for (a 会话 sidebar row in 对话):
  // the panel becomes that session and reads its messages.
  const openConversation = useCallback((sid: string) => {
    historyVersionRef.current++;
    followStreamRef.current = true;
    lastUserScrollAtRef.current = 0;
    failedSendRef.current = null;
    setShowLatest(false);
    setUnseen(false);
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
    void loadHistory(sid);
    textareaRef.current?.focus();
  }, [agentSessionId, loadHistory]);
  const openedNonceRef = useRef(0);
  useEffect(() => {
    // An agent's conversation is fixed, and a reply in flight is never interrupted.
    const request = openSessionRequest;
    if (!request || agentSessionId || request.nonce === openedNonceRef.current || busy) return;
    openedNonceRef.current = request.nonce;
    openConversation(request.id);
  }, [openSessionRequest, agentSessionId, busy, openConversation]);

  // Quietly pick up background messages (e.g. goal finish reports) when returning
  // to 对话 or while idle, without ever wiping in-memory messages on empty mocks.
  const wasActiveRef = useRef(active);
  useEffect(() => {
    const becameActive = active && !wasActiveRef.current;
    wasActiveRef.current = active;
    if (!active || !sessionId || busy) return;
    let alive = true;
    const syncNewMessages = async () => {
      if (!alive || sendingRef.current) return;
      const versionAtStart = historyVersionRef.current;
      try {
        const res = await fetch(`/api/chat/history?session_id=${encodeURIComponent(sessionId)}`, {
          headers: { Authorization: `Bearer ${token}` },
        });
        if (!alive || !res.ok || versionAtStart !== historyVersionRef.current || sendingRef.current) return;
        const data = await res.json();
        if (!alive || !Array.isArray(data.messages) || versionAtStart !== historyVersionRef.current) return;
        const incoming = data.messages as HistoryMessage[];
        setMessages(prev => {
          if (incoming.length > prev.length) return mapHistoryMessages(incoming);
          // Same rows, but a card moved on (approved in 待处理, a delegation finished): refresh it.
          if (incoming.length === prev.length && cardSignature(incoming) !== cardSignatureOf(prev)) {
            return mapHistoryMessages(incoming);
          }
          return prev;
        });
      } catch {
        // background refresh never surfaces transient errors
      }
    };
    if (becameActive) {
      void syncNewMessages();
    }
    const timer = window.setInterval(() => {
      if (document.visibilityState !== 'hidden') {
        void syncNewMessages();
      }
    }, 15_000);
    return () => {
      alive = false;
      window.clearInterval(timer);
    };
  }, [active, sessionId, busy, token]);

  const scheduleClearAdjusting = useCallback(() => {
    if (adjustingRafRef.current !== null) {
      cancelAnimationFrame(adjustingRafRef.current);
    }
    adjustingRafRef.current = requestAnimationFrame(() => {
      adjustingRafRef.current = null;
      adjustingLayoutRef.current = false;
    });
  }, []);

  useEffect(() => () => {
    if (adjustingRafRef.current !== null) {
      cancelAnimationFrame(adjustingRafRef.current);
      adjustingRafRef.current = null;
    }
  }, []);

  const scrollToLatest = useCallback(() => {
    const node = streamRef.current;
    if (node) {
      adjustingLayoutRef.current = true;
      node.scrollTo({ top: node.scrollHeight, behavior: 'instant' });
      lastScrollTopRef.current = node.scrollTop;
      lastClientHeightRef.current = node.clientHeight;
      scheduleClearAdjusting();
    }
  }, [scheduleClearAdjusting]);

  useLayoutEffect(() => {
    if (active && followStreamRef.current) scrollToLatest();
  }, [active, messages, streamingDelta, statusText, subagents, error, scrollToLatest]);

  // New content while the reader is up in the history: offer a jump instead of moving them.
  useEffect(() => {
    if (!followStreamRef.current) setUnseen(true);
  }, [messages, streamingDelta]);

  // Markdown can finish loading after the message render; viewport changes can
  // also reflow a long answer. Follow those size changes only for readers at end.
  useEffect(() => {
    if (!active || !streamRef.current || !contentRef.current) return;
    const observer = new ResizeObserver(() => {
      if (followStreamRef.current) scrollToLatest();
    });
    observer.observe(streamRef.current);
    observer.observe(contentRef.current);
    return () => observer.disconnect();
  }, [active, scrollToLatest]);

  // The box grows with its text (1 to about 8 lines), then scrolls.
  const resizeComposer = useCallback(() => {
    const node = textareaRef.current;
    if (!node || node.offsetParent === null) return;
    // Measuring briefly collapses the box, which lets the browser clamp the
    // message list's scroll position; put the reader back where they were.
    const stream = streamRef.current;
    const previousTop = stream?.scrollTop ?? 0;
    lastUserScrollAtRef.current = 0;
    adjustingLayoutRef.current = true;
    node.style.height = 'auto';
    const max = parseFloat(getComputedStyle(node).maxHeight) || 200;
    node.style.height = `${Math.min(node.scrollHeight, max)}px`;
    node.style.overflowY = node.scrollHeight > max ? 'auto' : 'hidden';
    if (stream) {
      stream.scrollTo({ top: followStreamRef.current ? stream.scrollHeight : previousTop, behavior: 'instant' });
      lastScrollTopRef.current = stream.scrollTop;
      lastClientHeightRef.current = stream.clientHeight;
    }
    scheduleClearAdjusting();
  }, [scheduleClearAdjusting]);
  useLayoutEffect(() => { resizeComposer(); }, [input, active, resizeComposer]);
  useEffect(() => {
    window.addEventListener('resize', resizeComposer);
    return () => window.removeEventListener('resize', resizeComposer);
  }, [resizeComposer]);
  useEffect(() => {
    if (streamRef.current) lastClientHeightRef.current = streamRef.current.clientHeight;
  }, []);

  const jumpToLatest = () => {
    followStreamRef.current = true;
    lastUserScrollAtRef.current = 0;
    setShowLatest(false);
    setUnseen(false);
    scrollToLatest();
  };

  const handleNewChat = () => {
    historyVersionRef.current++;
    followStreamRef.current = true;
    lastUserScrollAtRef.current = 0;
    failedSendRef.current = null;
    setShowLatest(false);
    setUnseen(false);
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

  const handleApprovalDecision = async (approvalId: string, approve: boolean) => {
    setApprovalsInProgress(prev => ({ ...prev, [approvalId]: true }));
    setError(null);
    try {
      const res = await fetch(`/api/approvals/${encodeURIComponent(approvalId)}/${approve ? 'approve' : 'reject'}`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          Authorization: `Bearer ${token}`,
        },
        body: JSON.stringify({}),
      });
      // 404 = token already decided elsewhere or expired.
      if (!res.ok && res.status !== 404) {
        const body = await res.json().catch(() => ({}));
        throw new ChatRequestError(body.error || '', res.status);
      }
      const data = res.ok ? await res.json() : { status: 'expired', result: '' };
      const status = data.status === 'accepted' ? 'approved' : data.status === 'rejected' ? 'denied' : 'expired';
      setMessages(prev => {
        const next: ChatMessage[] = [];
        for (const m of prev) {
          if (m.pendingApproval?.id === approvalId) {
            next.push({
              ...m,
              pendingApproval: undefined,
              resolvedApproval: { tool_name: m.pendingApproval.tool_name, arg: m.pendingApproval.arg, status },
            });
            if (data.result) {
              next.push({ id: `result-${approvalId}`, role: 'assistant', text: data.result, created_at: new Date().toISOString() });
            }
          } else {
            next.push(m);
          }
        }
        return next;
      });
      if (onApprovalDecided) onApprovalDecided();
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
      const named = text.match(/^@(\S+)(?:\s+([\s\S]*))?$/);
      if (named) {
        const query = named[1].toLowerCase();
        const target = mentionAgents.find(item => item.name.toLowerCase() === query)
          || (query ? mentionAgents.find(item => item.name.toLowerCase().startsWith(query)) : undefined);
        if (target && target.name !== agentName && onAddressAgent) {
          onAddressAgent(target.id, (named[2] || '').trim());
          setInput('');
          return;
        }
        if (target && target.name === agentName) {
          text = (named[2] || '').trim();
          if (!text) return;
        }
      }
    }
    const skipUserBubble = Boolean(options?.skipUserBubble);
    if (!text || sendingRef.current) return;
    sendingRef.current = true;
    historyVersionRef.current++;
    followStreamRef.current = true;
    lastUserScrollAtRef.current = 0;
    failedSendRef.current = null;
    setShowLatest(false);
    setUnseen(false);
    const controller = new AbortController();
    requestRef.current = controller;
    let partialText = '';
    let receivedAnswer = false;
    let completed = false;
    let streamError = false;
    let failure: unknown = null;

    if (retry) {
      // The failed bubble is replaced by the retried one when nothing followed it.
      setMessages(prev => prev.length && prev[prev.length - 1].id === retry.messageId ? prev.slice(0, -1) : prev);
      // The failed text was put back in the box for editing; retrying sends it, so clear that copy.
      if (!voice) setInput(current => current.trim() === retry.text.trim() ? '' : current);
    } else if (!voice && !skipUserBubble) {
      setInput('');
    }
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
      const res = await fetch(
        voice ? `/api/chat/voice?session_id=${encodeURIComponent(sessionId)}` : '/api/chat',
        {
          method: 'POST',
          signal: controller.signal,
          headers: {
            'Content-Type': voice ? voice.type : 'application/json',
            Authorization: `Bearer ${token}`,
          },
          body: voice || JSON.stringify({
            message: text,
            session_id: sessionId || undefined,
          }),
        },
      );

      if (!res.ok) {
        const data = await res.json().catch(() => ({}));
        throw new ChatRequestError(data.error || '', res.status);
      }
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
                setSessionId(payload.session_id);
                if (!agentSessionId) localStorage.setItem('conveyor-chat-session', payload.session_id);
                if (onSessionChange) onSessionChange(payload.session_id);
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
      sendingRef.current = false;
      requestRef.current = null;
      setBusy(false);
      setStreamingDelta('');
      setStatusText('');
      setSubagents([]);
      subagentsRef.current = [];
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
      const res = await fetch('/api/chat/actions', {
        method: 'POST',
        headers: {
          Authorization: `Bearer ${token}`,
          'Content-Type': 'application/json',
        },
        body: JSON.stringify({ action_id: btn.id }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        const msg = typeof data.error === 'string' && data.error ? data.error : '操作失败，请稍后再试';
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
        setInput(data.client_action.text);
        window.setTimeout(() => textareaRef.current?.focus(), 0);
      } else if (data.client_action?.type === 'normal_chat' && typeof data.client_action.text === 'string') {
        const rawText = data.client_action.text;
        window.setTimeout(() => {
          void handleSend(undefined, undefined, undefined, { overrideText: rawText, skipUserBubble: true });
        }, 0);
      } else if (data.client_action?.type === 'edit_timed_goal') {
        const navPayload = (
          data.client_action.payload && typeof data.client_action.payload === 'object'
            ? data.client_action.payload
            : payload
        ) as Record<string, unknown>;
        onOpenSupervisorProject?.({
          repoId: typeof navPayload.repo_id === 'string' ? navPayload.repo_id : '',
          worktreeId: typeof navPayload.worktree_id === 'string' ? navPayload.worktree_id : undefined,
          tab: 'goals',
          goalOutcome: typeof navPayload.goal_outcome === 'string' ? navPayload.goal_outcome : undefined,
        });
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

  const placeholder = `给 ${displayName} 发消息…`;
  const showWelcome = messages.length === 0 && !historyLoading && !streamingDelta && !busy && error?.action !== 'history';
  const showDiscover = !discussionOnly && !historyLoading && messages.length < 3 && error?.action !== 'history';

  return (
    <div className="chat-panel-container" style={{ display: 'flex', flexDirection: 'column', height: '100%' }}>
      <div className="chat-stream-wrap" style={{ position: 'relative', display: 'flex', flexDirection: 'column', flex: 1, minHeight: 0 }}>
      <div className="event-stream" ref={streamRef} style={{ flex: 1, overflowY: 'auto' }}
        onWheel={e => {
          if (e.deltaY < 0) lastUserScrollAtRef.current = performance.now();
        }}
        onTouchMove={() => {
          lastUserScrollAtRef.current = performance.now();
        }}
        onKeyDown={e => {
          if (e.key === 'ArrowUp' || e.key === 'PageUp' || e.key === 'Home' || (e.key === ' ' && e.shiftKey)) {
            lastUserScrollAtRef.current = performance.now();
          }
        }}
        onPointerDown={e => {
          if (e.target === e.currentTarget) lastUserScrollAtRef.current = performance.now();
        }}
        onScroll={e => {
          const node = e.currentTarget;
          const isSyntheticScroll = !e.nativeEvent.isTrusted;
          const recentUserInput = performance.now() - lastUserScrollAtRef.current < 250;
          const resized = node.clientHeight !== lastClientHeightRef.current;
          const scrollDecreased = node.scrollTop < lastScrollTopRef.current;

          // Ignore layout/resize-induced scroll clamping unless a real user scroll or explicit synthetic scroll occurred.
          if (adjustingLayoutRef.current && !recentUserInput && !isSyntheticScroll) {
            lastScrollTopRef.current = node.scrollTop;
            lastClientHeightRef.current = node.clientHeight;
            return;
          }

          lastClientHeightRef.current = node.clientHeight;
          const nearBottom = node.scrollHeight - node.scrollTop - node.clientHeight < 80;
          if (nearBottom) {
            followStreamRef.current = true;
          } else if (
            scrollDecreased
            && (recentUserInput || isSyntheticScroll || (!adjustingLayoutRef.current && !resized))
          ) {
            followStreamRef.current = false;
          }
          lastScrollTopRef.current = node.scrollTop;
          setShowLatest(!followStreamRef.current);
          if (followStreamRef.current) setUnseen(false);
        }}>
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

        {messages.map((message, messageIndex) => (
          <ChatMessageRow
            key={message.id}
            message={message}
            token={token}
            displayName={displayName}
            agentColor={agentColor}
            busy={busy}
            approvalsInProgress={approvalsInProgress}
            actionsInProgress={actionsInProgress}
            onApprovalDecided={onApprovalDecided}
            onPrepareTask={onPrepareTask}
            onOpenModelSettings={onOpenModelSettings}
            onOpenIntentSettings={onOpenIntentSettings}
            onMakeGoal={onMakeGoal}
            makeGoalDisabledReason={makeGoalDisabledReason}
            onContinueChangeCard={() => { setNotice('在下面接着说要怎么改。'); textareaRef.current?.focus() }}
            handleApprovalDecision={handleApprovalDecision}
            handleCardAction={handleCardAction}
            findGoalRequest={() => {
              let request = '';
              for (let i = messageIndex - 1; i >= 0; i -= 1) {
                const prev = messages[i];
                if (prev.role === 'user' && prev.text.trim() && prev.text !== VOICE_PLACEHOLDER) {
                  request = prev.text;
                  break;
                }
              }
              return request;
            }}
          />
        ))}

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
        mentionAgents={mentionAgents}
        onAddressAgent={onAddressAgent}
        textareaRef={textareaRef}
        input={input}
        setInput={setInput}
        placeholder={placeholder}
        displayName={displayName}
        touchKeyboard={touchKeyboard}
        agentSessionId={agentSessionId}
        handleNewChat={handleNewChat}
        handleSend={handleSend}
        busy={busy}
        setError={setError}
      />
    </div>
  );
}
