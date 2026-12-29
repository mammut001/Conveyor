import { memo } from 'react';
import { FormattedText } from '../components/FormattedText';
import { ChangeCardView, DelegationCardView } from '../components/ChatCards';
import { CopyButton } from '../components/CopyButton';
import { buildGoalDraft } from '../components/chatGoalDraft';
import { prepareButtonLabel, type TaskSuggestion } from '../components/taskDraftHandoff';
import { describeApproval, splitFailureText, stripDeepHint } from '../components/chatFormat';
import type { ActionCard, ActionCardButton, ChatMessage } from './types';
import {
  NAVIGATION_ONLY_ACTIONS, formatActionCardDeadline, sourceLabel, approvalLabel,
} from './labels';
import { SubagentCardGroup } from './SubagentCards';
import { MessageTime } from './MessageTime';
import { Avatar } from './Avatar';

export type ChatMessageRowProps = {
  message: ChatMessage;
  token: string;
  displayName: string;
  agentColor?: string;
  dayKey: string;
  busy: boolean;
  approvalBusy: boolean;
  actionBusy: boolean;
  canPrepare: boolean;
  canOpenIntent: boolean;
  canOpenModelSettings: boolean;
  canMakeGoal: boolean;
  makeGoalDisabledReason: string;
  onApprovalDecided: () => void;
  onPrepareTask: (suggestion: TaskSuggestion) => void;
  onOpenModelSettings: () => void;
  onOpenIntentSettings: () => void;
  onMakeGoal: (draft: string) => void;
  onContinueChangeCard: () => void;
  handleApprovalDecision: (approvalId: string, approve: boolean) => Promise<void>;
  handleCardAction: (card: ActionCard, btn: ActionCardButton) => Promise<void>;
  findGoalRequest: (messageId: string) => string;
};

export type ChatMessageListProps = {
  messages: ChatMessage[];
  token: string;
  displayName: string;
  agentColor?: string;
  dayKey: string;
  busy: boolean;
  approvalsInProgress: Record<string, boolean>;
  actionsInProgress: Record<string, boolean>;
  canPrepare: boolean;
  canOpenIntent: boolean;
  canOpenModelSettings: boolean;
  canMakeGoal: boolean;
  makeGoalDisabledReason: string;
  onApprovalDecided: () => void;
  onPrepareTask: (suggestion: TaskSuggestion) => void;
  onOpenModelSettings: () => void;
  onOpenIntentSettings: () => void;
  onMakeGoal: (draft: string) => void;
  onContinueChangeCard: () => void;
  handleApprovalDecision: (approvalId: string, approve: boolean) => Promise<void>;
  handleCardAction: (card: ActionCard, btn: ActionCardButton) => Promise<void>;
  findGoalRequest: (messageId: string) => string;
};

function UserMessageRow({ message, source }: { message: ChatMessage; source: string }) {
  return (
    <article className="transcript-message role-user chat-turn">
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

function NoticeMessageRow({ message, canOpenIntent, onOpenIntentSettings }: {
  message: ChatMessage;
  canOpenIntent: boolean;
  onOpenIntentSettings: () => void;
}) {
  const wantsIntentSettings = message.text.includes('设置 › 理解指令');
  // With the button right there, the "go to 设置 › 理解指令" sentence is dropped.
  const noticeText = wantsIntentSettings && canOpenIntent
    ? message.text.replace(/\s*可以到\s*设置\s*›\s*理解指令\s*看看。?\s*$/, '')
    : message.text;
  return (
    <article className="transcript-message role-assistant chat-turn chat-system-notice">
      <div className="transcript-content" role="status">
        <p className="formatted-paragraph">{noticeText}</p>
        {wantsIntentSettings && canOpenIntent && (
          <button type="button" className="chat-open-settings-button" onClick={onOpenIntentSettings}>
            打开理解指令设置
          </button>
        )}
      </div>
    </article>
  );
}

function CardsMessageRow({ message, token, agentColor, onApprovalDecided, onContinueChangeCard }: {
  message: ChatMessage;
  token: string;
  agentColor?: string;
  onApprovalDecided?: () => void;
  onContinueChangeCard: () => void;
}) {
  return (
    <article className="transcript-message role-assistant chat-turn">
      <Avatar agentColor={agentColor} />
      <div className="transcript-body">
        {message.changeCard && (
          <ChangeCardView
            card={message.changeCard}
            token={token}
            onDecided={onApprovalDecided}
            onContinue={onContinueChangeCard}
          />
        )}
        {message.delegationCard && <DelegationCardView card={message.delegationCard} token={token} />}
      </div>
    </article>
  );
}

function reminderCancelTarget(toolName: string, summary?: string): string {
  if (toolName === 'reminders.cancel' && summary?.startsWith('取消提醒 #')) {
    return summary.slice('取消提醒 '.length);
  }
  return '';
}

function PendingApprovalRow({ message, agentColor, approvalBusy, handleApprovalDecision }: {
  message: ChatMessage;
  agentColor?: string;
  approvalBusy: boolean;
  handleApprovalDecision: (approvalId: string, approve: boolean) => Promise<void>;
}) {
  const appr = message.pendingApproval!;
  const inProgress = approvalBusy;
  const described = describeApproval(appr.tool_name, `${appr.summary} ${appr.text}`);
  const reminderTarget = reminderCancelTarget(appr.tool_name, appr.summary);
  return (
    <article className="transcript-message role-assistant chat-turn">
      <Avatar agentColor={agentColor} />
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
          {(reminderTarget || appr.arg) && (
            <p className="chat-approval-target">
              对象：{reminderTarget || <code>{appr.arg}</code>}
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

function ResolvedApprovalRow({ message, agentColor }: {
  message: ChatMessage;
  agentColor?: string;
}) {
  const r = message.resolvedApproval!;
  const reminderTarget = reminderCancelTarget(r.tool_name, r.summary);
  return (
    <article className="transcript-message role-assistant chat-turn">
      <Avatar agentColor={agentColor} />
      <div className="transcript-body">
        <div className="transcript-content">
          <p className="formatted-paragraph chat-approval-record">
            <strong>{approvalLabel(r.status)}</strong>
            {r.tool_name ? <> · {describeApproval(r.tool_name).action}</> : ' · 操作确认'}
            {reminderTarget ? <> · {reminderTarget}</> : r.arg ? <> · <code>{r.arg}</code></> : null}
          </p>
        </div>
      </div>
    </article>
  );
}

function FailureMessageRow({ message, agentColor, canOpenModelSettings, onOpenModelSettings }: {
  message: ChatMessage;
  agentColor?: string;
  canOpenModelSettings: boolean;
  onOpenModelSettings: () => void;
}) {
  // The stored text is `<Chinese explanation>` + newline + `原始信息：<raw>`. Show only the
  // explanation here; the raw provider text stays behind a collapsed 技术细节.
  const { explanation, raw } = splitFailureText(message.failure!.text);
  const techRaw = raw || message.failure!.detail || '';
  const wantsModelSettings = explanation.includes('模型设置');
  return (
    <article className="transcript-message role-assistant chat-turn">
      <Avatar agentColor={agentColor} />
      <div className="transcript-body">
        <div className="transcript-content chat-failed-reply" role="alert">
          <p className="formatted-paragraph">{explanation}</p>
          {techRaw && (
            <details>
              <summary>技术细节</summary>
              <code>{techRaw}</code>
            </details>
          )}
          {wantsModelSettings && canOpenModelSettings && (
            <button type="button" className="chat-open-settings-button" onClick={onOpenModelSettings}>
              打开模型设置
            </button>
          )}
        </div>
      </div>
    </article>
  );
}

function FailedReplyRow({ message, agentColor }: {
  message: ChatMessage;
  agentColor?: string;
}) {
  return (
    <article className="transcript-message role-assistant chat-turn">
      <Avatar agentColor={agentColor} />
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

function ActionCardView({ actionCard, shownText, actionBusy, handleCardAction }: {
  actionCard: ActionCard;
  shownText: string;
  actionBusy: boolean;
  handleCardAction: (card: ActionCard, btn: ActionCardButton) => Promise<void>;
}) {
  const actionCardDeadline = formatActionCardDeadline(actionCard.deadline_at);
  return (
    <section className="chat-action-card" aria-label={actionCard.title || '可执行操作'}>
      {actionCard.title && (
        <div className="chat-action-card-title">{actionCard.title}</div>
      )}
      {actionCard.text && actionCard.text !== shownText && (
        <p className="chat-action-card-text">{actionCard.text}</p>
      )}
      {actionCardDeadline && (
        <p className="chat-action-card-deadline">{actionCardDeadline}</p>
      )}
      {actionCard.buttons.length > 0 && (
        <div className="action-row">
          {actionCard.buttons.map(btn => {
            const isNav = NAVIGATION_ONLY_ACTIONS.has(btn.action);
            const disabled = !isNav && Boolean(
              actionCard.used || actionBusy,
            );
            return (
              <button
                key={btn.id}
                type="button"
                className={btn.style === 'primary' ? 'primary' : 'secondary'}
                disabled={disabled}
                onClick={() => void handleCardAction(actionCard, btn)}
              >
                {btn.label}
              </button>
            );
          })}
        </div>
      )}
      {actionCard.used && actionCard.outcome && (
        <div className="chat-action-card-outcome" role="status">
          {actionCard.outcome}
        </div>
      )}
    </section>
  );
}

function ReplyMessageRow({
  message,
  source,
  displayName,
  agentColor,
  busy,
  actionBusy,
  canPrepare,
  canMakeGoal,
  onPrepareTask,
  handleCardAction,
  onMakeGoal,
  makeGoalDisabledReason,
  findGoalRequest,
}: {
  message: ChatMessage;
  source: string;
  displayName: string;
  agentColor?: string;
  busy: boolean;
  actionBusy: boolean;
  canPrepare: boolean;
  canMakeGoal: boolean;
  onPrepareTask: (suggestion: TaskSuggestion) => void;
  handleCardAction: (card: ActionCard, btn: ActionCardButton) => Promise<void>;
  onMakeGoal: (draft: string) => void;
  makeGoalDisabledReason: string;
  findGoalRequest: (messageId: string) => string;
}) {
  const shownText = stripDeepHint(message.text);
  return (
    <article className="transcript-message role-assistant chat-turn">
      <Avatar agentColor={agentColor} />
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
        {message.taskSuggestion && canPrepare && (
          <div className="action-row" style={{ marginTop: 10 }}>
            <button type="button" className="primary" disabled={busy}
              onClick={() => onPrepareTask(message.taskSuggestion!)}>
              {prepareButtonLabel(message.taskSuggestion)}
            </button>
          </div>
        )}
        {message.actionCard && (
          <ActionCardView
            actionCard={message.actionCard}
            shownText={shownText}
            actionBusy={actionBusy}
            handleCardAction={handleCardAction}
          />
        )}
        <footer className="transcript-footer chat-meta">
          {message.interrupted && <span>回答中断 · 已保留收到的内容</span>}
          <MessageTime value={message.created_at} />
          <CopyButton text={shownText} className="chat-copy-button" title="复制这条回复" />
          {canMakeGoal && (
            <button
              type="button"
              className="chat-goal-button"
              disabled={Boolean(makeGoalDisabledReason)}
              title={makeGoalDisabledReason || '把这段讨论填进「目标」，你检查修改后再点「开始」'}
              onClick={() => {
                if (makeGoalDisabledReason) return;
                // 老板在这条回复之前最后一次说的话。
                const request = findGoalRequest(message.id);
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
}

function ChatMessageRowInner({
  message,
  token,
  displayName,
  agentColor,
  dayKey,
  busy,
  approvalBusy,
  actionBusy,
  canPrepare,
  canOpenIntent,
  canOpenModelSettings,
  canMakeGoal,
  onApprovalDecided,
  onPrepareTask,
  onOpenModelSettings,
  onOpenIntentSettings,
  onMakeGoal,
  makeGoalDisabledReason,
  onContinueChangeCard,
  handleApprovalDecision,
  handleCardAction,
  findGoalRequest,
}: ChatMessageRowProps) {
  // Consumed through memo comparison so MessageTime rolls over after midnight.
  void dayKey;
  const source = sourceLabel(message);
  if (message.role === 'user') {
    return <UserMessageRow message={message} source={source} />;
  }

  if (message.notice) {
    return (
      <NoticeMessageRow
        message={message}
        canOpenIntent={canOpenIntent}
        onOpenIntentSettings={onOpenIntentSettings}
      />
    );
  }

  if (message.changeCard || message.delegationCard) {
    return (
      <CardsMessageRow
        message={message}
        token={token}
        agentColor={agentColor}
        onApprovalDecided={onApprovalDecided}
        onContinueChangeCard={onContinueChangeCard}
      />
    );
  }

  if (message.pendingApproval) {
    return (
      <PendingApprovalRow
        message={message}
        agentColor={agentColor}
        approvalBusy={approvalBusy}
        handleApprovalDecision={handleApprovalDecision}
      />
    );
  }

  if (message.resolvedApproval) {
    return <ResolvedApprovalRow message={message} agentColor={agentColor} />;
  }

  if (message.failure) {
    return (
      <FailureMessageRow
        message={message}
        agentColor={agentColor}
        canOpenModelSettings={canOpenModelSettings}
        onOpenModelSettings={onOpenModelSettings}
      />
    );
  }

  if (message.failedReply) {
    return <FailedReplyRow message={message} agentColor={agentColor} />;
  }

  return (
    <ReplyMessageRow
      message={message}
      source={source}
      displayName={displayName}
      agentColor={agentColor}
      busy={busy}
      actionBusy={actionBusy}
      canPrepare={canPrepare}
      canMakeGoal={canMakeGoal}
      onPrepareTask={onPrepareTask}
      handleCardAction={handleCardAction}
      onMakeGoal={onMakeGoal}
      makeGoalDisabledReason={makeGoalDisabledReason}
      findGoalRequest={findGoalRequest}
    />
  );
}

export const ChatMessageRow = memo(ChatMessageRowInner);

function ChatMessageListInner({
  messages,
  token,
  displayName,
  agentColor,
  dayKey,
  busy,
  approvalsInProgress,
  actionsInProgress,
  canPrepare,
  canOpenIntent,
  canOpenModelSettings,
  canMakeGoal,
  makeGoalDisabledReason,
  onApprovalDecided,
  onPrepareTask,
  onOpenModelSettings,
  onOpenIntentSettings,
  onMakeGoal,
  onContinueChangeCard,
  handleApprovalDecision,
  handleCardAction,
  findGoalRequest,
}: ChatMessageListProps) {
  return (
    <>
      {messages.map(message => (
        <ChatMessageRow
          key={message.id}
          message={message}
          token={token}
          displayName={displayName}
          agentColor={agentColor}
          dayKey={dayKey}
          busy={Boolean(message.taskSuggestion && canPrepare && busy)}
          approvalBusy={Boolean(message.pendingApproval && approvalsInProgress[message.pendingApproval.id])}
          actionBusy={Boolean(message.actionCard && actionsInProgress[message.actionCard.id])}
          canPrepare={canPrepare}
          canOpenIntent={canOpenIntent}
          canOpenModelSettings={canOpenModelSettings}
          canMakeGoal={canMakeGoal}
          makeGoalDisabledReason={canMakeGoal && message.role === 'assistant' ? makeGoalDisabledReason : ''}
          onApprovalDecided={onApprovalDecided}
          onPrepareTask={onPrepareTask}
          onOpenModelSettings={onOpenModelSettings}
          onOpenIntentSettings={onOpenIntentSettings}
          onMakeGoal={onMakeGoal}
          onContinueChangeCard={onContinueChangeCard}
          handleApprovalDecision={handleApprovalDecision}
          handleCardAction={handleCardAction}
          findGoalRequest={findGoalRequest}
        />
      ))}
    </>
  );
}

export const ChatMessageList = memo(ChatMessageListInner);
