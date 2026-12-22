import { useEffect, useRef, useState } from 'react';
import type { Dispatch, FormEvent, SetStateAction } from 'react';
import {
  cronClock, formatUpcoming, friendlyError, mapCronServerError, presetFor, responseError, SCHEDULE_PRESETS,
  splitCron, validateCron, withClock,
} from '../ux/knowledgeKit';
import type { FriendlyError } from '../ux/knowledgeKit';
import { DEFAULT_SCHEDULE, MINUTES } from './format';
import { cronReading } from './schedule';
import type { Routine } from './types';

export type UseRoutineFormArgs = {
  token: string;
  agentId?: string;
  serverTimezone: string;
  setNotice: Dispatch<SetStateAction<{ text: string; showInbox?: boolean } | null>>;
  fetchRoutines: () => Promise<void>;
};

export function useRoutineForm({ token, agentId, serverTimezone, setNotice, fetchRoutines }: UseRoutineFormArgs) {
  // Create form state
  const [formOpen, setFormOpen] = useState(false);
  const [name, setName] = useState('');
  const [schedule, setSchedule] = useState(DEFAULT_SCHEDULE);
  const [clock, setClock] = useState('09:00');
  const [prompt, setPrompt] = useState('');
  const [deliverTg, setDeliverTg] = useState(false);
  const [deliverFs, setDeliverFs] = useState(false);
  const [formBusy, setFormBusy] = useState(false);
  const [formError, setFormError] = useState<FriendlyError | null>(null);
  const [nameError, setNameError] = useState('');
  const [promptError, setPromptError] = useState('');
  const [channels, setChannels] = useState<{ telegram?: boolean; feishu?: boolean } | null>(null);
  const nameRef = useRef<HTMLInputElement>(null);
  const promptRef = useRef<HTMLTextAreaElement>(null);
  const cronRef = useRef<HTMLInputElement>(null);

  // Which delivery channels are connected, so the form can say so.
  useEffect(() => {
    if (!formOpen || channels || !token) return;
    let active = true;
    fetch('/api/system/status', { headers: { Authorization: `Bearer ${token}` } })
      .then((res) => (res.ok ? res.json() : null))
      .then((data) => {
        if (!active) return;
        const known = data?.channels;
        setChannels(known ? { telegram: Boolean(known.telegram?.configured), feishu: Boolean(known.feishu?.configured) } : {});
      })
      .catch(() => { if (active) setChannels({}); });
    return () => { active = false; };
  }, [formOpen, channels, token]);

  const resetForm = () => {
    setName('');
    setSchedule(DEFAULT_SCHEDULE);
    setClock('09:00');
    setPrompt('');
    setDeliverTg(false);
    setDeliverFs(false);
    setFormError(null);
    setNameError('');
    setPromptError('');
  };

  const handleCreateRoutine = async (e: FormEvent) => {
    e.preventDefault();
    const trimmedName = name.trim();
    const trimmedPrompt = prompt.trim();
    const badName = !trimmedName ? '请填写名称' : '';
    const badPrompt = !trimmedPrompt ? '请写下要做的事' : '';

    setNameError(badName);
    setPromptError(badPrompt);

    if (badName) {
      nameRef.current?.focus();
      return;
    }
    if (badPrompt) {
      promptRef.current?.focus();
      return;
    }

    const fieldCount = splitCron(schedule).length;
    if (fieldCount !== 5) {
      setFormError({ message: 'cron 需要 5 段，用空格分开：分 时 日 月 周，例如 0 9 * * *', detail: '', raw: '' });
      cronRef.current?.focus();
      return;
    }
    const cronValidationError = validateCron(schedule);
    if (cronValidationError) {
      setFormError({ message: cronValidationError, detail: '', raw: '' });
      cronRef.current?.focus();
      return;
    }

    setFormBusy(true);
    setFormError(null);
    const deliver = ['web'];
    if (deliverTg) deliver.push('telegram');
    if (deliverFs) deliver.push('feishu');

    try {
      const res = await fetch('/api/routines', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          Authorization: `Bearer ${token}`,
        },
        body: JSON.stringify({
          ...(agentId ? { agent: agentId } : {}),
          name: trimmedName,
          schedule: splitCron(schedule).join(' '),
          prompt: trimmedPrompt,
          deliver,
        }),
      });
      if (!res.ok) throw await responseError(res);
      const created = await res.json().catch(() => null) as Routine | null;
      setNotice({ text: `已创建定时任务“${created?.name || trimmedName}”${created?.next_run_at ? `，下次运行：${formatUpcoming(created.next_run_at)}` : ''}。` });
      resetForm();
      setFormOpen(false);
      await fetchRoutines();
    } catch (err) {
      const raw = err instanceof Error ? err.message : typeof err === 'string' ? err : '';
      const mapped = mapCronServerError(raw);
      if (mapped) {
        setFormError({ message: mapped, detail: '', raw });
      } else {
        setFormError(friendlyError(err, '创建失败，请检查后重试'));
      }
    } finally {
      setFormBusy(false);
    }
  };

  const activePreset = presetFor(schedule);
  const scheduleClock = cronClock(schedule);
  const clockEditable = Boolean(scheduleClock) || !schedule.trim();
  const reading = cronReading(schedule, serverTimezone);

  const applyPreset = (id: string) => {
    const preset = SCHEDULE_PRESETS.find((p) => p.id === id);
    if (!preset) return;
    // Remember the last clock time so 每小时 → 每天 keeps what the user picked.
    if (scheduleClock) setClock(scheduleClock);
    const [h, m] = (scheduleClock || clock).split(':').map(Number);
    setSchedule(preset.build(h, m));
    if (formError) setFormError(null);
  };

  const [clockHour, clockMinute] = (scheduleClock || clock).split(':').map(Number);
  const minuteOptions = MINUTES.includes(clockMinute) ? MINUTES : [...MINUTES, clockMinute].sort((a, b) => a - b);

  const changeClock = (value: string) => {
    setClock(value);
    if (!value) return;
    if (!schedule.trim()) {
      const [h, m] = value.split(':').map(Number);
      setSchedule(`${m} ${h} * * *`);
    } else if (scheduleClock) {
      setSchedule(withClock(schedule, value));
    }
  };

  return {
    formOpen,
    setFormOpen,
    name,
    setName,
    schedule,
    setSchedule,
    prompt,
    setPrompt,
    deliverTg,
    setDeliverTg,
    deliverFs,
    setDeliverFs,
    formBusy,
    formError,
    setFormError,
    nameError,
    setNameError,
    promptError,
    setPromptError,
    channels,
    nameRef,
    promptRef,
    cronRef,
    resetForm,
    handleCreateRoutine,
    activePreset,
    clockEditable,
    reading,
    applyPreset,
    clockHour,
    clockMinute,
    minuteOptions,
    changeClock,
  };
}
