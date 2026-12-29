import { Fragment } from 'react'
import { ChangedFileList } from '../components/TaskParts'
import { formatShortTime, shortSha } from './format'
import {
  ROLE_META,
  SUP_ROLE_SHORT_LABELS,
  supExecutionSwitchNotes,
  supExecutorLabel,
  supIsQuotaFailure,
  supResolvedRoleExecutorLabel,
  supStateLabel,
  supTaskRoleExecutors,
} from './labels'
import { normalizeChangedFiles, onlyObjects } from './taskState'
import type {
  SupervisorExecution,
  SupervisorRoleKey,
  SupervisorTask,
  SupervisorTaskDetail,
} from './types'

// Always-visible summary under the task progress: which worker ran each role (latest attempt wins)
// plus any executor switch notes. The full execution list stays in 技术细节.
export function SupervisorTaskExecutors({
  executions,
  roles,
}: {
  executions: SupervisorExecution[]
  roles?: SupervisorTask['metadata'] extends { roles?: infer R } ? R : unknown
}) {
  const rows = onlyObjects(executions)
  if (rows.length === 0) return null
  const configuredByRole = supTaskRoleExecutors(roles)
  const latestByRole = new Map<SupervisorRoleKey, SupervisorExecution>()
  for (const ex of rows) {
    const key = ROLE_META.find(m => m.key === ex.role)?.key
    if (key) latestByRole.set(key, ex)
  }
  const roleParts = ROLE_META.filter(m => latestByRole.has(m.key))
  const switchNotes = [...supExecutionSwitchNotes(rows).values()]
  if (roleParts.length === 0 && switchNotes.length === 0) return null
  return (
    <div className="sup-task-executors" aria-label="各角色执行者">
      {roleParts.length > 0 && (
        <p className="sup-task-executors-line">
          {roleParts.map((m, idx) => (
            <Fragment key={m.key}>
              {idx > 0 && <span aria-hidden="true"> · </span>}
              <span>
                {SUP_ROLE_SHORT_LABELS[m.key]}：
                {supResolvedRoleExecutorLabel(
                  configuredByRole[m.key],
                  latestByRole.get(m.key)?.executor,
                )}
              </span>
            </Fragment>
          ))}
        </p>
      )}
      {switchNotes.map((note, idx) => (
        <p key={idx} className="sup-task-switch-note" role="note">{note}</p>
      ))}
    </div>
  )
}

export function SupervisorTechnicalDetails({
  task,
  taskDetail,
}: {
  task: SupervisorTask | null
  taskDetail: SupervisorTaskDetail | null
}) {
  const changedFiles = normalizeChangedFiles(taskDetail?.metadata?.changed_files ?? task?.metadata?.changed_files)
  const rawSummary = (taskDetail?.summary || task?.metadata?.result_summary || '').trim()
  const handoffs = onlyObjects(taskDetail?.handoffs)
  const executions = onlyObjects(taskDetail?.executions)
  const switchNotes = supExecutionSwitchNotes(executions)
  const countLabel = [
    changedFiles.length ? `${changedFiles.length} 个改动文件` : '',
    handoffs.length ? `${handoffs.length} 次角色交接` : '',
    executions.length ? `${executions.length} 条执行记录` : '',
  ].filter(Boolean).join(' · ') || '默认收起'

  return (
    <details className="sup-tech-details">
      <summary className="sup-tech-summary">
        <span>技术细节（可选查看：原始摘要、改动文件、交接记录与执行输出）</span>
        <span className="sup-tech-meta">{countLabel}</span>
      </summary>
      <div className="sup-tech-body">
        {task ? (
          <div className="sup-tech-kv-row">
            {task.branch && <span>分支：<code>{task.branch}</code></span>}
            {task.base_sha && <span>基准提交：<code>{shortSha(task.base_sha)}</code></span>}
            {task.current_sha && <span>当前提交：<code>{shortSha(task.current_sha)}</code></span>}
          </div>
        ) : null}

        {rawSummary && (
          <div className="sup-tech-block">
            <h4>原始摘要</h4>
            <pre className="sup-exec-output">{rawSummary}</pre>
          </div>
        )}

        <div className="sup-tech-block">
          <h4>改动文件</h4>
          {changedFiles.length > 0 ? (
            <ChangedFileList files={changedFiles} />
          ) : (
            <p className="sup-muted-note">暂无已记录的改动文件。</p>
          )}
        </div>

        {handoffs.length > 0 && (
          <div className="sup-tech-block">
            <h4>角色交接记录</h4>
            <ul className="sup-handoff-list">
              {handoffs.map((h, idx) => (
                <li key={h.id ?? idx} className="sup-handoff-item">
                  <strong>{h.from_role || '上一阶段'} → {h.to_role || h.stage || '下一阶段'}</strong>
                  {h.created_at && <time>{formatShortTime(h.created_at)}</time>}
                  {h.summary && <p>{h.summary}</p>}
                </li>
              ))}
            </ul>
          </div>
        )}

        {executions.length > 0 && (
          <div className="sup-tech-block">
            <h4>执行与终端输出</h4>
            <div className="sup-execution-list">
              {executions.map((ex, idx) => {
                const switchNote = switchNotes.get(idx)
                const roleLabel = ROLE_META.find(m => m.key === ex.role)?.label || ex.role || ex.stage || '执行'
                return (
                  <Fragment key={ex.id ?? idx}>
                    {switchNote && (
                      <p className="sup-exec-switch-note" role="note">
                        <time>{formatShortTime(ex.started_at)}</time>
                        {switchNote}
                      </p>
                    )}
                    <details className="sup-execution-item">
                      <summary>
                        <strong>{roleLabel}</strong>
                        {ex.executor && <span> · {supExecutorLabel(ex.executor)}{ex.model ? ` (${ex.model})` : ''}</span>}
                        {ex.status && <span className="sup-exec-status"> · {supStateLabel(ex.status)}</span>}
                      </summary>
                      {ex.error && (
                        <>
                          <p className="sup-inline-error">
                            {supIsQuotaFailure(ex.error) ? '额度用完，本次执行未完成' : '本次执行失败'}
                          </p>
                          <details className="sup-exec-raw-error">
                            <summary>技术详情</summary>
                            <pre>{ex.error}</pre>
                          </details>
                        </>
                      )}
                      {ex.output ? <pre className="sup-exec-output">{ex.output}</pre> : <p className="sup-muted-note">无标准输出内容。</p>}
                    </details>
                  </Fragment>
                )
              })}
            </div>
          </div>
        )}
      </div>
    </details>
  )
}
