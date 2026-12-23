import { useCallback, useState } from 'react';
import type { FormEvent } from 'react';
import { formatDateTime, formatUpcoming, friendlyError, pickArray, readJson, responseError } from '../ux/knowledgeKit';
import type { Reminder } from './types';

export function useReminders(token: string) {
  const [reminders, setReminders] = useState<Reminder[]>([]);
  const [remindersLoaded, setRemindersLoaded] = useState(false);
  const [newReminderText, setNewReminderText] = useState('');
  const [creatingReminder, setCreatingReminder] = useState(false);
  const [createReminderError, setCreateReminderError] = useState('');
  const [createReminderStatus, setCreateReminderStatus] = useState('');
  const [confirmCancelReminderId, setConfirmCancelReminderId] = useState<number | null>(null);
  const [reminderBusyId, setReminderBusyId] = useState<number | null>(null);
  const [reminderErrors, setReminderErrors] = useState<Record<number, string>>({});

  const fetchReminders = useCallback(async () => {
    if (!token) return;
    try {
      const res = await fetch('/api/reminders', {
        headers: { Authorization: `Bearer ${token}` },
      });
      if (!res.ok) return;
      const data = await readJson(res);
      // Tolerate unrelated fallback mocks that return `{ items: [] }` without a `reminders` key.
      const list =
        data && typeof data === 'object' && !Array.isArray(data) && !('reminders' in data)
          ? []
          : pickArray<Reminder>(data, 'reminders');
      setReminders(list);
      setRemindersLoaded(true);
    } catch {
      // Keep 运行结果 and 定时任务 usable if reminders fail to load.
    }
  }, [token]);

  const handleCreateReminder = async (e: FormEvent) => {
    e.preventDefault();
    const trimmed = newReminderText.trim();
    if (!trimmed || creatingReminder) return;
    setCreatingReminder(true);
    setCreateReminderError('');
    setCreateReminderStatus('');
    try {
      const res = await fetch('/api/reminders', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          Authorization: `Bearer ${token}`,
        },
        body: JSON.stringify({ text: trimmed }),
      });
      if (!res.ok) throw await responseError(res);
      const data = await readJson(res).catch(() => null) as { reminder?: Reminder } | null;
      const created = data && typeof data === 'object' ? data.reminder : undefined;
      const when = created?.due_at
        ? (formatUpcoming(created.due_at) || formatDateTime(created.due_at) || created.due_at)
        : '';
      const bodyText = created?.text || trimmed;
      setNewReminderText('');
      setCreateReminderStatus(`已添加：${when ? `${when} ` : ''}${bodyText}`);
      await fetchReminders();
    } catch (err) {
      setCreateReminderError(friendlyError(err, '没能添加提醒，请检查时间和内容后重试').message);
    } finally {
      setCreatingReminder(false);
    }
  };

  const handleCancelReminder = async (rem: Reminder) => {
    setReminderBusyId(rem.id);
    setReminderErrors((prev) => {
      if (!(rem.id in prev)) return prev;
      const next = { ...prev };
      delete next[rem.id];
      return next;
    });
    try {
      const res = await fetch(`/api/reminders/${rem.id}/cancel`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${token}` },
        body: '{}',
      });
      if (!res.ok) throw await responseError(res);
      setReminders((prev) => prev.filter((item) => item.id !== rem.id));
      setConfirmCancelReminderId((prev) => (prev === rem.id ? null : prev));
    } catch (err) {
      const friendly = friendlyError(err, '取消失败，请重试');
      setReminderErrors((prev) => ({ ...prev, [rem.id]: friendly.message }));
      setConfirmCancelReminderId((prev) => (prev === rem.id ? null : prev));
    } finally {
      setReminderBusyId(null);
    }
  };

  return {
    reminders,
    remindersLoaded,
    newReminderText,
    setNewReminderText,
    creatingReminder,
    createReminderError,
    setCreateReminderError,
    createReminderStatus,
    setCreateReminderStatus,
    confirmCancelReminderId,
    setConfirmCancelReminderId,
    reminderBusyId,
    reminderErrors,
    setReminderErrors,
    fetchReminders,
    handleCreateReminder,
    handleCancelReminder,
  };
}
