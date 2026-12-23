import type { Dispatch, SetStateAction } from 'react';
import { FormattedText } from '../components/FormattedText';
import { formatDateTime, formatWhen } from '../ux/knowledgeKit';
import { deliveryNotes, hasLongOutput, itemStatus, runExplanation } from './format';
import type { InboxItem } from './types';

export type InboxItemCardProps = {
  item: InboxItem;
  approvalsInProgress: Record<string, 'approve' | 'reject' | undefined>;
  expanded: Record<number, boolean>;
  setExpanded: Dispatch<SetStateAction<Record<number, boolean>>>;
  handleMarkRead: (runId: number) => Promise<void>;
  handleApprovalDecision: (approvalId: string, approve: boolean) => Promise<void>;
};

export function InboxItemCard({
  item,
  approvalsInProgress,
  expanded,
  setExpanded,
  handleMarkRead,
  handleApprovalDecision,
}: InboxItemCardProps) {
  const isUnread = !item.read_at;
  const appr = item.approval;
  const inProgress = appr ? approvalsInProgress[appr.id] : undefined;
  const status = itemStatus(item);
  const explanation = runExplanation(item);
  const output = item.status === 'approval_pending' && (item.output === 'Approval pending' || item.output === '等你批准') ? '' : (item.output || '');
  const long = hasLongOutput(output);
  const open = Boolean(expanded[item.id]);
  const notes = deliveryNotes(item.delivery);

  return (
    <li
        className={`kn-card kn-inbox-item${isUnread ? ' is-unread' : ''}`}
      onClick={() => {
        if (isUnread) void handleMarkRead(item.id);
      }}
    >
      <header className="kn-inbox-head">
        <div className="kn-inbox-title">
          <strong>{item.routine_name}</strong>
          <span className={`kn-status kn-status-${status.tone}`}>{status.label}</span>
          {item.trigger === 'manual' && <span className="kn-tag kn-tag-muted">手动运行</span>}
          {item.trigger === 'webhook' && <span className="kn-tag kn-tag-muted">Webhook 触发</span>}
          {isUnread && <span className="kn-unread-label">未读</span>}
        </div>
        <time dateTime={item.started_at} title={formatDateTime(item.started_at)}>
          {formatWhen(item.started_at)}
        </time>
      </header>

      {explanation && <p className="kn-inbox-explain">{explanation}</p>}
      {output && (explanation ? (
        <details className="kn-raw">
          <summary>查看原始信息</summary>
          <pre>{output}</pre>
        </details>
      ) : (
        <>
          <div className={`kn-inbox-output${long && !open ? ' is-clamped' : ''}`}>
            <FormattedText content={output} />
          </div>
          {long && (
            <button
              type="button"
              className="kn-link"
              onClick={(e) => {
                e.stopPropagation();
                setExpanded((prev) => ({ ...prev, [item.id]: !open }));
              }}
            >
              {open ? '收起' : '展开全文'}
            </button>
          )}
        </>
      ))}

      {appr && (
        <div className={`kn-approval${appr.status === 'pending' ? ' is-pending' : ''}`}>
          {appr.status === 'pending' ? (
            <>
              <p>
                <strong>需要你批准才能继续。</strong>
                {appr.expires_at ? <span>{formatDateTime(appr.expires_at)} 前有效</span> : null}
              </p>
              <div className="kn-row-actions">
                <button
                  type="button"
                  className="kn-btn kn-btn-primary"
                  disabled={Boolean(inProgress)}
                  onClick={(e) => {
                    e.stopPropagation();
                    void handleApprovalDecision(appr.id, true);
                  }}
                >
                  {inProgress === 'approve' ? '执行中…' : '批准'}
                </button>
                <button
                  type="button"
                  className="kn-btn kn-btn-danger"
                  disabled={Boolean(inProgress)}
                  onClick={(e) => {
                    e.stopPropagation();
                    void handleApprovalDecision(appr.id, false);
                  }}
                >
                  {inProgress === 'reject' ? '处理中…' : '拒绝'}
                </button>
              </div>
            </>
          ) : (
            <p className="kn-approval-done">
              {appr.status === 'approved'
                ? '已批准并执行。'
                : appr.status === 'denied'
                ? '已拒绝，没有执行。'
                : appr.status === 'cancelled'
                ? '定时任务已删除，这次批准已作废。'
                : '批准已过期，没有执行。'}
            </p>
          )}
        </div>
      )}

      {(notes.length > 0 || isUnread) && (
        <footer className="kn-inbox-foot">
          {notes.length > 0 && <span className="kn-inbox-delivery">{notes.join(' · ')}</span>}
          {isUnread && (
            <button
              type="button"
              className="kn-btn kn-btn-quiet"
              onClick={(e) => {
                e.stopPropagation();
                void handleMarkRead(item.id);
              }}
            >
              标为已读
            </button>
          )}
        </footer>
      )}
    </li>
  );
}
