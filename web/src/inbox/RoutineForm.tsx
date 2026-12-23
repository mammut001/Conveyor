import type { Dispatch, FormEvent, RefObject, SetStateAction } from 'react';
import { ErrorNote, SCHEDULE_PRESETS } from '../ux/knowledgeKit';
import type { FriendlyError } from '../ux/knowledgeKit';
import { HOURS, pad2 } from './format';

export type RoutineFormProps = {
  who: string;
  setFormOpen: Dispatch<SetStateAction<boolean>>;
  name: string;
  setName: Dispatch<SetStateAction<string>>;
  schedule: string;
  setSchedule: Dispatch<SetStateAction<string>>;
  prompt: string;
  setPrompt: Dispatch<SetStateAction<string>>;
  deliverTg: boolean;
  setDeliverTg: Dispatch<SetStateAction<boolean>>;
  deliverFs: boolean;
  setDeliverFs: Dispatch<SetStateAction<boolean>>;
  formBusy: boolean;
  formError: FriendlyError | null;
  setFormError: Dispatch<SetStateAction<FriendlyError | null>>;
  nameError: string;
  setNameError: Dispatch<SetStateAction<string>>;
  promptError: string;
  setPromptError: Dispatch<SetStateAction<string>>;
  channels: { telegram?: boolean; feishu?: boolean } | null;
  nameRef: RefObject<HTMLInputElement | null>;
  promptRef: RefObject<HTMLTextAreaElement | null>;
  cronRef: RefObject<HTMLInputElement | null>;
  handleCreateRoutine: (e: FormEvent) => Promise<void>;
  activePreset: string | null;
  clockEditable: boolean;
  reading: { text: string; bad?: boolean };
  applyPreset: (id: string) => void;
  clockHour: number;
  clockMinute: number;
  minuteOptions: number[];
  changeClock: (value: string) => void;
};

export function RoutineForm({
  who,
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
  handleCreateRoutine,
  activePreset,
  clockEditable,
  reading,
  applyPreset,
  clockHour,
  clockMinute,
  minuteOptions,
  changeClock,
}: RoutineFormProps) {
  return (
    <form
      className="kn-card kn-routine-form"
      onSubmit={handleCreateRoutine}
      noValidate
      onKeyDown={(e) => {
        if (e.key === 'Escape' && !formBusy && !e.nativeEvent.isComposing) {
          setFormOpen(false);
          setFormError(null);
          setNameError('');
          setPromptError('');
        }
      }}
      aria-label="新建定时任务"
    >
      <div className="kn-form-head">
        <h4>新建定时任务</h4>
        <p>由 {who} 按你写的内容执行，不会自动改代码或执行命令。</p>
      </div>

      <div className="kn-field">
        <label htmlFor="kn-routine-name">名称</label>
        <input
          id="kn-routine-name"
          ref={nameRef}
          className="kn-input"
          type="text"
          placeholder="例如：每日邮件摘要"
          value={name}
          maxLength={80}
          onChange={(e) => {
            setName(e.target.value);
            if (nameError) setNameError('');
          }}
          aria-invalid={nameError ? true : undefined}
          aria-describedby={nameError ? 'kn-routine-name-error' : undefined}
        />
        {nameError && <p id="kn-routine-name-error" className="kn-field-error">{nameError}</p>}
      </div>

      <div className="kn-field">
        <label htmlFor="kn-routine-task">要做的事</label>
        <textarea
          id="kn-routine-task"
          ref={promptRef}
          className="kn-input"
          placeholder="像平时交代事情一样写，例如：看看我今天新收到的邮件，挑出需要回复的，用几句话总结给我。"
          value={prompt}
          maxLength={2000}
          onChange={(e) => {
            setPrompt(e.target.value);
            if (promptError) setPromptError('');
          }}
          rows={3}
          aria-invalid={promptError ? true : undefined}
          aria-describedby={promptError ? 'kn-routine-task-error' : undefined}
        />
        {promptError && <p id="kn-routine-task-error" className="kn-field-error">{promptError}</p>}
        <small className="kn-hint">{prompt.length} / 2000</small>
      </div>

      <fieldset className="kn-field">
        <legend>什么时候运行</legend>
        <div className="kn-chips" role="group" aria-label="常用时间">
          {SCHEDULE_PRESETS.map((preset) => (
            <button
              key={preset.id}
              type="button"
              className="kn-chip-btn"
              aria-pressed={activePreset === preset.id}
              onClick={() => applyPreset(preset.id)}
            >
              {preset.label}
            </button>
          ))}
        </div>
        <div className="kn-schedule-row">
          <div className="kn-inline-field">
            <span id="kn-routine-time-label">时间</span>
            <div className="kn-time" role="group" aria-labelledby="kn-routine-time-label" title={clockEditable ? undefined : '这个运行频率不需要选时间'}>
              <select
                className="kn-input"
                aria-label="小时"
                value={clockHour}
                disabled={!clockEditable}
                onChange={(e) => changeClock(`${pad2(Number(e.target.value))}:${pad2(clockMinute)}`)}
              >
                {HOURS.map((hour) => <option key={hour} value={hour}>{pad2(hour)}</option>)}
              </select>
              <span aria-hidden="true">:</span>
              <select
                className="kn-input"
                aria-label="分钟"
                value={clockMinute}
                disabled={!clockEditable}
                onChange={(e) => changeClock(`${pad2(clockHour)}:${pad2(Number(e.target.value))}`)}
              >
                {minuteOptions.map((minute) => <option key={minute} value={minute}>{pad2(minute)}</option>)}
              </select>
            </div>
          </div>
          <label className="kn-inline-field kn-cron-field">
            <span>cron 表达式（高级）</span>
            <input
              ref={cronRef}
              className="kn-input kn-mono"
              type="text"
              value={schedule}
              placeholder="0 9 * * *"
              spellCheck={false}
              autoCapitalize="off"
              autoCorrect="off"
              onChange={(e) => { setSchedule(e.target.value); if (formError) setFormError(null); }}
              aria-describedby="kn-cron-reading"
            />
          </label>
        </div>
        <p id="kn-cron-reading" className={`kn-cron-reading${reading.bad ? ' is-bad' : ''}`}>{reading.text}</p>
      </fieldset>

      <fieldset className="kn-field">
        <legend>结果发送到</legend>
        <div className="kn-checks">
          <label><input type="checkbox" checked disabled /> 收件箱（总是）</label>
          <label>
            <input type="checkbox" checked={deliverTg} disabled={channels?.telegram === false} onChange={(e) => setDeliverTg(e.target.checked)} />
            {' '}Telegram{channels?.telegram === false ? '（未连接）' : ''}
          </label>
          <label>
            <input type="checkbox" checked={deliverFs} disabled={channels?.feishu === false} onChange={(e) => setDeliverFs(e.target.checked)} />
            {' '}飞书{channels?.feishu === false ? '（未连接）' : ''}
          </label>
        </div>
      </fieldset>

      {formError && <ErrorNote error={formError} className="kn-error-inline" />}
      <div className="kn-form-actions">
        <button type="submit" disabled={formBusy} className="kn-btn kn-btn-primary">
          {formBusy ? '创建中…' : '创建定时任务'}
        </button>
        <button type="button" className="kn-btn" onClick={() => { setFormOpen(false); setFormError(null); setNameError(''); setPromptError(''); }}>
          取消
        </button>
      </div>
    </form>
  );
}
