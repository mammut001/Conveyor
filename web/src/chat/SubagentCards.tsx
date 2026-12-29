import type { SubagentProgress } from './types';

export function SubagentCardGroup({ tasks, live }: { tasks: SubagentProgress[]; live?: boolean }) {
  if (!tasks || tasks.length === 0) return null;

  const okCount = tasks.filter(t => t.status === 'ok').length;
  const timeoutCount = tasks.filter(t => t.status === 'timeout').length;
  const errorCount = tasks.filter(t => t.status === 'error').length;
  const runningCount = tasks.filter(t => t.status === 'running' || t.status === 'queued').length;

  const summaryParts: string[] = [];
  summaryParts.push(`${tasks.length} 个子任务`);
  if (okCount > 0) summaryParts.push(`${okCount} 个已完成`);
  if (timeoutCount > 0) summaryParts.push(`${timeoutCount} 个超时`);
  if (errorCount > 0) summaryParts.push(`${errorCount} 个出错`);
  if (runningCount > 0) summaryParts.push(`${runningCount} 个运行中`);
  const summaryText = summaryParts.join(' · ');

  const content = (
    <div className="subagent-card-group">
      {live && (
        <div className="subagent-group-header">
          <span className="subagent-spinner" aria-hidden="true">🧩</span>
          <span>子任务进行中（{tasks.length - runningCount}/{tasks.length}）</span>
        </div>
      )}
      {tasks.map(task => {
        let chip = null;
        if (task.status === 'queued') {
          chip = <span className="subagent-chip chip-running">排队中</span>;
        } else if (task.status === 'running') {
          chip = <span className="subagent-chip chip-running"><span className="subagent-spinner" aria-hidden="true">⟳</span> 运行中</span>;
        } else if (task.status === 'ok') {
          chip = <span className="subagent-chip chip-ok">已完成</span>;
        } else if (task.status === 'timeout') {
          chip = <span className="subagent-chip chip-timeout">超时</span>;
        } else {
          chip = <span className="subagent-chip chip-error">出错</span>;
        }

        return (
          <div key={`${task.call_id}-${task.index}`} className="subagent-row">
            <div className="subagent-row-main">
              {chip}
              <span className="subagent-title" title={task.title}>{task.title}</span>
            </div>
            <div className="subagent-row-meta">
              <span>{task.elapsed.toFixed(1)} 秒</span>
              {task.tools && task.tools.length > 0 && (
                <span className="subagent-tools" title={task.tools.join(', ')}>
                  <code>{task.tools.join(', ')}</code>
                </span>
              )}
            </div>
          </div>
        );
      })}
    </div>
  );

  if (live) {
    return content;
  }

  return (
    <details className="subagent-summary-details">
      <summary className="subagent-summary-summary">
        <span aria-hidden="true">🧩</span>
        <span>{summaryText}</span>
      </summary>
      {content}
    </details>
  );
}
