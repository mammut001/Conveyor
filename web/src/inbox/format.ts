import { channelLabel } from '../ux/knowledgeKit';
import type { InboxItem, Tone } from './types';

const RUN_STATUS: Record<string, { label: string; tone: Tone }> = {
  ok: { label: '已完成', tone: 'success' },
  executed: { label: '已批准并执行', tone: 'success' },
  approval_pending: { label: '等你批准', tone: 'warning' },
  error: { label: '失败', tone: 'danger' },
  escalate: { label: '需要你手动处理', tone: 'warning' },
  unavailable: { label: '没有运行', tone: 'danger' },
  denied: { label: '已拒绝', tone: 'muted' },
  expired: { label: '批准已过期', tone: 'muted' },
  cancelled: { label: '已取消', tone: 'muted' },
  interrupted: { label: '已中断', tone: 'warning' },
  missed: { label: '已错过', tone: 'warning' },
};

const APPROVAL_STATUS: Record<string, { label: string; tone: Tone }> = {
  approved: { label: '已批准', tone: 'success' },
  denied: { label: '已拒绝', tone: 'muted' },
  cancelled: { label: '已取消', tone: 'muted' },
  expired: { label: '批准已过期', tone: 'muted' },
};

export function statusOf(status?: string | null) {
  return RUN_STATUS[status || ''] || { label: status || '未知', tone: 'muted' as Tone };
}

export function itemStatus(item: InboxItem) {
  const appr = item.approval;
  if (item.status === 'approval_pending' && appr && appr.status !== 'pending') {
    return APPROVAL_STATUS[appr.status] || statusOf(appr.status);
  }
  return statusOf(item.status);
}

/** Server text for these outcomes is English; say what happened in Chinese first. */
export function runExplanation(item: InboxItem): string | null {
  switch (item.status) {
    case 'escalate':
      return '这次需要改代码或执行命令，定时任务不会自动去做。需要的话，请在“任务”里手动发起。';
    case 'unavailable':
      return '当时对话服务不可用，这次没有运行。';
    case 'error':
      return /timed out|运行超时/i.test(item.output || '') ? '运行超时，已自动停止。' : '运行时出错了。';
    default:
      return null;
  }
}

export function deliveryNotes(delivery?: Record<string, string>): string[] {
  if (!delivery) return [];
  return Object.entries(delivery)
    .filter(([channel]) => channel !== 'web')
    .map(([channel, state]) => {
      const label = channelLabel(channel);
      // Space between Chinese and Latin words: "发到 Telegram 失败", "发到飞书失败".
      const target = /^[\u3400-\u9fff]/.test(label) ? label : ` ${label} `;
      const value = String(state || '');
      if (value === 'ok') return `已发到${target}`.trim();
      if (value.startsWith('skipped')) {
        const why = /not configured/i.test(value) ? '（未连接）' : /no target/i.test(value) ? '（没有接收对象）' : '';
        return `没有发到${target}`.trim() + why;
      }
      return `发到${target}失败`;
    });
}

export function hasLongOutput(text: string) {
  return text.length > 600 || text.split('\n').length > 12;
}

export const DEFAULT_SCHEDULE = '0 9 * * *';
export const HOURS = Array.from({ length: 24 }, (_, hour) => hour);
export const MINUTES = Array.from({ length: 12 }, (_, step) => step * 5);
export const pad2 = (value: number) => String(value).padStart(2, '0');
