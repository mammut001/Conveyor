import type { ReactNode } from 'react';
import type { ChangeCard, DelegationCard } from '../components/ChatCards';
import type { TaskSuggestion } from '../components/taskDraftHandoff';

export type SubagentProgress = {
  call_id: string;
  index: number;
  title: string;
  status: 'queued' | 'running' | 'ok' | 'timeout' | 'error';
  elapsed: number;
  tools: string[];
};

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
    summary?: string;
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

export type HistoryApproval = { id: string; tool_name: string; arg: string; summary?: string; status: string; expires_in_seconds?: number };
export type HistoryMessage = {
  origin_channel?: 'web' | 'telegram' | 'feishu'; role: 'user' | 'assistant'; text: string; created_at?: string; kind?: string;
  approval?: HistoryApproval; task_suggestion?: TaskSuggestion; action_card?: ActionCard;
  change_card?: ChangeCard; delegation_card?: DelegationCard;
};

/** One short Chinese sentence; the technical text stays behind 详情. */
export type ChatError = { message: string; detail?: string; action?: 'send' | 'history' };
export type FailedSend = { text: string; audio?: Blob; messageId: string };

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
