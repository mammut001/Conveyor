import { FormEvent, useCallback, useEffect, useLayoutEffect, useRef, useState, type ReactNode } from 'react';
import { FormattedText } from './FormattedText';
import { ChangeCardView, DelegationCardView, type ChangeCard, type DelegationCard } from './ChatCards';
import { VoiceRecorder } from './VoiceRecorder';
import { CopyButton } from './CopyButton';
import { buildGoalDraft } from './chatGoalDraft';
import { prepareButtonLabel, type TaskSuggestion } from './taskDraftHandoff';
import { useMediaQuery } from '../ux/shellNav';
import {
  CHANNEL_LABELS, ChatRequestError, STREAM_INTERRUPTED, describeApproval, describeChatError, formatChatTime, formatFullTime,
  looksLikeFailureText, looksLikeRawError, splitFailureText, stripDeepHint,
} from './chatFormat';

export type SubagentProgress = {
  call_id: string;
  index: number;
  title: string;
  status: 'queued' | 'running' | 'ok' | 'timeout' | 'error';
  elapsed: number;
  tools: string[];
};

export type { TaskSuggestion };

export type ChatMessage = {
  id: string;
  role: 'user' | 'assistant';
  text: string;
  created_at: string;
  /** A short system-style notice (理解指令 is down), never a model answer. */
  notice?: boolean;
  subagents?: SubagentProgress[];
  interrupted?: boolean;
  /** A stored reply that was really a backend error: shown as a short notice, raw text under 详情. */
  failedReply?: string;
  /** The chat provider failed this turn: `text` is the Chinese sentence, `detail` the raw error (under 详情). */
  failure?: { text: string; detail?: string };
  taskSuggestion?: TaskSuggestion;
  actionCard?: ActionCard;
  originChannel?: 'web' | 'telegram' | 'feishu';
  pendingApproval?: {
    id: string;
    tool_name: string;
    arg: string;
    summary: string;
    text: string;
    expires_in_seconds?: number;
  };
  // A decided/expired approval prompt restored from history: rendered as a
  // compact resolved record instead of a live-looking confirmation prompt.
  resolvedApproval?: {
    tool_name: string;
    arg: string;
    status: 'approved' | 'denied' | 'expired' | string;
  };
  changeCard?: ChangeCard;
  delegationCard?: DelegationCard;
};

export type ActionCardButton = {
  id: string;
  label: string;
  action: string;
  style?: string;
  payload?: Record<string, unknown>;
};

export type ActionCard = {
  id: string;
  title: string;
  text: string;
  buttons: ActionCardButton[];
  used?: boolean;
  outcome?: string;
  deadline_at?: string | null;
};

type HistoryApproval = { id: string; tool_name: string; arg: string; status: string; expires_in_seconds?: number };
type HistoryMessage = {
  origin_channel?: 'web' | 'telegram' | 'feishu'; role: 'user' | 'assistant'; text: string; created_at?: string; kind?: string;
  approval?: HistoryApproval; task_suggestion?: TaskSuggestion; action_card?: ActionCard;
  change_card?: ChangeCard; delegation_card?: DelegationCard;
};

/** One short Chinese sentence; the technical text stays behind 详情. */
type ChatError = { message: string; detail?: string; action?: 'send' | 'history' };
type FailedSend = { text: string; audio?: Blob; messageId: string };

export type ChatPanelProps = {
  token: string;
  active?: boolean;
  onApprovalDecided?: () => void;
  onPrepareTask?: (suggestion: TaskSuggestion) => void;
  onSessionChange?: (sessionId: string) => void;
  initialInput?: string;
  onInitialInputConsumed?: () => void;
  /** When set, this panel is one agent's conversation: the session is fixed
   *  and never read from or written to this browser's "last chat" slot. */
  agentSessionId?: string;
  agentName?: string;
  /** The Agent's colour, used for its avatar beside replies. */
  agentColor?: string;
  onBusyChange?: (busy: boolean) => void;
  setupChecklist?: ReactNode;
  /** A conversation another surface (the 会话 sidebar in 对话) asks this panel to open. */
  openSessionRequest?: { id: string; nonce: number } | null;
  /** Called when the owner sends a message from this panel (used by the first-run checklist). */
  onMessageSent?: () => void;
  /** Opens the 模型设置 dialog (used by a failed turn whose explanation points at 模型设置). */
  onOpenModelSettings?: () => void;
  /** Opens the 模型设置 dialog scrolled to the 理解指令 section (used by an intent-decider notice). */
  onOpenIntentSettings?: () => void;
  /** When true, this conversation is a worktree-scoped planning/discussion surface
   *  that prepares task goals rather than directly running commands or nightly jobs. */
  discussionOnly?: boolean;
  /** Second welcome sentence. Wide layout may name the left goal field; narrow layout names the tabs. */
  discussionHandoffHint?: string;
  /** 「项目」讨论专用：每条回复下面出现「设为目标」，把草稿（老板最后的要求 + 这条回复）交出去。
   *  主「对话」页不传，就不会出现这个按钮。 */
  onMakeGoal?: (draft: string) => void;
  /** 有值时「设为目标」不能点，这句话作为悬停提示。 */
  makeGoalDisabledReason?: string;
  onOpenSupervisorProject?: (req: {
    repoId: string;
    worktreeId?: string;
    tab?: 'goals' | 'workspace';
    goalOutcome?: string;
    goalId?: string;
    showChanges?: boolean;
  }) => void;
  onOpenWorkers?: () => void;
  /** 最近一次使用或创建过的项目名（来自已加载的目标/仓库列表，不额外轮询）。 */
  recentProjectName?: string;
  /** 是否有正在运行中的目标（来自已加载的目标列表）。 */
  hasRunningGoal?: boolean;
  /** 对话中触发了项目/目标动作卡片时通知外层刷新项目与目标状态。 */
  onSupervisorActivity?: () => void;
  /** Assistants the composer can address with @名字. */
  mentionAgents?: { id: string; name: string }[];
  /** Switch to that assistant and keep the rest of the draft. */
  onAddressAgent?: (agentId: string, remainder: string) => void;
};

const VOICE_PLACEHOLDER = '🎤 正在识别语音…';
const MAX_LENGTH = 8000;
const COUNTER_FROM = Math.ceil(MAX_LENGTH * 0.9);
const INTERRUPTED_NOTICE = '上次的回复被打断了，消息已放回输入框，可以重新发送';
const NAVIGATION_ONLY_ACTIONS = new Set([
  'open_project',
  'open_goal_progress',
  'open_workers',
  'open_code',
]);

function formatActionCardDeadline(deadlineAt?: string | null): string {
  const raw = (deadlineAt || '').trim();
  if (!raw) return '';
  const parsed = new Date(raw);
  if (Number.isNaN(parsed.getTime())) return '';
  const hhmm = parsed.toLocaleTimeString('zh-CN', {
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  });
  return `预计 ${hhmm} 结束`;
}

function SubagentCardGroup({ tasks, live }: { tasks: SubagentProgress[]; live?: boolean }) {
  if (!tasks || tasks.length === 0) return null;

  const okCount = tasks.filter(t => t.status === 'ok').length;
  const timeoutCount = tasks.filter(t => t.status === 'timeout').length;
  const errorCount = tasks.filter(t => t.status === 'error').length;
  const runningCount = tasks.filter(t => t.status === 'running' || t.status === 'queued').length;

  const summaryParts: string[] = [];
  summaryParts.push(`${tasks.length} 个子任务`);
  if (okCount > 0) summaryParts.push(`${okCount} 个已完成`);
  if (timeoutCount > 0) summaryParts.push(`${timeoutCount} 个超时`);
  if (errorCount > 0) summaryParts.push(`${errorCount} 个出错`);
  if (runningCount > 0) summaryParts.push(`${runningCount} 个运行中`);
  const summaryText = summaryParts.join(' · ');

  const content = (
    <div className="subagent-card-group">
      {live && (
        <div className="subagent-group-header">
          <span className="subagent-spinner" aria-hidden="true">🧩</span>
          <span>子任务进行中（{tasks.length - runningCount}/{tasks.length}）</span>
        </div>
      )}
      {tasks.map(task => {
        let chip = null;
        if (task.status === 'queued') {
          chip = <span className="subagent-chip chip-running">排队中</span>;
        } else if (task.status === 'running') {
          chip = <span className="subagent-chip chip-running"><span className="subagent-spinner" aria-hidden="true">⟳</span> 运行中</span>;
        } else if (task.status === 'ok') {
          chip = <span className="subagent-chip chip-ok">已完成</span>;
        } else if (task.status === 'timeout') {
          chip = <span className="subagent-chip chip-timeout">超时</span>;
        } else {
          chip = <span className="subagent-chip chip-error">出错</span>;
        }

        return (
          <div key={`${task.call_id}-${task.index}`} className="subagent-row">
            <div className="subagent-row-main">
              {chip}
              <span className="subagent-title" title={task.title}>{task.title}</span>
            </div>
            <div className="subagent-row-meta">
              <span>{task.elapsed.toFixed(1)} 秒</span>
              {task.tools && task.tools.length > 0 && (
                <span className="subagent-tools" title={task.tools.join(', ')}>
                  <code>{task.tools.join(', ')}</code>
                </span>
              )}
            </div>
          </div>
        );
      })}
    </div>
  );

  if (live) {
    return content;
  }

  return (
    <details className="subagent-summary-details">
      <summary className="subagent-summary-summary">
        <span aria-hidden="true">🧩</span>
        <span>{summaryText}</span>
      </summary>
      {content}
    </details>
  );
}

function sourceLabel(message: ChatMessage): string {
  // This page is the web console, so only messages that came in elsewhere (Telegram, 飞书)
  // carry a tag. Older history without a recorded entry point says nothing either.
  if (!message.originChannel || message.originChannel === 'web') return '';
  return CHANNEL_LABELS[message.originChannel] || '';
}

function MessageTime({ value }: { value: string }) {
  const label = formatChatTime(value);
  if (!label) return null;
  return <time dateTime={value} title={formatFullTime(value)}>{label}</time>;
}

function approvalLabel(status: string): string {
  return status === 'approved' ? '已批准'
    : status === 'denied' ? '已拒绝'
    : status === 'expired' ? '已过期'
    : '已处理';
}

/** What a history refresh can change on a card without adding a row. */
function cardSignature(rows: HistoryMessage[]): string {
  return rows.map(row => row.change_card
    ? `c:${row.change_card.job_id}:${row.change_card.decision || ''}:${row.change_card.outcome || ''}:${row.change_card.files}`
    : row.delegation_card ? `d:${row.delegation_card.id || ''}:${row.delegation_card.status}:${row.delegation_card.result ? 1 : 0}` : '').join('|');
}

function cardSignatureOf(rows: ChatMessage[]): string {
  return rows.map(row => row.changeCard
    ? `c:${row.changeCard.job_id}:${row.changeCard.decision || ''}:${row.changeCard.outcome || ''}:${row.changeCard.files}`
    : row.delegationCard ? `d:${row.delegationCard.id || ''}:${row.delegationCard.status}:${row.delegationCard.result ? 1 : 0}` : '').join('|');
}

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
  // Replies wear a robot avatar, not a Latin letter: the owner reads Chinese only (QA N29).
  const avatar = (
    <div className="transcript-avatar chat-avatar" aria-hidden="true" style={agentColor ? { background: agentColor } : undefined}>
      <span aria-hidden="true">🤖</span>
    </div>
  );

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

  const mapHistoryMessages = useCallback((raw: HistoryMessage[]): ChatMessage[] => (
    raw.map((m, idx) => {
      const plainAssistant = m.role === 'assistant' && !m.approval && !m.action_card && m.kind !== 'notice';
      // The run's own state decides: the backend stores a failed run as kind `error`.
      const failed = plainAssistant && (m.kind === 'error' || looksLikeFailureText(m.text));
      // Cards are placed by time among the transcript rows, so key them by what they show,
      // not by position: a new card above must not remount (and reset) the ones below.
      const cardKey = m.change_card?.job_id ? `card-change-${m.change_card.job_id}`
        : m.delegation_card?.id ? `card-delegation-${m.delegation_card.id}` : '';
      const base: ChatMessage = {
        id: cardKey || `hist-${idx}-${m.created_at || Date.now()}`,
        role: m.role,
        text: m.text,
        failure: failed ? { text: m.text } : undefined,
        failedReply: plainAssistant && !failed && looksLikeRawError(m.text) ? m.text : undefined,
        notice: m.role === 'assistant' && m.kind === 'notice',
        taskSuggestion: m.task_suggestion,
        actionCard: m.action_card,
        changeCard: m.change_card,
        delegationCard: m.delegation_card,
        originChannel: m.origin_channel,
        // No recorded time: show none rather than pretend it is "now".
        created_at: m.created_at || '',
      };
      const appr = m.approval;
      if (!appr) return base;
      if (appr.status === 'pending' && appr.id) {
        return {
          ...base,
          pendingApproval: {
            id: appr.id, tool_name: appr.tool_name, arg: appr.arg, summary: '',
            text: m.text, expires_in_seconds: appr.expires_in_seconds,
          },
        };
      }
      return { ...base, resolvedApproval: { tool_name: appr.tool_name, arg: appr.arg, status: appr.status } };
    })
  ), []);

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
  }, [token, mapHistoryMessages]);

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
  }, [loadHistory, takeInflight, restoreInterrupted, mapHistoryMessages]);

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
  }, [resumeWaiting, sessionId, token, mapHistoryMessages, loadHistory]);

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
  }, [active, sessionId, busy, token, mapHistoryMessages]);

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
  const trimmedProject = recentProjectName.trim();
  const exampleProject = trimmedProject || 'todo-app';
  const suggestionChips = [
    {
      label: '帮我建个新项目',
      fill: '帮我建个项目叫 ',
    },
    {
      label: '让它连续改几个小时',
      fill: trimmedProject ? `迭代 3 个小时，把 ${trimmedProject} 做好` : '迭代 3 个小时，把 ',
    },
    {
      label: '看看进度',
      fill: trimmedProject ? `${trimmedProject} 进度怎么样了` : '进度怎么样了',
    },
    ...(hasRunningGoal ? [{
      label: '先停下来',
      fill: '先停一下',
    }] : []),
  ];
  const exampleSentences = [
    '帮我建个项目叫 todo-app',
    `迭代 3 个小时，把 ${exampleProject} 做好`,
    `在 ${exampleProject} 上持续改进 2 小时：把首页做好`,
    `${exampleProject} 进度怎么样了`,
    '先停一下',
    `把 ${exampleProject} 接着做`,
  ];
  const discoverControls = (
    <>
      <div className="chat-suggestion-chips" role="group" aria-label="快捷说法">
        {suggestionChips.map(chip => (
          <button
            key={chip.label}
            type="button"
            className="chat-suggestion-chip"
            onClick={() => fillComposer(chip.fill)}
          >
            {chip.label}
          </button>
        ))}
      </div>
      <div className="chat-examples-wrap" ref={examplesWrapRef}>
        <button
          ref={examplesLinkRef}
          type="button"
          className="chat-examples-link"
          aria-expanded={examplesOpen}
          aria-haspopup="dialog"
          onClick={() => setExamplesOpen(open => !open)}
        >
          你可以这样说
        </button>
        {examplesOpen && (
          <div className="chat-examples-popover" role="dialog" aria-label="你可以这样说">
            <div className="chat-examples-popover-head">
              <span>直接这样发消息就行</span>
              <button
                type="button"
                className="chat-examples-close"
                aria-label="关闭"
                onClick={() => {
                  setExamplesOpen(false);
                  examplesLinkRef.current?.focus();
                }}
              >
                ×
              </button>
            </div>
            <ul className="chat-examples-list">
              {exampleSentences.map(sentence => (
                <li key={sentence}>
                  <button
                    type="button"
                    className="chat-example-item"
                    onClick={() => {
                      fillComposer(sentence);
                      setExamplesOpen(false);
                    }}
                  >
                    {sentence}
                  </button>
                </li>
              ))}
            </ul>
          </div>
        )}
      </div>
    </>
  );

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
                    {discoverControls}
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

        {messages.map((message, messageIndex) => {
          const source = sourceLabel(message);
          if (message.role === 'user') {
            return (
              <article key={message.id} className="transcript-message role-user chat-turn">
                <div className="chat-bubble">
                  <div className="transcript-content">
                    <FormattedText content={message.text} />
                  </div>
                </div>
                <footer className="transcript-footer chat-meta">
                  {source && (
                    <span className="chat-source-pill is-user">
                      <span className="transcript-source">{source}</span>
                    </span>
                  )}
                  <MessageTime value={message.created_at} />
                  <span className="chat-sent-check" aria-hidden="true">✓</span>
                </footer>
              </article>
            );
          }

          if (message.notice) {
            const wantsIntentSettings = message.text.includes('设置 › 理解指令');
            // With the button right there, the "go to 设置 › 理解指令" sentence is dropped.
            const noticeText = wantsIntentSettings && onOpenIntentSettings
              ? message.text.replace(/\s*可以到\s*设置\s*›\s*理解指令\s*看看。?\s*$/, '')
              : message.text;
            return (
              <article key={message.id} className="transcript-message role-assistant chat-turn chat-system-notice">
                <div className="transcript-content" role="status">
                  <p className="formatted-paragraph">{noticeText}</p>
                  {wantsIntentSettings && onOpenIntentSettings && (
                    <button type="button" className="chat-open-settings-button" onClick={onOpenIntentSettings}>
                      打开理解指令设置
                    </button>
                  )}
                </div>
              </article>
            );
          }

          if (message.changeCard || message.delegationCard) {
            return (
              <article key={message.id} className="transcript-message role-assistant chat-turn">
                {avatar}
                <div className="transcript-body">
                  {message.changeCard && (
                    <ChangeCardView
                      card={message.changeCard}
                      token={token}
                      onDecided={onApprovalDecided}
                      onContinue={() => { setNotice('在下面接着说要怎么改。'); textareaRef.current?.focus() }}
                    />
                  )}
                  {message.delegationCard && <DelegationCardView card={message.delegationCard} token={token} />}
                </div>
              </article>
            );
          }

          if (message.pendingApproval) {
            const appr = message.pendingApproval;
            const inProgress = Boolean(approvalsInProgress[appr.id]);
            const described = describeApproval(appr.tool_name, `${appr.summary} ${appr.text}`);
            return (
              <article key={message.id} className="transcript-message role-assistant chat-turn">
                {avatar}
                <div className="transcript-body">
                  <section className="approval-card chat-approval-card" aria-label="需要你确认">
                    <p className="chat-approval-kicker">需要你确认</p>
                    <h3>要执行这个操作吗？</h3>
                    <p className="chat-approval-summary">
                      操作：{described.action}{described.risk ? ` · 风险：${described.risk}` : ''}
                    </p>
                    {(appr.summary || appr.text || described.raw) && (
                      <details className="chat-approval-detail">
                        <summary>详情</summary>
                        {described.raw && <code>{described.raw}</code>}
                        <p>{appr.summary || appr.text}</p>
                      </details>
                    )}
                    {appr.arg && (
                      <p className="chat-approval-target">
                        对象：<code>{appr.arg}</code>
                      </p>
                    )}
                    <div className="action-row">
                      <button
                        type="button"
                        className="danger"
                        disabled={inProgress}
                        onClick={() => void handleApprovalDecision(appr.id, false)}
                      >
                        拒绝
                      </button>
                      <button
                        type="button"
                        className="primary"
                        disabled={inProgress}
                        onClick={() => void handleApprovalDecision(appr.id, true)}
                      >
                        {inProgress ? '正在执行…' : '批准'}
                      </button>
                    </div>
                  </section>
                </div>
              </article>
            );
          }

          if (message.resolvedApproval) {
            const r = message.resolvedApproval;
            return (
              <article key={message.id} className="transcript-message role-assistant chat-turn">
                {avatar}
                <div className="transcript-body">
                  <div className="transcript-content">
                    <p className="formatted-paragraph chat-approval-record">
                      <strong>{approvalLabel(r.status)}</strong>
                      {r.tool_name ? <> · {describeApproval(r.tool_name).action}</> : ' · 操作确认'}
                      {r.arg ? <> · <code>{r.arg}</code></> : null}
                    </p>
                  </div>
                </div>
              </article>
            );
          }

          if (message.failure) {
            // The stored text is `<Chinese explanation>` + newline + `原始信息：<raw>`. Show only the
            // explanation here; the raw provider text stays behind a collapsed 技术细节.
            const { explanation, raw } = splitFailureText(message.failure.text);
            const techRaw = raw || message.failure.detail || '';
            const wantsModelSettings = explanation.includes('模型设置');
            return (
              <article key={message.id} className="transcript-message role-assistant chat-turn">
                {avatar}
                <div className="transcript-body">
                  <div className="transcript-content chat-failed-reply" role="alert">
                    <p className="formatted-paragraph">{explanation}</p>
                    {techRaw && (
                      <details>
                        <summary>技术细节</summary>
                        <code>{techRaw}</code>
                      </details>
                    )}
                    {wantsModelSettings && onOpenModelSettings && (
                      <button type="button" className="chat-open-settings-button" onClick={onOpenModelSettings}>
                        打开模型设置
                      </button>
                    )}
                  </div>
                </div>
              </article>
            );
          }

          if (message.failedReply) {
            return (
              <article key={message.id} className="transcript-message role-assistant chat-turn">
                {avatar}
                <div className="transcript-body">
                  <div className="transcript-content chat-failed-reply">
                    <p className="formatted-paragraph">这条消息没有得到回复</p>
                    <details>
                      <summary>详情</summary>
                      <code>{message.failedReply}</code>
                    </details>
                  </div>
                </div>
              </article>
            );
          }

          const shownText = stripDeepHint(message.text);
          const actionCardDeadline = message.actionCard
            ? formatActionCardDeadline(message.actionCard.deadline_at)
            : '';
          return (
            <article key={message.id} className="transcript-message role-assistant chat-turn">
              {avatar}
              <div className="transcript-body">
                <div className="chat-bubble-head">
                  <span className="chat-bubble-avatar" aria-hidden="true" style={agentColor ? { background: agentColor } : undefined}>
                    <span aria-hidden="true">🤖</span>
                  </span>
                  <span className="chat-bubble-author" aria-hidden="true">{displayName}</span>
                  {source && (
                    <span className="chat-source-pill">
                      <span className="transcript-source">{source}</span>
                      <i className="chat-source-arrow" aria-hidden="true">›</i>
                    </span>
                  )}
                </div>
                {message.subagents && message.subagents.length > 0 && (
                  <SubagentCardGroup tasks={message.subagents} />
                )}
                <div className="transcript-content">
                  <FormattedText content={shownText} />
                </div>
                {message.taskSuggestion && onPrepareTask && (
                  <div className="action-row" style={{ marginTop: 10 }}>
                    <button type="button" className="primary" disabled={busy}
                      onClick={() => onPrepareTask(message.taskSuggestion!)}>
                      {prepareButtonLabel(message.taskSuggestion)}
                    </button>
                  </div>
                )}
                {message.actionCard && (
                  <section className="chat-action-card" aria-label={message.actionCard.title || '可执行操作'}>
                    {message.actionCard.title && (
                      <div className="chat-action-card-title">{message.actionCard.title}</div>
                    )}
                    {message.actionCard.text && message.actionCard.text !== shownText && (
                      <p className="chat-action-card-text">{message.actionCard.text}</p>
                    )}
                    {actionCardDeadline && (
                      <p className="chat-action-card-deadline">{actionCardDeadline}</p>
                    )}
                    {message.actionCard.buttons.length > 0 && (
                      <div className="action-row">
                        {message.actionCard.buttons.map(btn => {
                          const isNav = NAVIGATION_ONLY_ACTIONS.has(btn.action);
                          const disabled = !isNav && Boolean(
                            message.actionCard!.used || actionsInProgress[message.actionCard!.id],
                          );
                          return (
                            <button
                              key={btn.id}
                              type="button"
                              className={btn.style === 'primary' ? 'primary' : 'secondary'}
                              disabled={disabled}
                              onClick={() => void handleCardAction(message.actionCard!, btn)}
                            >
                              {btn.label}
                            </button>
                          );
                        })}
                      </div>
                    )}
                    {message.actionCard.used && message.actionCard.outcome && (
                      <div className="chat-action-card-outcome" role="status">
                        {message.actionCard.outcome}
                      </div>
                    )}
                  </section>
                )}
                <footer className="transcript-footer chat-meta">
                  {message.interrupted && <span>回答中断 · 已保留收到的内容</span>}
                  <MessageTime value={message.created_at} />
                  <CopyButton text={shownText} className="chat-copy-button" title="复制这条回复" />
                  {onMakeGoal && (
                    <button
                      type="button"
                      className="chat-goal-button"
                      disabled={Boolean(makeGoalDisabledReason)}
                      title={makeGoalDisabledReason || '把这段讨论填进「目标」，你检查修改后再点「开始」'}
                      onClick={() => {
                        if (makeGoalDisabledReason) return;
                        // 老板在这条回复之前最后一次说的话。
                        let request = '';
                        for (let i = messageIndex - 1; i >= 0; i -= 1) {
                          const prev = messages[i];
                          if (prev.role === 'user' && prev.text.trim() && prev.text !== VOICE_PLACEHOLDER) {
                            request = prev.text;
                            break;
                          }
                        }
                        onMakeGoal(buildGoalDraft(request, shownText));
                      }}
                    >
                      设为目标
                    </button>
                  )}
                </footer>
              </div>
            </article>
          );
        })}

        {subagents.length > 0 && (
          <article className="transcript-message role-assistant live-streaming chat-turn">
            {avatar}
            <div className="transcript-body">
              <SubagentCardGroup tasks={subagents} live />
            </div>
          </article>
        )}

        {streamingDelta && (
          <article className="transcript-message role-assistant live-streaming chat-turn">
            {avatar}
            <div className="transcript-body">
              <div className="transcript-content">
                <FormattedText content={streamingDelta} />
                <span className="typing-cursor" aria-hidden="true">▌</span>
              </div>
              <footer className="transcript-footer chat-meta">
                <span className="chat-live-label">{statusText || '正在回复…'}</span>
              </footer>
            </div>
          </article>
        )}

        {busy && !streamingDelta && (
          <div className="chat-thinking" role="status">
            {avatar}
            <span className="chat-thinking-dots" aria-hidden="true"><i /><i /><i /></span>
            <span>{statusText || '正在思考…'}</span>
          </div>
        )}

        {resumeWaiting && !busy && (
          <div className="chat-thinking" role="status">
            {avatar}
            <span>还在回复，好了会自动显示…</span>
          </div>
        )}

        {historyLoading && !messages.length && !busy && (
          <div className="chat-thinking" role="status">
            {avatar}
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
          {discoverControls}
        </div>
      )}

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
            <span className="chat-composer-hint">
              {!touchKeyboard && <>Enter 发送<span className="chat-hint-newline"> · Shift + Enter 换行</span></>}
            </span>
            <VoiceRecorder disabled={busy} onAudio={audio => { void handleSend(undefined, audio); }} onError={message => setError({ message })} />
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
    </div>
  );
}
