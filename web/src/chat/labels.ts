import { CHANNEL_LABELS } from '../components/chatFormat';
import type { ChatMessage } from './types';

export const VOICE_PLACEHOLDER = '🎤 正在识别语音…';
export const MAX_LENGTH = 8000;
export const COUNTER_FROM = Math.ceil(MAX_LENGTH * 0.9);
export const INTERRUPTED_NOTICE = '上次的回复被打断了，消息已放回输入框，可以重新发送';
export const NAVIGATION_ONLY_ACTIONS = new Set([
  'open_project',
  'open_goal_progress',
  'open_workers',
  'open_code',
]);

export function formatActionCardDeadline(deadlineAt?: string | null): string {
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

export function sourceLabel(message: ChatMessage): string {
  // This page is the web console, so only messages that came in elsewhere (Telegram, 飞书)
  // carry a tag. Older history without a recorded entry point says nothing either.
  if (!message.originChannel || message.originChannel === 'web') return '';
  return CHANNEL_LABELS[message.originChannel] || '';
}

export function approvalLabel(status: string): string {
  return status === 'approved' ? '已批准'
    : status === 'denied' ? '已拒绝'
    : status === 'expired' ? '已过期'
    : '已处理';
}
