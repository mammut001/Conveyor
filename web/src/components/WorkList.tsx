import { useEffect, useMemo, useState, type ReactNode } from 'react'
import './workList.css'
import { createConditionalReader } from '../http/conditionalGet'
import { RequestError } from '../http/request'
import {
  defaultWorkKey, groupWorkRows, hasDistinctNext, rowsFromGoals, rowsFromJobs, rowsFromTasks, rowsFromWorkflows,
  splitWorkRows, type WorkGroup, type WorkRow,
} from '../work/rows'

type Problem = { text: string; detail?: string }

function pickList(data: unknown, keys: string[]): unknown[] {
  if (!data || typeof data !== 'object') return []
  for (const key of keys) {
    const list = (data as Record<string, unknown>)[key]
    if (Array.isArray(list)) return list
  }
  return []
}

function problemFrom(failed: { label: string; raw: string }[]): Problem | null {
  if (!failed.length) return null
  const text = failed.length === 1
    ? `${failed[0].label}没加载出来，其他的还在。`
    : '有几项没加载出来，其他的还在。'
  const detail = failed.map(item => item.raw.trim()).filter(Boolean).join('\n')
  return { text, detail: detail || undefined }
}

/** The list sits above the existing detail. Other pages stay direct children of the stream column. */
export function WorkFrame({ active, list, children }: { active: boolean; list?: ReactNode; children: ReactNode }) {
  if (!active) return <>{children}</>
  return (
    <div className="work-page">
      {list}
      {children}
    </div>
  )
}

export function WorkList({
  token, view, supervisor, workflows, selectedSessionId, onOpenGoal, onOpenTask, onOpenJob, onOpenWorkflow, onBackToChat,
}: {
  token: string
  view: string
  supervisor: boolean
  workflows: boolean
  selectedSessionId?: string
  onOpenGoal: (row: WorkRow) => void
  onOpenTask: (row: WorkRow) => void
  onOpenJob: (row: WorkRow) => void
  onOpenWorkflow: (row: WorkRow) => void
  onBackToChat: (sessionId: string) => void
}) {
  const [goals, setGoals] = useState<unknown[]>([])
  const [tasks, setTasks] = useState<unknown[]>([])
  const [repos, setRepos] = useState<unknown[]>([])
  const [jobs, setJobs] = useState<unknown[]>([])
  const [sessions, setSessions] = useState<unknown[]>([])
  const [flows, setFlows] = useState<unknown[]>([])
  const [loaded, setLoaded] = useState(false)
  const [problem, setProblem] = useState<Problem | null>(null)
  const [now, setNow] = useState(() => Date.now())

  useEffect(() => {
    const reader = createConditionalReader()
    let cancelled = false
    let inFlight = false
    const refresh = async () => {
      if (inFlight) return
      inFlight = true
      const failed: { label: string; raw: string }[] = []
      const load = async (label: string, path: string, keys: string[]): Promise<unknown[] | null> => {
        try {
          return await reader.read(token, path, data => pickList(data, keys))
        } catch (err) {
          // 404 and 409 mean this source is off. Anything else that is not OK is a failure.
          if (err instanceof RequestError && (err.status === 404 || err.status === 409)) return []
          failed.push({ label, raw: err instanceof Error ? err.message : '请求失败' })
          return null
        }
      }
      try {
        const [nextGoals, nextTasks, nextRepos, nextJobs, nextSessions, nextFlows] = await Promise.all([
          supervisor ? load('目标', '/api/supervisor/goals', ['goals']) : Promise.resolve([]),
          supervisor ? load('任务', '/api/supervisor/tasks', ['tasks']) : Promise.resolve([]),
          supervisor ? load('仓库', '/api/supervisor/repositories', ['repositories']) : Promise.resolve([]),
          load('改代码', '/api/jobs', ['jobs']),
          load('会话', '/api/sessions', ['sessions']),
          workflows ? load('工作流', '/api/workflows', ['items', 'workflows']) : Promise.resolve([]),
        ])
        if (cancelled) return
        if (nextGoals !== null) setGoals(nextGoals)
        if (nextTasks !== null) setTasks(nextTasks)
        if (nextRepos !== null) setRepos(nextRepos)
        if (nextJobs !== null) setJobs(nextJobs)
        if (nextSessions !== null) setSessions(nextSessions)
        if (nextFlows !== null) setFlows(nextFlows)
        setProblem(problemFrom(failed))
        setNow(Date.now())
        if (!failed.length) setLoaded(true)
      } finally {
        inFlight = false
      }
    }
    void refresh()
    // The list shows live goal/task/job states. Keep it fresh while visible; stop in the background.
    const timer = window.setInterval(() => {
      if (document.visibilityState === 'visible') void refresh()
    }, 5000)
    const onVisibility = () => { if (document.visibilityState === 'visible') void refresh() }
    document.addEventListener('visibilitychange', onVisibility)
    return () => {
      cancelled = true
      window.clearInterval(timer)
      document.removeEventListener('visibilitychange', onVisibility)
    }
  }, [token, supervisor, workflows])

  const names = useMemo(() => {
    const map = new Map<string, string>()
    for (const item of repos) {
      if (!item || typeof item !== 'object') continue
      const row = item as { id?: unknown; name?: unknown }
      const id = typeof row.id === 'string' ? row.id : ''
      const name = typeof row.name === 'string' ? row.name.trim() : ''
      if (id && name) map.set(id, name)
    }
    return map
  }, [repos])

  const { currentGroups, oldGroups, currentRows, oldRows } = useMemo(() => {
    const split = splitWorkRows([
      ...rowsFromGoals(goals, names),
      ...rowsFromTasks(tasks, names),
      ...rowsFromJobs(jobs, sessions, names),
      ...rowsFromWorkflows(flows),
    ], now)
    const currentGroups = groupWorkRows(split.current)
    const oldGroups = groupWorkRows(split.old)
    return {
      currentGroups,
      oldGroups,
      currentRows: currentGroups.flatMap(group => group.rows),
      oldRows: oldGroups.flatMap(group => group.rows),
    }
  }, [goals, tasks, jobs, sessions, flows, names, now])

  const rows = [...currentRows, ...oldRows]
  const [picked, setPicked] = useState<string | null>(null)
  const [oldExpanded, setOldExpanded] = useState(false)
  const pickedRow = picked ? rows.find(row => row.key === picked) : undefined
  const pickedFits = Boolean(pickedRow && (
    (view === 'code' && (pickedRow.kind === 'goal' || pickedRow.kind === 'task'))
    || (view === 'tasks' && pickedRow.kind === 'job')
    || (view === 'workflows' && pickedRow.kind === 'workflow')
  ))
  const sessionJobKey = view === 'tasks' && selectedSessionId
    ? rows.find(row => row.kind === 'job' && row.sessionId === selectedSessionId)?.key || ''
    : ''
  const currentKey = pickedFits && pickedRow
    ? pickedRow.key
    : sessionJobKey || defaultWorkKey(view, currentRows, selectedSessionId) || defaultWorkKey(view, oldRows, selectedSessionId)
  // Expand the old section once when the active row (picked or the open session's job) moves into it.
  const focusKey = pickedFits && pickedRow ? pickedRow.key : sessionJobKey
  const focusOldKey = focusKey && oldRows.some(row => row.key === focusKey) ? focusKey : ''
  useEffect(() => {
    if (focusOldKey) setOldExpanded(true)
  }, [focusOldKey])

  const open = (row: WorkRow) => {
    setPicked(row.key)
    if (row.kind === 'goal') onOpenGoal(row)
    else if (row.kind === 'task') onOpenTask(row)
    else if (row.kind === 'job') onOpenJob(row)
    else onOpenWorkflow(row)
  }

  const renderGroups = (list: WorkGroup[]) => list.map(group => (
    <div key={group.name} className="work-group" role="group" aria-label={group.name}>
      <p className="work-group-label">{group.name}</p>
      <ul>
        {group.rows.map(row => (
          <li key={row.key} className="work-item">
            <button
              type="button"
              className="work-row"
              aria-label={`打开：${row.title}`}
              aria-current={row.key === currentKey ? 'true' : undefined}
              data-kind={row.kind}
              onClick={() => open(row)}
            >
              <span className="work-row-title">{row.title}</span>
              <span className="work-row-status">{row.status}</span>
              {hasDistinctNext(row.status, row.next) && <span className="work-row-next">{row.next}</span>}
            </button>
            {row.chat && row.sessionId && (
              <button type="button" className="work-back shell-button" onClick={() => onBackToChat(row.sessionId || '')}>
                回到对话
              </button>
            )}
          </li>
        ))}
      </ul>
    </div>
  ))

  return (
    <section className="work-list" aria-label="工作">
      {problem && (
        <p className="work-note" role="status">
          {problem.text}
          {problem.detail && (
            <details>
              <summary>技术细节</summary>
              <pre>{problem.detail}</pre>
            </details>
          )}
        </p>
      )}
      {!currentRows.length && (loaded || oldRows.length > 0) && <p className="work-empty">现在没有在跑的工作</p>}
      {renderGroups(currentGroups)}
      {oldRows.length > 0 && (
        <>
          <button
            type="button"
            className="work-old-toggle shell-button"
            aria-expanded={oldExpanded}
            onClick={() => setOldExpanded(open => !open)}
          >
            以前没做完的 {oldRows.length} 个
          </button>
          {oldExpanded && renderGroups(oldGroups)}
        </>
      )}
    </section>
  )
}
