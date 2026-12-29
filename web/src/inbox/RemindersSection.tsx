import type { Dispatch, FormEvent, SetStateAction } from 'react';
import { channelLabel, formatDateTime, formatUpcoming } from '../ux/knowledgeKit';
import type { Reminder } from './types';

export type RemindersSectionProps = {
  reminders: Reminder[];
  remindersLoaded: boolean;
  newReminderText: string;
  setNewReminderText: Dispatch<SetStateAction<string>>;
  creatingReminder: boolean;
  createReminderError: string;
  setCreateReminderError: Dispatch<SetStateAction<string>>;
  createReminderStatus: string;
  setCreateReminderStatus: Dispatch<SetStateAction<string>>;
  confirmCancelReminderId: number | null;
  setConfirmCancelReminderId: Dispatch<SetStateAction<number | null>>;
  reminderBusyId: number | null;
  reminderErrors: Record<number, string>;
  setReminderErrors: Dispatch<SetStateAction<Record<number, string>>>;
  handleCreateReminder: (e: FormEvent) => Promise<void>;
  handleCancelReminder: (rem: Reminder) => Promise<void>;
};

export function RemindersSection({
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
  handleCreateReminder,
  handleCancelReminder,
}: RemindersSectionProps) {
  if (!remindersLoaded) return null;
  return (
    <section className="kn-section" aria-labelledby="kn-reminders-title">
      <header className="kn-section-head">
        <div>
          <h3 id="kn-reminders-title">
            提醒{reminders.length > 0 && <span className="kn-count">{reminders.length}</span>}
          </h3>
          <p className="kn-section-sub">在这里或在对话里说“提醒我……”都能添加，到点会发到 Telegram。</p>
        </div>
      </header>

      <form className="kn-field" onSubmit={(e) => void handleCreateReminder(e)} noValidate>
        <div className="kn-session-search-form">
          <input
            type="text"
            className="kn-input"
            aria-label="新建提醒"
            placeholder="例如：明天早上8点 开会 / 下周一上午10点 交报告"
            value={newReminderText}
            maxLength={500}
            disabled={creatingReminder}
            onChange={(e) => {
              setNewReminderText(e.target.value);
              if (createReminderError) setCreateReminderError('');
              if (createReminderStatus) setCreateReminderStatus('');
            }}
          />
          <button
            type="submit"
            className="kn-btn kn-btn-primary"
            disabled={!newReminderText.trim() || creatingReminder}
          >
            {creatingReminder ? '添加中…' : '添加'}
          </button>
        </div>
        {createReminderError && <p className="kn-field-error" role="alert">{createReminderError}</p>}
        {createReminderStatus && <p className="kn-saved" role="status">{createReminderStatus}</p>}
      </form>

      {reminders.length === 0 ? (
        <div className="kn-empty">
          <p className="kn-empty-title">还没有提醒。</p>
        </div>
      ) : (
        <ul className="kn-routine-list" aria-label="提醒列表">
          {reminders.map((rem) => {
            const busy = reminderBusyId === rem.id;
            const rowError = reminderErrors[rem.id];
            return (
              <li key={rem.id} className="kn-card kn-routine">
                <div className="kn-routine-main">
                  <div className="kn-routine-title">
                    <strong>{rem.text}</strong>
                  </div>
                  <p className="kn-routine-when">
                    <span className="kn-routine-schedule">
                      <time dateTime={rem.due_at} title={formatDateTime(rem.due_at)}>
                        {formatUpcoming(rem.due_at) || rem.due_at}
                      </time>
                    </span>
                    {rem.channel ? <span>发到 {channelLabel(rem.channel)}</span> : null}
                  </p>
                  {rowError && <p className="kn-field-error" role="alert">{rowError}</p>}
                </div>

                <div className="kn-routine-actions">
                  {confirmCancelReminderId === rem.id ? (
                    <div className="kn-confirm" role="group" aria-label="确认取消">
                      <span className="kn-confirm-text">确定取消？</span>
                      <div className="kn-row-actions">
                        <button
                          type="button"
                          className="kn-btn kn-btn-small kn-btn-danger"
                          disabled={busy}
                          onClick={() => void handleCancelReminder(rem)}
                        >
                          {busy ? '取消中…' : '取消提醒'}
                        </button>
                        <button
                          type="button"
                          className="kn-btn kn-btn-small"
                          disabled={busy}
                          onClick={() => setConfirmCancelReminderId(null)}
                        >
                          不了
                        </button>
                      </div>
                    </div>
                  ) : (
                    <div className="kn-row-actions">
                      <button
                        type="button"
                        className="kn-btn kn-btn-small kn-btn-danger-text"
                        disabled={busy}
                        onClick={() => {
                          setReminderErrors((prev) => {
                            if (!(rem.id in prev)) return prev;
                            const next = { ...prev };
                            delete next[rem.id];
                            return next;
                          });
                          setConfirmCancelReminderId(rem.id);
                        }}
                      >
                        取消
                      </button>
                    </div>
                  )}
                </div>
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}
