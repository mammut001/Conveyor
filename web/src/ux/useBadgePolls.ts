import { useEffect, type Dispatch, type RefObject, type SetStateAction } from 'react'
import { rowsFromBrowser } from '../pending/rows'
import type { SystemStatus } from './consoleModel'
import type { ShellView } from './shellNav'
import type { SupervisorGoalHint, SupervisorRepoHint } from './supervisorHints'

export function useBadgePolls({
  authenticated,
  system,
  view,
  token,
  isLockedRef,
  pollAbortRef,
  inboxTimerRef,
  goalsTimerRef,
  setInboxUnread,
  setBrowserPending,
  setGoalsWaiting,
  setSupervisorGoals,
  setSupervisorRepos,
  supervisorRefreshNonce,
}: {
  authenticated: boolean
  system: SystemStatus | null
  view: ShellView
  token: string
  isLockedRef: RefObject<boolean>
  pollAbortRef: RefObject<AbortController>
  inboxTimerRef: RefObject<number | null>
  goalsTimerRef: RefObject<number | null>
  setInboxUnread: Dispatch<SetStateAction<number>>
  setBrowserPending: Dispatch<SetStateAction<number>>
  setGoalsWaiting: Dispatch<SetStateAction<number>>
  setSupervisorGoals: Dispatch<SetStateAction<SupervisorGoalHint[]>>
  setSupervisorRepos: Dispatch<SetStateAction<SupervisorRepoHint[]>>
  supervisorRefreshNonce: number
}) {
  // The 待处理 badge stays current without opening the page (the open page reports its own count).
  const pendingPage = view === 'pending'
  useEffect(() => {
    if (!authenticated || !system?.features?.routines || pendingPage) return
    let stopped = false
    const load = () => {
      if (document.visibilityState !== 'visible' || !token || isLockedRef.current) return
      void fetch('/api/inbox?limit=1', { headers: { Authorization: `Bearer ${token}` }, signal: pollAbortRef.current.signal })
        .then(response => response.ok ? response.json() : null)
        .then(data => { if (!stopped && data && Number.isFinite(Number(data.unread))) setInboxUnread(Number(data.unread)) })
        .catch(() => {})
    }
    load()
    const timer = window.setInterval(load, 30_000)
    inboxTimerRef.current = timer
    return () => { stopped = true; window.clearInterval(timer); inboxTimerRef.current = null }
  }, [authenticated, system?.features?.routines, pendingPage, token])

  // Website-approval requests (status pending) add to the same badge. Granted sites do not.
  useEffect(() => {
    if (!authenticated || !token || pendingPage) {
      if (!authenticated) setBrowserPending(0)
      return
    }
    let stopped = false
    const load = () => {
      if (document.visibilityState !== 'visible' || isLockedRef.current) return
      void fetch('/api/browser/approvals', { headers: { Authorization: `Bearer ${token}` }, signal: pollAbortRef.current.signal })
        .then(response => response.ok ? response.json() : null)
        .then(data => {
          if (stopped || !data || !Array.isArray(data.approvals)) return
          setBrowserPending(rowsFromBrowser(data.approvals).filter(row => row.open).length)
        })
        .catch(() => {})
    }
    load()
    const timer = window.setInterval(load, 30_000)
    return () => { stopped = true; window.clearInterval(timer) }
  }, [authenticated, pendingPage, token])

  // The 项目 badge: goals waiting for the owner's reply, read every 15 s while the console is
  // unlocked and the 项目 page exists (features.agent_supervisor). A hidden tab stops the poll;
  // showing it again reads at once and restarts it. Leaving 项目 or 待处理 also reads at once.
  const supervisorOn = Boolean(system?.features?.agent_supervisor)
  const codeOpen = view === 'code'
  useEffect(() => {
    if (!authenticated || !supervisorOn || !token) {
      setGoalsWaiting(0)
      setSupervisorGoals([])
      return
    }
    // 待处理 fetches goals itself and reports the badge. Leave the last list in place until we leave.
    if (pendingPage) return
    let stopped = false
    let generation = 0
    let timer: number | null = null
    const load = () => {
      if (stopped || document.visibilityState !== 'visible' || isLockedRef.current) return
      const gen = ++generation
      void fetch('/api/supervisor/goals', { headers: { Authorization: `Bearer ${token}` }, signal: pollAbortRef.current.signal })
        .then(response => response.ok ? response.json() : null)
        .then(data => {
          if (stopped || gen !== generation || !data || !Array.isArray(data.goals)) return
          setSupervisorGoals(data.goals)
          setGoalsWaiting(data.goals.filter((goal: { state?: string }) => goal?.state === 'waiting_user').length)
        })
        .catch(() => {})
    }
    const stop = () => {
      if (timer !== null) window.clearInterval(timer)
      timer = null
      goalsTimerRef.current = null
    }
    const start = () => {
      stop()
      if (document.visibilityState !== 'visible') return
      load()
      timer = window.setInterval(load, 15_000)
      goalsTimerRef.current = timer
    }
    const onVisibility = () => { if (document.visibilityState === 'visible') start(); else stop() }
    start()
    document.addEventListener('visibilitychange', onVisibility)
    return () => { stopped = true; stop(); document.removeEventListener('visibilitychange', onVisibility) }
  }, [authenticated, supervisorOn, token, codeOpen, supervisorRefreshNonce, pendingPage])

  // Load supervisor repositories once (no polling) so 对话 suggestion chips know the recent project name.
  useEffect(() => {
    if (!authenticated || !supervisorOn || !token) {
      setSupervisorRepos([])
      return
    }
    if (codeOpen || isLockedRef.current) return
    let cancelled = false
    void fetch('/api/supervisor/repositories', { headers: { Authorization: `Bearer ${token}` }, signal: pollAbortRef.current.signal })
      .then(response => response.ok ? response.json() : null)
      .then(data => {
        if (cancelled || !data || !Array.isArray(data.repositories)) return
        setSupervisorRepos(data.repositories)
      })
      .catch(() => {})
    return () => { cancelled = true }
  }, [authenticated, supervisorOn, token, codeOpen, supervisorRefreshNonce])
}
