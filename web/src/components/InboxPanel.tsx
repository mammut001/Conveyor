import { useCallback, useEffect, useRef, useState } from 'react';
import { applyInboxDecision, isStale } from '../approvalFreshness';
import { markInboxAllRead, markInboxRead, postError, postInboxApproval } from '../pending/actions';
import {
  ErrorNote, friendlyError, responseError,
  type FriendlyError, pickArray, readJson, useLoadingTimeout,
} from '../ux/knowledgeKit';
import { HookSecretCard } from '../inbox/HookSecretCard';
import { InboxItemCard } from '../inbox/InboxItemCard';
import { RemindersSection } from '../inbox/RemindersSection';
import { RoutineCard } from '../inbox/RoutineCard';
import { RoutineForm } from '../inbox/RoutineForm';
import type { ConfirmHookAction, CreatedHookInfo, InboxItem, Routine } from '../inbox/types';
import { useReminders } from '../inbox/useReminders';
import { useRoutineForm } from '../inbox/useRoutineForm';

export type { InboxItem, Reminder, Routine, RoutineHook } from '../inbox/types';

export type InboxPanelProps = {
  token: string;
  onUnreadChange?: (count: number) => void;
  onApprovalDecided?: () => void;
  webhooksEnabled?: boolean;
  /** The 定时任务 feature flag: when it is off the page says so instead of calling the API. */
  routinesEnabled?: boolean;
  /** New routines are created for this agent and report into its conversation. */
  agentId?: string;
  agentName?: string;
};

export function InboxPanel({ token, onUnreadChange, onApprovalDecided, webhooksEnabled, routinesEnabled, agentId, agentName }: InboxPanelProps) {
  const [disabled, setDisabled] = useState(false);
  const disabledRef = useRef(false);
  const [items, setItems] = useState<InboxItem[]>([]);
  const [unreadCount, setUnreadCount] = useState(0);
  const [routinesList, setRoutinesList] = useState<Routine[]>([]);
  const [serverTimezone, setServerTimezone] = useState<string>('');
  const [loaded, setLoaded] = useState({ inbox: false, routines: false });
  const [error, setError] = useState<FriendlyError | null>(null);
  const [notice, setNotice] = useState<{ text: string; showInbox?: boolean } | null>(null);
  const [approvalsInProgress, setApprovalsInProgress] = useState<Record<string, 'approve' | 'reject' | undefined>>({});
  const [expanded, setExpanded] = useState<Record<number, boolean>>({});
  const fetchGen = useRef(0);

  // Routine actions
  const [routineBusy, setRoutineBusy] = useState<{ id: number; action: 'run' | 'toggle' | 'delete' } | null>(null);
  const [confirmDeleteId, setConfirmDeleteId] = useState<number | null>(null);

  // Reminders
  const {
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
  } = useReminders(token);

  // Webhook state
  const [confirmHookAction, setConfirmHookAction] = useState<ConfirmHookAction | null>(null);
  const [createdHookInfo, setCreatedHookInfo] = useState<CreatedHookInfo | null>(null);
  const [hookBusyId, setHookBusyId] = useState<number | null>(null);
  const inboxRef = useRef<HTMLElement>(null);
  const newRoutineRef = useRef<HTMLButtonElement>(null);
  const formWasOpen = useRef(false);

  useLoadingTimeout(!error && (!loaded.inbox || !loaded.routines), () => setError(friendlyError('timeout', '加载太久了，请重试')));

  const fetchInbox = useCallback(async () => {
    if (disabledRef.current || !token) return;
    const gen = ++fetchGen.current;
    try {
      const res = await fetch('/api/inbox?limit=50', {
        headers: { Authorization: `Bearer ${token}` },
      });
      if (res.status === 409) {
        disabledRef.current = true;
        setDisabled(true);
        return;
      }
      if (!res.ok) throw await responseError(res);
      const data = await readJson(res);
      const list = pickArray<InboxItem>(data, 'items');
      if (isStale(gen, fetchGen.current)) return;
      setItems(list);
      setLoaded((prev) => (prev.inbox ? prev : { ...prev, inbox: true }));
      const count = Number((data as { unread?: unknown })?.unread || 0) || 0;
      setUnreadCount(count);
      onUnreadChange?.(count);
    } catch (err) {
      if (isStale(gen, fetchGen.current) || disabledRef.current) return;
      setError(friendlyError(err, '没能读取收件箱，请稍后重试'));
    }
  }, [token, onUnreadChange]);

  const fetchRoutines = useCallback(async () => {
    if (disabledRef.current || !token) return;
    try {
      const res = await fetch('/api/routines', {
        headers: { Authorization: `Bearer ${token}` },
      });
      if (res.status === 409) {
        disabledRef.current = true;
        setDisabled(true);
        return;
      }
      if (!res.ok) throw await responseError(res);
      const data = await readJson(res);
      const list = pickArray<Routine>(data, 'routines');
      setRoutinesList(list);
      setServerTimezone(data && typeof data === 'object' ? String((data as { timezone?: unknown }).timezone || '') : '');
      setLoaded((prev) => (prev.routines ? prev : { ...prev, routines: true }));
    } catch (err) {
      if (!disabledRef.current) {
        setError(friendlyError(err, '没能读取定时任务，请稍后重试'));
      }
    }
  }, [token]);

  useEffect(() => {
    // Not known yet (system status still loading): wait and show 加载中… rather than guessing.
    if (routinesEnabled === undefined) return;
    // The feature is off: the page says so without asking the server (no 409 in the console).
    if (!routinesEnabled) {
      disabledRef.current = true;
      setDisabled(true);
      setLoaded({ inbox: true, routines: true });
      return;
    }
    disabledRef.current = false;
    setDisabled(false);
    void fetchInbox();
    void fetchRoutines();
  }, [fetchInbox, fetchRoutines, routinesEnabled]);

  // Own effect so a later routinesEnabled flip does not fetch reminders again.
  // A hidden tab skips the 15 s tick; showing it reads once.
  useEffect(() => {
    const refresh = () => {
      if (document.visibilityState !== 'visible') return;
      void fetchReminders();
    };
    refresh();
    const timer = window.setInterval(refresh, 15_000);
    const onVisibility = () => {
      if (document.visibilityState === 'visible') refresh();
    };
    document.addEventListener('visibilitychange', onVisibility);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener('visibilitychange', onVisibility);
    };
  }, [fetchReminders]);

  useEffect(() => {
    if (disabled || disabledRef.current || !routinesEnabled) return;
    const refresh = () => {
      if (document.visibilityState !== 'visible' || disabledRef.current) return;
      void fetchInbox();
      void fetchRoutines();
    };
    const timer = window.setInterval(refresh, 15_000);
    const onVisibility = () => {
      if (document.visibilityState === 'visible') refresh();
    };
    document.addEventListener('visibilitychange', onVisibility);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener('visibilitychange', onVisibility);
    };
  }, [fetchInbox, fetchRoutines, disabled, routinesEnabled]);

  useEffect(() => {
    if (!notice) return;
    const timer = window.setTimeout(() => setNotice(null), 6000);
    return () => window.clearTimeout(timer);
  }, [notice]);

  const {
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
  } = useRoutineForm({ token, agentId, serverTimezone, setNotice, fetchRoutines });


  // Focus moves into the form when it opens and back to its button when it closes.
  useEffect(() => {
    if (formOpen) nameRef.current?.focus();
    else if (formWasOpen.current) newRoutineRef.current?.focus();
    formWasOpen.current = formOpen;
  }, [formOpen]);

  const handleMarkRead = async (runId: number) => {
    try {
      const posted = await markInboxRead(token, runId);
      if (!posted.ok) throw postError(posted, '没能标成已读');
      // Drop an in-flight poll, then paint read before the refetch returns.
      fetchGen.current += 1;
      setItems((prev) =>
        prev.map((it) => (it.id === runId ? { ...it, read_at: new Date().toISOString() } : it))
      );
      setUnreadCount((c) => Math.max(0, c - 1));
      onUnreadChange?.(Math.max(0, unreadCount - 1));
    } catch {
      // The mark did not stick. Drop the poll that left before this click;
      // the refetch below is the list the server has now.
      fetchGen.current += 1;
    }
    await fetchInbox();
  };

  const handleMarkAllRead = async () => {
    try {
      const posted = await markInboxAllRead(token);
      if (!posted.ok) throw postError(posted, '没能全部标为已读');
      // Drop an in-flight poll, then paint read before the refetch returns.
      fetchGen.current += 1;
      setItems((prev) =>
        prev.map((it) => ({ ...it, read_at: it.read_at || new Date().toISOString() }))
      );
      setUnreadCount(0);
      onUnreadChange?.(0);
      await fetchInbox();
    } catch (err) {
      fetchGen.current += 1;
      setError(friendlyError(err, '没能全部标为已读，请重试'));
      await fetchInbox();
    }
  };

  const handleApprovalDecision = async (approvalId: string, approve: boolean) => {
    setApprovalsInProgress((prev) => ({ ...prev, [approvalId]: approve ? 'approve' : 'reject' }));
    try {
      const posted = await postInboxApproval(token, approvalId, approve);
      if (!posted.ok && posted.status !== 404) throw postError(posted, approve ? '批准没有成功，请重试' : '拒绝没有成功，请重试');
      const status = !posted.ok ? 'expired' : approve ? 'approved' : 'denied';
      // Drop an in-flight poll, then paint the decision before the refetch returns.
      fetchGen.current += 1;
      setItems((prev) => applyInboxDecision(prev, approvalId, status));
      await fetchInbox();
      onApprovalDecided?.();
    } catch (err) {
      setError(friendlyError(err, approve ? '批准没有成功，请重试' : '拒绝没有成功，请重试'));
    } finally {
      setApprovalsInProgress((prev) => ({ ...prev, [approvalId]: undefined }));
    }
  };

  const handleToggleRoutine = async (r: Routine) => {
    const action = r.enabled ? 'pause' : 'resume';
    setRoutineBusy({ id: r.id, action: 'toggle' });
    try {
      const res = await fetch(`/api/routines/${r.id}/${action}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${token}` },
        body: '{}',
      });
      if (!res.ok) throw await responseError(res);
      await fetchRoutines();
    } catch (err) {
      setError(friendlyError(err, r.enabled ? '暂停失败，请重试' : '恢复失败，请重试'));
    } finally {
      setRoutineBusy(null);
    }
  };

  const handleRunNow = async (r: Routine) => {
    setRoutineBusy({ id: r.id, action: 'run' });
    setNotice(null);
    try {
      const res = await fetch(`/api/routines/${r.id}/run`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${token}` },
        body: '{}',
      });
      if (!res.ok) throw await responseError(res);
      setNotice({ text: `“${r.name}”已运行完，结果已放进收件箱。`, showInbox: true });
      await fetchInbox();
      await fetchRoutines();
    } catch (err) {
      setError(friendlyError(err, '运行失败，请稍后重试'));
    } finally {
      setRoutineBusy(null);
    }
  };

  const handleDeleteRoutine = async (r: Routine) => {
    setRoutineBusy({ id: r.id, action: 'delete' });
    try {
      const res = await fetch(`/api/routines/${r.id}`, {
        method: 'DELETE',
        headers: { Authorization: `Bearer ${token}` },
      });
      if (!res.ok) throw await responseError(res);
      setConfirmDeleteId(null);
      setNotice({ text: `已删除定时任务“${r.name}”。` });
      await fetchRoutines();
    } catch (err) {
      setError(friendlyError(err, '删除失败，请重试'));
    } finally {
      setRoutineBusy(null);
    }
  };

  const handleCreateOrRotateHook = async (routine: Routine, action: 'create' | 'rotate') => {
    setHookBusyId(routine.id);
    setError(null);
    try {
      const res = await fetch(`/api/routines/${routine.id}/hook`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          Authorization: `Bearer ${token}`,
        },
        body: '{}',
      });
      if (!res.ok) throw await responseError(res);
      const data = await res.json();
      setCreatedHookInfo({
        routineId: routine.id,
        routineName: routine.name,
        hook_id: data.hook_id,
        secret: data.secret,
        path: data.path,
      });
      setConfirmHookAction(null);
      await fetchRoutines();
    } catch (err) {
      setError(friendlyError(err, action === 'create' ? '创建 Webhook 失败，请重试' : '更换密钥失败，请重试'));
    } finally {
      setHookBusyId(null);
    }
  };

  const handleDeleteHook = async (routineId: number) => {
    setHookBusyId(routineId);
    setError(null);
    try {
      const res = await fetch(`/api/routines/${routineId}/hook`, {
        method: 'DELETE',
        headers: { Authorization: `Bearer ${token}` },
      });
      if (!res.ok && res.status !== 404) throw await responseError(res);
      if (createdHookInfo?.routineId === routineId) {
        setCreatedHookInfo(null);
      }
      setConfirmHookAction(null);
      await fetchRoutines();
    } catch (err) {
      setError(friendlyError(err, '移除 Webhook 失败，请重试'));
    } finally {
      setHookBusyId(null);
    }
  };

  const remindersSection = (
    <RemindersSection
      reminders={reminders}
      remindersLoaded={remindersLoaded}
      newReminderText={newReminderText}
      setNewReminderText={setNewReminderText}
      creatingReminder={creatingReminder}
      createReminderError={createReminderError}
      setCreateReminderError={setCreateReminderError}
      createReminderStatus={createReminderStatus}
      setCreateReminderStatus={setCreateReminderStatus}
      confirmCancelReminderId={confirmCancelReminderId}
      setConfirmCancelReminderId={setConfirmCancelReminderId}
      reminderBusyId={reminderBusyId}
      reminderErrors={reminderErrors}
      setReminderErrors={setReminderErrors}
      handleCreateReminder={handleCreateReminder}
      handleCancelReminder={handleCancelReminder}
    />
  );

  if (disabled) {
    return (
      <div className="stream-body kn-page kn-inbox">
        <p className="kn-off">定时任务功能未开启。</p>
        {remindersSection}
      </div>
    );
  }

  const who = agentId && agentName ? agentName : 'Conveyor';

  return (
    <div className="stream-body kn-page kn-inbox">
      {error && (
        <ErrorNote
          error={error}
          onRetry={() => { setError(null); void fetchInbox(); void fetchRoutines(); void fetchReminders(); }}
          onDismiss={() => setError(null)}
        />
      )}
      {notice && (
        <div className="kn-notice" role="status">
          <span>{notice.text}</span>
          {notice.showInbox && (
            <button type="button" className="kn-link" onClick={() => inboxRef.current?.scrollIntoView({ behavior: 'smooth', block: 'start' })}>
              查看收件箱
            </button>
          )}
          <button type="button" className="kn-notice-close" aria-label="关闭提示" onClick={() => setNotice(null)}>×</button>
        </div>
      )}

      <section className="kn-section" aria-labelledby="kn-inbox-title" ref={inboxRef}>
        <header className="kn-section-head">
          <div>
            {/* The page header already says 收件箱; this section is its list of results. */}
            <h3 id="kn-inbox-title">
              运行结果{unreadCount > 0 && <span className="kn-count kn-count-accent">{unreadCount} 条未读</span>}
            </h3>
            <p className="kn-section-sub">定时任务每次运行的结果都在这里。</p>
          </div>
          {unreadCount > 0 && (
            <button type="button" className="kn-btn" onClick={() => void handleMarkAllRead()}>
              全部标为已读
            </button>
          )}
        </header>

        {!loaded.inbox ? (
          !error && <p className="kn-loading">加载中…</p>
        ) : items.length === 0 ? (
          <div className="kn-empty">
            <p className="kn-empty-title">收件箱是空的。</p>
            <p>{routinesList.length ? '定时任务运行后，结果会出现在这里；也可以点下面的“立即运行”马上试一次。' : '还没有运行结果。先在下面新建一个定时任务吧。'}</p>
          </div>
        ) : (
          <ul className="kn-inbox-list" aria-label="收件箱">
            {items.map((item) => (
              <InboxItemCard
                key={item.id}
                item={item}
                approvalsInProgress={approvalsInProgress}
                expanded={expanded}
                setExpanded={setExpanded}
                handleMarkRead={handleMarkRead}
                handleApprovalDecision={handleApprovalDecision}
              />
            ))}
          </ul>
        )}
      </section>

      {remindersSection}

      <section className="kn-section" aria-labelledby="kn-routines-title">
        <header className="kn-section-head">
          <div>
            <h3 id="kn-routines-title">
              定时任务{routinesList.length > 0 && <span className="kn-count">{routinesList.length}</span>}
            </h3>
            <p className="kn-section-sub">
              {agentId && agentName
                ? `新建的定时任务由 ${agentName} 执行，结果放进收件箱，也会发到和 ${agentName} 的对话里。`
                : '到点后自动执行，结果放进收件箱。'}
            </p>
          </div>
          {!formOpen && (
            <button type="button" ref={newRoutineRef} className="kn-btn kn-btn-primary" onClick={() => { resetForm(); setFormOpen(true); }}>
              ＋ 新建定时任务
            </button>
          )}
        </header>

        {createdHookInfo && (
          <HookSecretCard
            key={createdHookInfo.secret}
            createdHookInfo={createdHookInfo}
            setCreatedHookInfo={setCreatedHookInfo}
          />
        )}

        {formOpen && (
          <RoutineForm
            who={who}
            setFormOpen={setFormOpen}
            name={name}
            setName={setName}
            schedule={schedule}
            setSchedule={setSchedule}
            prompt={prompt}
            setPrompt={setPrompt}
            deliverTg={deliverTg}
            setDeliverTg={setDeliverTg}
            deliverFs={deliverFs}
            setDeliverFs={setDeliverFs}
            formBusy={formBusy}
            formError={formError}
            setFormError={setFormError}
            nameError={nameError}
            setNameError={setNameError}
            promptError={promptError}
            setPromptError={setPromptError}
            channels={channels}
            nameRef={nameRef}
            promptRef={promptRef}
            cronRef={cronRef}
            handleCreateRoutine={handleCreateRoutine}
            activePreset={activePreset}
            clockEditable={clockEditable}
            reading={reading}
            applyPreset={applyPreset}
            clockHour={clockHour}
            clockMinute={clockMinute}
            minuteOptions={minuteOptions}
            changeClock={changeClock}
          />
        )}

        {!loaded.routines ? (
          !error && <p className="kn-loading">加载中…</p>
        ) : routinesList.length === 0 ? (
          !formOpen && (
            <div className="kn-empty">
              <p className="kn-empty-title">还没有定时任务。</p>
              <p>例如：每天早上 9 点总结新邮件，或每周一列出本周要做的事。</p>
            </div>
          )
        ) : (
          <ul className="kn-routine-list" aria-label="定时任务列表">
            {routinesList.map((r) => (
              <RoutineCard
                key={r.id}
                r={r}
                agentId={agentId}
                agentName={agentName}
                webhooksEnabled={webhooksEnabled}
                routineBusy={routineBusy}
                confirmDeleteId={confirmDeleteId}
                setConfirmDeleteId={setConfirmDeleteId}
                hookBusyId={hookBusyId}
                confirmHookAction={confirmHookAction}
                setConfirmHookAction={setConfirmHookAction}
                handleDeleteRoutine={handleDeleteRoutine}
                handleRunNow={handleRunNow}
                handleToggleRoutine={handleToggleRoutine}
                handleCreateOrRotateHook={handleCreateOrRotateHook}
                handleDeleteHook={handleDeleteHook}
              />
            ))}
          </ul>
        )}
      </section>
    </div>
  );
}
