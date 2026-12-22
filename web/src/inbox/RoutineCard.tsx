import type { Dispatch, SetStateAction } from 'react';
import { channelLabel, formatDateTime, formatUpcoming, formatWhen, scheduleLabel } from '../ux/knowledgeKit';
import { statusOf } from './format';
import type { ConfirmHookAction, Routine } from './types';

export type RoutineCardProps = {
  r: Routine;
  agentId?: string;
  agentName?: string;
  webhooksEnabled?: boolean;
  routineBusy: { id: number; action: 'run' | 'toggle' | 'delete' } | null;
  confirmDeleteId: number | null;
  setConfirmDeleteId: Dispatch<SetStateAction<number | null>>;
  hookBusyId: number | null;
  confirmHookAction: ConfirmHookAction | null;
  setConfirmHookAction: Dispatch<SetStateAction<ConfirmHookAction | null>>;
  handleDeleteRoutine: (r: Routine) => Promise<void>;
  handleRunNow: (r: Routine) => Promise<void>;
  handleToggleRoutine: (r: Routine) => Promise<void>;
  handleCreateOrRotateHook: (routine: Routine, action: 'create' | 'rotate') => Promise<void>;
  handleDeleteHook: (routineId: number) => Promise<void>;
};

export function RoutineCard({
  r,
  agentId,
  agentName,
  webhooksEnabled,
  routineBusy,
  confirmDeleteId,
  setConfirmDeleteId,
  hookBusyId,
  confirmHookAction,
  setConfirmHookAction,
  handleDeleteRoutine,
  handleRunNow,
  handleToggleRoutine,
  handleCreateOrRotateHook,
  handleDeleteHook,
}: RoutineCardProps) {
  const cron = r.schedule_cron || r.schedule;
  const failures = r.consecutive_failures || 0;
  const autoPaused = !r.enabled && failures >= 3;
  const last = r.last_run_status ? statusOf(r.last_run_status) : null;
  const extra = (r.deliver || []).filter((c) => c !== 'web').map(channelLabel);
  const busy = routineBusy?.id === r.id ? routineBusy.action : null;
  return (
    <li className={`kn-card kn-routine${r.enabled ? '' : ' is-paused'}`}>
      <div className="kn-routine-main">
        <div className="kn-routine-title">
          <span className={`kn-dot ${r.enabled ? 'is-on' : 'is-off'}`} aria-hidden="true" />
          <strong>{r.name}</strong>
          {!r.enabled && <span className="kn-tag kn-tag-muted">{autoPaused ? '连续失败，已自动暂停' : '已暂停'}</span>}
          {agentId && agentName && r.agent_id === agentId && <span className="kn-tag">属于 {agentName}</span>}
        </div>
        <p className="kn-routine-when">
          <span className="kn-routine-schedule" title={`cron：${cron}`}>{scheduleLabel(cron)}</span>
          {r.enabled && r.next_run_at && <span>下次 {formatUpcoming(r.next_run_at)}</span>}
        </p>
        {r.prompt && <p className="kn-routine-prompt" title={r.prompt}>{r.prompt}</p>}
        <p className="kn-routine-last">
          {r.last_run_at ? (
            <span>
              上次 <time dateTime={r.last_run_at} title={formatDateTime(r.last_run_at)}>{formatWhen(r.last_run_at)}</time>
              {last && <> · <span className={`kn-tone-${last.tone}`}>{last.label}</span></>}
            </span>
          ) : (
            <span>还没有运行过</span>
          )}
          {failures > 0 && <span className="kn-tone-danger">连续失败 {failures} 次</span>}
          {extra.length > 0 && <span>同时发到 {extra.join('、')}</span>}
          {webhooksEnabled && r.hook && (
            <span>
              Webhook 已触发 {r.hook.fire_count} 次
              {r.hook.last_fired_at ? ` · 上次 ${formatWhen(r.hook.last_fired_at)}` : ''}
            </span>
          )}
        </p>
      </div>

      <div className="kn-routine-actions">
        {confirmDeleteId === r.id ? (
          <div className="kn-confirm" role="group" aria-label="确认删除">
            <span className="kn-confirm-text">删除后不再运行，没处理的批准也会作废。</span>
            <div className="kn-row-actions">
              <button type="button" className="kn-btn kn-btn-danger" disabled={busy === 'delete'} onClick={() => void handleDeleteRoutine(r)}>
                {busy === 'delete' ? '删除中…' : '确定删除'}
              </button>
              <button type="button" className="kn-btn" disabled={busy === 'delete'} onClick={() => setConfirmDeleteId(null)}>
                取消
              </button>
            </div>
          </div>
        ) : (
          <div className="kn-row-actions">
            <button
              type="button"
              className="kn-btn"
              disabled={Boolean(busy)}
              onClick={() => void handleRunNow(r)}
              title="现在就运行一次，不影响原来的时间安排"
            >
              {busy === 'run' ? '运行中…' : '立即运行'}
            </button>
            <button type="button" className="kn-btn" disabled={Boolean(busy)} onClick={() => void handleToggleRoutine(r)}>
              {busy === 'toggle' ? '处理中…' : r.enabled ? '暂停' : '恢复'}
            </button>

            {webhooksEnabled && (
              <>
                {!r.hook ? (
                  <button
                    type="button"
                    className="kn-btn"
                    disabled={hookBusyId === r.id}
                    onClick={() => void handleCreateOrRotateHook(r, 'create')}
                  >
                    {hookBusyId === r.id ? '创建中…' : '创建 Webhook'}
                  </button>
                ) : confirmHookAction?.routineId === r.id ? (
                  <span className="kn-confirm-inline">
                    <span className="kn-confirm-text">
                      {confirmHookAction.action === 'rotate' ? '旧密钥会立即失效' : '移除后外部系统无法再触发'}
                    </span>
                    <button
                      type="button"
                      className="kn-btn kn-btn-danger"
                      disabled={hookBusyId === r.id}
                      onClick={() => void (confirmHookAction.action === 'rotate' ? handleCreateOrRotateHook(r, 'rotate') : handleDeleteHook(r.id))}
                    >
                      {hookBusyId === r.id
                        ? (confirmHookAction.action === 'rotate' ? '更换中…' : '移除中…')
                        : (confirmHookAction.action === 'rotate' ? '确定更换' : '确定移除')}
                    </button>
                    <button type="button" className="kn-btn" disabled={hookBusyId === r.id} onClick={() => setConfirmHookAction(null)}>
                      取消
                    </button>
                  </span>
                ) : (
                  <>
                    <button type="button" className="kn-btn" disabled={hookBusyId === r.id} onClick={() => setConfirmHookAction({ routineId: r.id, action: 'rotate' })}>
                      更换密钥
                    </button>
                    <button type="button" className="kn-btn kn-btn-danger-text" disabled={hookBusyId === r.id} onClick={() => setConfirmHookAction({ routineId: r.id, action: 'delete' })}>
                      移除 Webhook
                    </button>
                  </>
                )}
              </>
            )}

            <button
              type="button"
              className="kn-btn kn-btn-danger-text"
              disabled={Boolean(busy)}
              aria-label={`删除定时任务：${r.name}`}
              onClick={() => setConfirmDeleteId(r.id)}
            >
              删除
            </button>
          </div>
        )}
      </div>
    </li>
  );
}
