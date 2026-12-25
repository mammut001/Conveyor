import { looksLikeFailureText, looksLikeRawError } from '../components/chatFormat';
import type { ChatMessage, HistoryMessage } from './types';

/** What a history refresh can change on a card without adding a row. */
export function cardSignature(rows: HistoryMessage[]): string {
  return rows.map(row => row.change_card
    ? `c:${row.change_card.job_id}:${row.change_card.decision || ''}:${row.change_card.outcome || ''}:${row.change_card.files}`
    : row.delegation_card ? `d:${row.delegation_card.id || ''}:${row.delegation_card.status}:${row.delegation_card.result ? 1 : 0}` : '').join('|');
}

export function cardSignatureOf(rows: ChatMessage[]): string {
  return rows.map(row => row.changeCard
    ? `c:${row.changeCard.job_id}:${row.changeCard.decision || ''}:${row.changeCard.outcome || ''}:${row.changeCard.files}`
    : row.delegationCard ? `d:${row.delegationCard.id || ''}:${row.delegationCard.status}:${row.delegationCard.result ? 1 : 0}` : '').join('|');
}

export function mapHistoryMessages(raw: HistoryMessage[]): ChatMessage[] {
  return (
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
            id: appr.id, tool_name: appr.tool_name, arg: appr.arg, summary: appr.summary || '',
            text: m.text, expires_in_seconds: appr.expires_in_seconds,
          },
        };
      }
      return {
        ...base,
        resolvedApproval: {
          tool_name: appr.tool_name,
          arg: appr.arg,
          summary: appr.summary || '',
          status: appr.status,
        },
      };
    })
  );
}
