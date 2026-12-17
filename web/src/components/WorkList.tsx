import { useEffect, useMemo, useState, type ReactNode } from 'react'
import './workList.css'
import {
  defaultWorkKey, groupWorkRows, rowsFromGoals, rowsFromJobs, rowsFromTasks, rowsFromWorkflows,
  type WorkRow,
} from '../work/rows'

type Flags = { supervisor: boolean; workflows: boolean }

type Problem = { text: string; detail?: string }

function authHeaders(token: string) {
  return { Authorization: `Bearer ${token}` }
}

/** 404 and 409 mean this source is off. Anything else that is not OK is a failure. */
async function readList(token: string, path: string, keys: string[]): Promise<unknown[]> {
  const res = await fetch(path, { headers: authHeaders(token), cache: 'no-store' })
  if (res.status === 404 || res.status === 409) return []
  if (!res.ok) {
    const body = await res.json().catch(() => null) as { error?: unknown } | null
    const raw = typeof body?.error === 'string' && body.error ? body.error : `HTTP ${res.status}`
    throw new Error(raw)
  }
  const data = await res.json().catch(() => null)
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
  const [problem, setProblem] = useState<Problem | null>(null)

  useEffect(() => {
    let cancelled = false
    let inFlight = false
    const refresh = async () => {
      if (inFlight) return
      inFlight = true
      const failed: { label: string; raw: string }[] = []
      const load = async (label: string, path: string, keys: string[]) => {
        try {
          return await readList(token, path, keys)
        } catch (err) {
          failed.push({ label, raw: err instanceof Error ? err.message : '请求失败' })
          return []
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
        setGoals(nextGoals)
        setTasks(nextTasks)
        setRepos(nextRepos)
        setJobs(nextJobs)
        setSessions(nextSessions)
        setFlows(nextFlows)
        setProblem(problemFrom(failed))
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

  const groups = useMemo(() => groupWorkRows([
    ...rowsFromGoals(goals, names),
    ...rowsFromTasks(tasks, names),
    ...rowsFromJobs(jobs, sessions, names),
    ...rowsFromWorkflows(flows),
  ]), [goals, tasks, jobs, sessions, flows, names])

  const rows = groups.flatMap(group => group.rows)
  const [picked, setPicked] = useState<string | null>(null)
  const pickedRow = picked ? rows.find(row => row.key === picked) : undefined
  const pickedFits = Boolean(pickedRow && (
    (view === 'code' && (pickedRow.kind === 'goal' || pickedRow.kind === 'task'))
    || (view === 'tasks' && pickedRow.kind === 'job')
    || (view === 'workflows' && pickedRow.kind === 'workflow')
  ))
  const currentKey = pickedFits && pickedRow ? pickedRow.key : defaultWorkKey(view, rows, selectedSessionId)

  const open = (row: WorkRow) => {
    setPicked(row.key)
    if (row.kind === 'goal') onOpenGoal(row)
    else if (row.kind === 'task') onOpenTask(row)
    else if (row.kind === 'job') onOpenJob(row)
    else onOpenWorkflow(row)
  }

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
      {!rows.length && <p className="work-empty">现在没有在跑的工作</p>}
      {groups.map(group => (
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
                  <span className="work-row-next">{row.next}</span>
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
      ))}
    </section>
  )
}
