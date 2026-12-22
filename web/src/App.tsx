import { FormEvent, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { leavePwa } from './pwa'
import type { Agent } from './components/AgentList'
import { runtimeOwnerFromJob, terminalJobState, type TranscriptMessage } from './runtime'
import { dropApproval, isStale, shouldRefreshForEvent } from './approvalFreshness'
import { mergeJobEvents, streamedText, type JobEvent as EventItem } from './jobEvents'
import { rowsFromBrowser } from './pending/rows'
import { VIEW_AREA, VIEW_ORDER, VIEW_LABELS, findVisibleComposer, isTypingTarget, shellErrorText, urlForView, useMediaQuery, viewFromLocation, type ShellArea, type ShellView } from './ux/shellNav'
import { changesDiffFrom, changesOutcome, emptyChangesDiff, groupToolCalls, type ChangesDiff, type ChangesOutcome, type DiffResponse } from './taskText'
import { chatSessionsOnly, forgetToken, isChatSessionId, storedToken, taskSessionsOnly, type Approval, type ComputerStatus, type Job, type NodeInfo, type ProviderConfig, type Session, type SessionDetail, type SystemStatus } from './ux/consoleModel'
import { describeFailure } from './ux/failureText'
import { OpeningScreen, UnlockScreen } from './ux/UnlockScreen'
import { ConsoleShell } from './ux/Shell'

function isEscapeKey(e: Pick<KeyboardEvent, 'key' | 'code' | 'keyCode'>): boolean {
  return e.key === 'Escape' || e.key === 'Esc' || e.code === 'Escape' || e.keyCode === 27
}

export default function App() {
  const [token, setToken] = useState(() => sessionStorage.getItem('conveyor-token') || storedToken())
  const [rememberToken, setRememberToken] = useState(() => Boolean(storedToken()))
  const [agentState, setAgentState] = useState<{ enabled: boolean; agents: Agent[] }>({ enabled: false, agents: [] })
  // refresh() reads the last known agents when one /api/agents poll fails (see below).
  const agentStateRef = useRef(agentState)
  agentStateRef.current = agentState
  const [selectedAgentId, setSelectedAgentId] = useState(() => localStorage.getItem('conveyor-agent') || '')
  // The conversation the left list opened. Empty means this assistant's main session.
  const [conversationSession, setConversationSession] = useState(() => {
    try { return sessionStorage.getItem('conveyor-open-conversation') || '' } catch { return '' }
  })
  const conversationSessionRef = useRef(conversationSession)
  conversationSessionRef.current = conversationSession
  const [agentDialog, setAgentDialog] = useState<null | { agent?: Agent }>(null)
  const [agentTab, setAgentTab] = useState<'details' | 'library' | 'computer'>('details')
  // With agents on, the selected agent's one conversation is the session.
  const selectedAgent = agentState.enabled ? (agentState.agents.find(agent => agent.id === selectedAgentId) || agentState.agents[0]) : undefined
  const agentSessionRef = useRef('')
  agentSessionRef.current = selectedAgent?.session_id || ''
  // Agents are conversations first: land on Chat the moment they are on, unless the URL named a view.
  // Only the first time agents are on: a later off→on flip (a failed poll, then a good one)
  // must not pull the owner off the page they are working on.
  const landedOnAgentsRef = useRef(false)
  useEffect(() => {
    if (!agentState.enabled || landedOnAgentsRef.current) return
    landedOnAgentsRef.current = true
    if (explicitRouteRef.current || viewRef.current !== 'tasks') return
    historyModeRef.current = 'replace'
    setView('chat')
  }, [agentState.enabled])
  const [tokenDraft, setTokenDraft] = useState('')
  const [authenticated, setAuthenticated] = useState(false)
  // 刷新时带着记住的令牌（或这个标签页里已经存过的令牌）先别亮出解锁表单：先显示一个
  // 没有输入框的「正在打开…」，等服务器确认令牌有效再进应用。否则表单会先闪一秒，
  // 老板这期间打的字全都落到光标底下突然出现的输入框里。
  const [checkingStoredToken, setCheckingStoredToken] = useState(() => Boolean(sessionStorage.getItem('conveyor-token') || storedToken()))
  const [sessions, setSessions] = useState<Session[]>([])
  // 对话 sidebar rows: web conversations that already have messages (chat-only ones included).
  const [chatSessions, setChatSessions] = useState<Session[]>([])
  const [anySessionHasMessages, setAnySessionHasMessages] = useState(false)
  const [jobs, setJobs] = useState<Job[]>([])
  const [selectedSessionId, setSelectedSessionId] = useState(() => sessionStorage.getItem('conveyor-selected-session') || '')
  const [selectedJobId, setSelectedJobId] = useState('')
  const [creatingSession, setCreatingSession] = useState(false)
  const [transcript, setTranscript] = useState<TranscriptMessage[]>([])
  const [selectedSessionDetail, setSelectedSessionDetail] = useState<SessionDetail | null>(null)
  const [sessionDetailError, setSessionDetailError] = useState('')
  const [transcriptError, setTranscriptError] = useState(false)
  const [events, setEvents] = useState<EventItem[]>([])
  const [approvals, setApprovals] = useState<Approval[]>([])
  const [nodes, setNodes] = useState<NodeInfo[]>([])
  const [system, setSystem] = useState<SystemStatus | null>(null)
  const [computer, setComputer] = useState<ComputerStatus | null>(null)
  const [changesDiff, setChangesDiff] = useState<ChangesDiff>(emptyChangesDiff)
  const [changesResult, setChangesResult] = useState<{ jobId: string; outcome: ChangesOutcome } | null>(null)
  const [prompt, setPrompt] = useState('')
  const [mode, setMode] = useState<'run' | 'fix'>('run')
  const [executionOnly, setExecutionOnly] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  // POST /api/tasks failed: the reason sits next to the composer, never only as a border.
  const [submitError, setSubmitError] = useState<{ text: string; detail?: string } | null>(null)
  const [settingsOpen, setSettingsOpen] = useState(false)
  const [settingsFocus, setSettingsFocus] = useState<'intent' | null>(null)
  const [screenBusy, setScreenBusy] = useState(false)
  const [screenError, setScreenError] = useState<{ text: string; detail?: string } | null>(null)
  const [providerConfig, setProviderConfig] = useState<ProviderConfig | null>(null)
  const [workersData, setWorkersData] = useState<any>(null)
  const [checkingExecutor, setCheckingExecutor] = useState(false)
  const [checklistDismissed, setChecklistDismissed] = useState(() => {
    try { return localStorage.getItem('conveyor-onboarding-dismissed') === 'true' } catch { return false }
  })
  // The view lives in the URL hash (#chat, #memory, …; legacy /memory paths still open it).
  const [view, setView] = useState<ShellView>(() => viewFromLocation() || 'tasks')
  const viewRef = useRef(view)
  viewRef.current = view
  const explicitRouteRef = useRef(Boolean(viewFromLocation()))
  // Every view change adds a history entry, except redirects and the first sync (replace).
  const historyModeRef = useRef<'push' | 'replace'>('replace')
  const [inboxUnread, setInboxUnread] = useState(0)
  const [approvalInboxCount, setApprovalInboxCount] = useState(0)
  const [browserPending, setBrowserPending] = useState(0)
  // 项目 badge and title prefix: goals (目标) waiting for the owner's reply.
  const [goalsWaiting, setGoalsWaiting] = useState(0)
  const [supervisorGoals, setSupervisorGoals] = useState<Array<{
    id?: string
    repo_id?: string
    repo_name?: string
    state?: string
    updated_at?: string
    created_at?: string
  }>>([])
  const [supervisorRepos, setSupervisorRepos] = useState<Array<{
    id?: string
    name?: string
    archived_at?: string | null
    updated_at?: string
    created_at?: string
  }>>([])
  const [supervisorRefreshNonce, setSupervisorRefreshNonce] = useState(0)
  const [chatDraft, setChatDraft] = useState('')
  // 对话: which conversation the panel shows, and the one a sidebar row asked it to open.
  const [chatSessionId, setChatSessionId] = useState('')
  const [chatOpenRequest, setChatOpenRequest] = useState<{ id: string; nonce: number } | null>(null)
  const [supervisorNavRequest, setSupervisorNavRequest] = useState<{
    nonce: number
    repoId: string
    worktreeId?: string
    tab?: 'goals' | 'workspace'
    goalOutcome?: string
    goalId?: string
    showChanges?: boolean
  } | null>(null)
  // A message sent from 对话 right now: checklist step ③ ticks before the next poll.
  const [chatMessageSent, setChatMessageSent] = useState(false)
  const [realtimeState, setRealtimeState] = useState<'connecting' | 'live' | 'reconnecting'>('connecting')
  const sessionDetailFetchGen = useRef(0)
  const transcriptRequestRef = useRef<{ sessionId: string; generation: number } | null>(null)
  const transcriptSessionRef = useRef(selectedSessionId)
  transcriptSessionRef.current = selectedSessionId
  const lastSequence = useRef(0)
  const refreshGen = useRef(0)
  // The one group of slow extras (/api/nodes, /api/system/status, /api/computer/status,
  // /api/config/provider, /api/workers) currently in flight: a new poll joins it instead of
  // firing a second round of the same cold-server requests.
  const extrasInFlightRef = useRef<Promise<[{ nodes: NodeInfo[] }, SystemStatus, ComputerStatus, any, any] | null> | null>(null)
  const approvalInboxFetchGen = useRef(0)
  const streamRef = useRef<HTMLDivElement>(null)

  const [moreSheetOpen, setMoreSheetOpen] = useState(false)
  const [sessionsDrawerOpen, setSessionsDrawerOpen] = useState(false)
  const [contextDrawerOpen, setContextDrawerOpen] = useState(false)
  // Shell layout: ≤820px always gets the phone layout (drawers + bottom nav), whatever
  // features.mobile_ui says. The right panel is a desktop toggle, collapsed by default <1200px.
  const narrowViewport = useMediaQuery('(max-width: 820px)')
  const wideViewport = useMediaQuery('(min-width: 1200px)')
  const [contextPref, setContextPref] = useState<'open' | 'closed' | null>(() => {
    try { const stored = localStorage.getItem('conveyor-context-panel'); return stored === 'open' || stored === 'closed' ? stored : null } catch { return null }
  })
  const [chatContextPref, setChatContextPref] = useState<'open' | 'closed' | null>(() => {
    try { const stored = localStorage.getItem('conveyor-chat-context-panel'); return stored === 'open' || stored === 'closed' ? stored : null } catch { return null }
  })
  const [navMenuOpen, setNavMenuOpen] = useState(false)
  const [lockConfirmOpen, setLockConfirmOpen] = useState(false)
  const [syncStale, setSyncStale] = useState(false)
  const [isOnline, setIsOnline] = useState(() => typeof navigator !== 'undefined' ? navigator.onLine : true)
  const [initialLoaded, setInitialLoaded] = useState(false)
  // 首览清单要看的额外数据（模型配置、执行者）单独加载：没到之前一律算「未知」，不闪错状态。
  const [extrasLoaded, setExtrasLoaded] = useState(false)
  const [pollFailed, setPollFailed] = useState(false)
  const [notice, setNotice] = useState('')
  const pollAbortRef = useRef<AbortController>(new AbortController())
  const isLockedRef = useRef(false)
  const pollTimerRef = useRef<number | null>(null)
  const approvalTimerRef = useRef<number | null>(null)
  const inboxTimerRef = useRef<number | null>(null)
  const goalsTimerRef = useRef<number | null>(null)
  const staleTimerRef = useRef<number | null>(null)
  const navMoreRef = useRef<HTMLDivElement>(null)
  const moreSheetRef = useRef<HTMLDivElement>(null)
  const drawerOpenerRef = useRef<HTMLElement | null>(null)

  useEffect(() => {
    // Preserve mobile UI's legacy manifest even with CONVEYOR_PWA disabled.
    // PWA adds installability without gating the existing mobile manifest.
    if (system?.features?.mobile_ui || (authenticated && system?.features?.pwa)) {
      let link = document.querySelector<HTMLLinkElement>('link[rel="manifest"]')
      if (!link) {
        link = document.createElement('link')
        link.rel = 'manifest'
        link.href = '/manifest.webmanifest'
        document.head.appendChild(link)
      }
    } else {
      document.querySelector<HTMLLinkElement>('link[rel="manifest"]')?.remove()
    }
  }, [authenticated, system?.features?.pwa, system?.features?.mobile_ui])

  const sessionsDrawerRef = useRef<HTMLElement>(null)
  const contextDrawerRef = useRef<HTMLElement>(null)
  const moreButtonRef = useRef<HTMLButtonElement>(null)
  const anyMobileOverlayOpen = moreSheetOpen || sessionsDrawerOpen || contextDrawerOpen

  // Latest overlay state for the always-on listeners below (read through a ref so the
  // listeners never depend on React re-registering them at the right moment).
  const overlayStateRef = useRef({ more: false, sessions: false, context: false })
  overlayStateRef.current = { more: moreSheetOpen, sessions: sessionsDrawerOpen, context: contextDrawerOpen }
  const mobileUiOn = Boolean(system?.features?.mobile_ui) || narrowViewport

  // Every page lives in one area: 对话, 工作 (项目 · 任务 · 工作流), 待处理 or
  // 设置 (configuration pages). The top bar shows the first three; Alt+1…9 follow VIEW_ORDER.
  // 待处理 is one list. Its badge is the only count for inbox, approvals, waiting goals and website requests.
  const features = system?.features
  const navItems = useMemo(() => {
    const shown = new Set<ShellView>(['chat', 'tasks', 'pending', 'browser', 'secrets'])
    if (features?.agent_supervisor) shown.add('code')
    if (features?.long_term_memory || view === 'memory') shown.add('memory')
    if ((features?.teammate ?? true) || view === 'teammate') shown.add('teammate')
    if (features?.workers) shown.add('workers')
    if (features?.skills || view === 'skills') shown.add('skills')
    if (features?.workflows || view === 'workflows') shown.add('workflows')
    if (features?.mcp || view === 'connectors') shown.add('connectors')
    const pendingParts: string[] = []
    if (inboxUnread) pendingParts.push(`收件箱 ${inboxUnread}`)
    if (approvalInboxCount) pendingParts.push(`审批 ${approvalInboxCount}`)
    if (goalsWaiting) pendingParts.push(`有 ${goalsWaiting} 个目标在等你回复`)
    if (browserPending) pendingParts.push(`网站授权 ${browserPending}`)
    const pendingCount = inboxUnread + approvalInboxCount + goalsWaiting + browserPending
    const badges: Partial<Record<ShellView, { badge?: number; badgeLabel?: string }>> = {
      pending: { badge: pendingCount, badgeLabel: pendingParts.length ? pendingParts.join('，') : undefined },
    }
    return VIEW_ORDER.filter(item => shown.has(item)).map(item => ({
      view: item, area: VIEW_AREA[item], ...(badges[item] || {}),
    })) as { view: ShellView; area: ShellArea; badge?: number; badgeLabel?: string }[]
  }, [features?.agent_supervisor, features?.long_term_memory, features?.teammate, features?.skills, features?.workflows, features?.mcp, features?.workers, view, inboxUnread, approvalInboxCount, goalsWaiting, browserPending])
  const shortcutViewsRef = useRef<ShellView[]>([])
  shortcutViewsRef.current = navItems.slice(0, 9).map(item => item.view)
  // Going back to 工作 or 待处理 returns to the page last used there.
  // The startup fallback view (no hash) is not a page the owner chose, so it is not remembered.
  const lastAreaViewRef = useRef<Partial<Record<ShellArea, ShellView>>>({})
  const startupFallbackRef = useRef<ShellView | null>(explicitRouteRef.current ? null : view)
  if (startupFallbackRef.current !== null && view !== startupFallbackRef.current) startupFallbackRef.current = null
  if (startupFallbackRef.current === null) lastAreaViewRef.current[VIEW_AREA[view]] = view
  const areaNav = useMemo(() => (['chat', 'work', 'pending'] as const).flatMap(area => {
    const items = navItems.filter(item => item.area === area)
    if (!items.length) return []
    const badge = items.reduce((sum, item) => sum + (item.badge || 0), 0)
    const labels = items.map(item => item.badge ? item.badgeLabel || `${VIEW_LABELS[item.view]} ${item.badge}` : '').filter(Boolean)
    return [{ area, items, badge, badgeLabel: badge > 0 ? labels.join('，') : undefined }]
  }), [navItems])
  const openArea = (area: ShellArea) => {
    const items = navItems.filter(item => item.area === area)
    const remembered = lastAreaViewRef.current[area]
    const target = items.some(item => item.view === remembered) ? remembered : items[0]?.view
    if (target) setView(target)
  }

  // Close drawers / the More sheet on Escape and on any tap or click outside the
  // open drawer. The listeners are registered once (whenever the mobile UI is on),
  // on `window` in the CAPTURE phase, so they run before any element handler,
  // regardless of focus (a focused textarea cannot swallow Esc) and regardless of
  // which input path produced the tap: pointerdown (mouse, pen, touch and DevTools
  // touch emulation), touchend (touch without pointer events) and click (keyboard /
  // synthetic). After closing on pointerdown, the click that follows it is swallowed
  // so the tap does not also activate whatever was underneath the drawer.
  useEffect(() => {
    if (!mobileUiOn) return
    let swallowClicksUntil = 0
    const anyOpen = () => { const s = overlayStateRef.current; return s.more || s.sessions || s.context }
    const openDrawer = () => {
      const s = overlayStateRef.current
      return s.sessions ? sessionsDrawerRef.current : s.context ? contextDrawerRef.current : null
    }
    const closeAll = () => {
      setMoreSheetOpen(false)
      setSessionsDrawerOpen(false)
      setContextDrawerOpen(false)
    }
    const onKeyDown = (e: KeyboardEvent) => {
      if (!anyOpen() || !isEscapeKey(e)) return
      e.preventDefault()
      e.stopPropagation()
      closeAll()
    }
    const onTap = (e: Event) => {
      if (e.type === 'click' && Date.now() < swallowClicksUntil) {
        swallowClicksUntil = 0
        e.preventDefault()
        e.stopPropagation()
        return
      }
      const drawer = openDrawer()
      if (!drawer) return // the More sheet handles its own overlay click
      const target = e.target as Node | null
      if (!target || drawer.contains(target)) return
      if (e.cancelable) e.preventDefault()
      e.stopPropagation()
      if (e.type !== 'click') swallowClicksUntil = Date.now() + 800
      closeAll()
    }
    const tapEvents = ['pointerdown', 'touchend', 'click'] as const
    window.addEventListener('keydown', onKeyDown, true)
    tapEvents.forEach(type => window.addEventListener(type, onTap, { capture: true, passive: false }))
    return () => {
      window.removeEventListener('keydown', onKeyDown, true)
      tapEvents.forEach(type => window.removeEventListener(type, onTap, { capture: true }))
    }
  }, [mobileUiOn])

  // While a drawer or the sheet is open, pin the page zoom to 1: fixed overlays are
  // laid out against the layout viewport, so a pinch-zoomed / panned visual viewport
  // (e.g. DevTools device mode after a Shift-drag or trackpad pinch) can hide the
  // backdrop strip and part of the drawer off-screen. Clamping maximum-scale resets the
  // zoom; the original viewport (user zoom allowed) is restored on close.
  useEffect(() => {
    if (!mobileUiOn || !anyMobileOverlayOpen) return
    const meta = document.querySelector('meta[name="viewport"]')
    if (!meta) return
    const previous = meta.getAttribute('content') || 'width=device-width, initial-scale=1.0'
    meta.setAttribute('content', 'width=device-width, initial-scale=1.0, maximum-scale=1.0')
    return () => meta.setAttribute('content', previous)
  }, [mobileUiOn, anyMobileOverlayOpen])

  // Move focus into an opened drawer so keyboard users (and Esc) target the page;
  // when it closes, hand focus back to the button that opened it (or the More button)
  // instead of the hidden drawer (which may already have dropped focus to <body>).
  const drawerWasOpenRef = useRef(false)
  useEffect(() => {
    const drawer = sessionsDrawerOpen ? sessionsDrawerRef.current : contextDrawerOpen ? contextDrawerRef.current : null
    if (drawer) {
      drawerWasOpenRef.current = true
      drawer.focus({ preventScroll: true })
      return
    }
    if (!drawerWasOpenRef.current) return
    drawerWasOpenRef.current = false
    const active = document.activeElement
    if (!active || active === document.body || sessionsDrawerRef.current?.contains(active) || contextDrawerRef.current?.contains(active)) {
      const opener = drawerOpenerRef.current
      ;(opener?.isConnected ? opener : moreButtonRef.current)?.focus({ preventScroll: true })
    }
  }, [sessionsDrawerOpen, contextDrawerOpen])

  // The More sheet takes focus when it opens and gives it back to the More button.
  const moreSheetWasOpenRef = useRef(false)
  useEffect(() => {
    if (moreSheetOpen) {
      moreSheetWasOpenRef.current = true
      moreSheetRef.current?.focus({ preventScroll: true })
      return
    }
    if (!moreSheetWasOpenRef.current) return
    moreSheetWasOpenRef.current = false
    if (!document.activeElement || document.activeElement === document.body) moreButtonRef.current?.focus({ preventScroll: true })
  }, [moreSheetOpen])

  // URL ⇄ view: a view change writes #view (a new history entry; redirects replace it),
  // back/forward and edited hashes switch the view. The query string (?agent=, ?approval=) is kept.
  useEffect(() => {
    if (!authenticated) return
    const target = urlForView(view)
    if (`${window.location.pathname}${window.location.search}${window.location.hash}` !== target) {
      if (historyModeRef.current === 'push') window.history.pushState(window.history.state, '', target)
      else window.history.replaceState(window.history.state, '', target)
    }
    historyModeRef.current = 'push'
  }, [authenticated, view])
  // Tab title: the page name, prefixed with 「(N) 」 while N goals wait for the owner's reply.
  useEffect(() => {
    if (!authenticated) { document.title = 'Conveyor 控制台'; return }
    document.title = `${goalsWaiting > 0 ? `(${goalsWaiting}) ` : ''}${VIEW_LABELS[view]} · Conveyor 控制台`
  }, [authenticated, view, goalsWaiting])
  useEffect(() => {
    const followLocation = () => {
      const next = viewFromLocation()
      if (!next || next === viewRef.current) return
      historyModeRef.current = 'replace'
      setView(next)
    }
    window.addEventListener('popstate', followLocation)
    window.addEventListener('hashchange', followLocation)
    return () => {
      window.removeEventListener('popstate', followLocation)
      window.removeEventListener('hashchange', followLocation)
    }
  }, [])
  // A new view starts with menus, sheets and drawers closed.
  useEffect(() => {
    setNavMenuOpen(false)
    setMoreSheetOpen(false)
    setSessionsDrawerOpen(false)
    setContextDrawerOpen(false)
  }, [view])
  // Drawers and the 更多 sheet exist only on phones: widening past 820px (rotating a tablet,
  // resizing a window) closes them, so a stale aria-modal cannot block the keyboard shortcuts.
  useEffect(() => {
    if (narrowViewport) return
    setMoreSheetOpen(false)
    setSessionsDrawerOpen(false)
    setContextDrawerOpen(false)
  }, [narrowViewport])

  // Keyboard: Alt+1…9 switch views, "/" focuses the message box of the view on screen.
  useEffect(() => {
    if (!authenticated) return
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.defaultPrevented || event.isComposing || event.keyCode === 229) return
      const modalOpen = Boolean(document.querySelector('[aria-modal="true"]'))
      if (event.altKey && !event.ctrlKey && !event.metaKey && !event.shiftKey && /^Digit[1-9]$/.test(event.code)) {
        const target = shortcutViewsRef.current[Number(event.code.slice(5)) - 1]
        if (!target || modalOpen) return
        event.preventDefault()
        setView(target)
        return
      }
      if (event.key === '/' && !event.altKey && !event.ctrlKey && !event.metaKey) {
        if (modalOpen || isTypingTarget(event.target)) return
        const box = findVisibleComposer()
        if (!box) return
        event.preventDefault()
        box.focus()
        box.setSelectionRange(box.value.length, box.value.length)
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [authenticated])

  // The desktop "更多" menu closes on Esc and on any click outside it.
  useEffect(() => {
    if (!navMenuOpen) return
    const onPointerDown = (event: PointerEvent) => {
      if (!navMoreRef.current?.contains(event.target as Node)) setNavMenuOpen(false)
    }
    const onKeyDown = (event: KeyboardEvent) => {
      if (!isEscapeKey(event)) return
      event.preventDefault()
      setNavMenuOpen(false)
      navMoreRef.current?.querySelector<HTMLButtonElement>('button')?.focus()
    }
    document.addEventListener('pointerdown', onPointerDown)
    document.addEventListener('keydown', onKeyDown)
    return () => {
      document.removeEventListener('pointerdown', onPointerDown)
      document.removeEventListener('keydown', onKeyDown)
    }
  }, [navMenuOpen])

  // 理解指令 health for the top status: a rejected key is shown once there (amber, with a fix
  // button) instead of as a line under every chat reply.
  const [deciderIssue, setDeciderIssue] = useState('')
  // Pages that link to 模型设置 (e.g. the built-in Pi card) ask for it with this event,
  // because the top-bar 设置 button now opens a menu rather than the dialog.
  const openSettingsRef = useRef(openSettings)
  openSettingsRef.current = openSettings
  useEffect(() => {
    const onOpen = () => { void openSettingsRef.current() }
    window.addEventListener('conveyor:open-model-settings', onOpen)
    return () => window.removeEventListener('conveyor:open-model-settings', onOpen)
  }, [])
  useEffect(() => {
    if (!authenticated || settingsOpen) return
    let active = true
    const load = () => {
      void fetch('/api/config/intent-decider', { headers: { Authorization: 'Bearer ' + token }, cache: 'no-store' })
        .then(res => res.ok ? res.json().catch(() => null) : null)
        .then((data: { provider?: string; health?: { unhealthy?: boolean; last_error_kind?: string | null; consecutive_failures?: number } } | null) => {
          if (!active) return
          const health = data?.health
          const off = !data || data.provider === 'off'
          const broken = !off && Boolean(health && (health.unhealthy || health.last_error_kind === 'auth' || Number(health.consecutive_failures || 0) >= 3))
          setDeciderIssue(broken ? '理解指令用不了' : '')
        })
        .catch(() => { /* the status stays as it was */ })
    }
    load()
    const timer = window.setInterval(load, 120_000)
    return () => { active = false; window.clearInterval(timer) }
  }, [authenticated, token, settingsOpen])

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
  // showing it again reads at once and restarts it. Leaving 项目 also reads at once.
  const supervisorOn = Boolean(system?.features?.agent_supervisor)
  const codeOpen = view === 'code'
  useEffect(() => {
    if (!authenticated || !supervisorOn || !token) {
      setGoalsWaiting(0)
      setSupervisorGoals([])
      return
    }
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
  }, [authenticated, supervisorOn, token, codeOpen, supervisorRefreshNonce])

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

  const activeSupervisorRepos = useMemo(
    () => supervisorRepos.filter(r => r && !r.archived_at && typeof r.name === 'string' && r.name.trim()),
    [supervisorRepos],
  )
  const hasRunningGoal = useMemo(
    () => supervisorGoals.some(goal => goal?.state === 'running'),
    [supervisorGoals],
  )
  const recentProjectName = useMemo(() => {
    const resolveName = (repoId?: string, fallbackName?: string): string => {
      if (repoId) {
        const matched = activeSupervisorRepos.find(r => r.id === repoId)
        if (matched?.name?.trim()) return matched.name.trim()
      }
      return (fallbackName || '').trim()
    }
    const running = supervisorGoals.find(goal => goal?.state === 'running')
    if (running) {
      const name = resolveName(running.repo_id, running.repo_name)
      if (name) return name
    }
    try {
      const raw = localStorage.getItem('conveyor-supervisor-context-v1')
      if (raw) {
        const parsed = JSON.parse(raw) as { repoId?: string }
        const name = resolveName(parsed?.repoId)
        if (name) return name
      }
    } catch {
      // ignore storage unavailability
    }
    for (const goal of supervisorGoals) {
      const name = resolveName(goal?.repo_id, goal?.repo_name)
      if (name) return name
    }
    if (activeSupervisorRepos.length > 0) {
      const sorted = [...activeSupervisorRepos].sort((a, b) => {
        const at = a.updated_at || a.created_at || ''
        const bt = b.updated_at || b.created_at || ''
        return bt.localeCompare(at)
      })
      return (sorted[0]?.name || '').trim()
    }
    return ''
  }, [activeSupervisorRepos, supervisorGoals])

  // Honest connection state: every successful status poll proves the server is reachable;
  // no poll for 12s means the console is reconnecting.
  useEffect(() => {
    if (!system) return
    setSyncStale(false)
    const timer = window.setTimeout(() => setSyncStale(true), 12_000)
    staleTimerRef.current = timer
    return () => { window.clearTimeout(timer); staleTimerRef.current = null }
  }, [system])

  const selectSession = useCallback((sessionId: string, jobId?: string) => {
    setSelectedSessionDetail(null)
    setTranscript([])
    sessionDetailFetchGen.current++
    transcriptSessionRef.current = sessionId
    setTranscriptError(false)
    setExecutionOnly(false)
    setCreatingSession(false)
    setSelectedSessionId(sessionId)
    if (sessionId) sessionStorage.setItem('conveyor-selected-session', sessionId)
    else sessionStorage.removeItem('conveyor-selected-session')
    setSelectedJobId(jobId || '')
    setTranscript([])
  }, [])

  // The 会话 sidebar serves both surfaces: 任务 keeps its task runs (chat-only
  // conversations live in 对话), 对话 lists every web conversation with messages.
  const sidebarSessions = view === 'chat' ? chatSessions : sessions
  const sidebarActiveId = view === 'chat' ? chatSessionId : selectedSessionId
  const openConversation = useCallback((session: Session) => {
    if (view === 'chat' && !agentState.enabled) {
      // 对话 reopens the conversation in the chat panel itself, with its messages.
      // A nonce makes a repeated click on the same row a fresh request.
      setChatOpenRequest(previous => ({ id: session.id, nonce: (previous?.nonce ?? 0) + 1 }))
      return
    }
    selectSession(session.id, session.latest_job?.id)
  }, [agentState.enabled, selectSession, view])

  const api = useCallback(async <T,>(path: string, init?: RequestInit): Promise<T> => {
    if (!token || isLockedRef.current) throw new DOMException('Aborted', 'AbortError')
    const signal = init?.signal || pollAbortRef.current.signal
    const response = await fetch(path, {
      ...init,
      signal,
      headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${token}`, ...(init?.headers || {}) },
    })
    if (response.status === 401) { forgetToken(); if (system?.features?.pwa) void leavePwa(token).catch(() => undefined); setAuthenticated(false); throw new Error('Token rejected') }
    const body = await response.json().catch(() => ({}))
    if (!response.ok) throw new Error(body.error || body.message || `Request failed (${response.status})`)
    return body as T
  }, [token, system?.features?.pwa])

  const archiveSession = useCallback(async (sessionId: string) => {
    try {
      await api(`/api/sessions/${encodeURIComponent(sessionId)}`, { method: 'DELETE' })
      if (selectedSessionId === sessionId) {
        sessionStorage.removeItem('conveyor-selected-session')
        setSelectedSessionId('')
        setSelectedJobId('')
        setTranscript([])
      }
      void api<{ sessions: Session[] }>('/api/sessions').then(data => {
        const taskSessions = taskSessionsOnly(data.sessions)
        setChatSessions(chatSessionsOnly(data.sessions))
        setSessions(taskSessions)
        if (selectedSessionId === sessionId && taskSessions[0]) {
          selectSession(taskSessions[0].id, taskSessions[0].latest_job?.id)
        }
      })
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not archive session')
    }
  }, [api, selectSession, selectedSessionId])

  const refresh = useCallback(async () => {
    if (!token || isLockedRef.current) return
    const gen = ++refreshGen.current
    // 慢的那五个请求（冷服务器上 /api/workers 会去探安装好的 CLI）绝不拖住解锁和下一次轮询：
    // 它们和必需品并行发出，各自落自己的状态；失败就默默保持原值。同一个在飞的分组
    // 不会被第二个轮询重复发起。
    const startExtras = () => {
      const inFlight = extrasInFlightRef.current
      if (inFlight) return inFlight
      const request = Promise.all([
        api<{ nodes: NodeInfo[] }>('/api/nodes'),
        api<SystemStatus>('/api/system/status'),
        api<ComputerStatus>('/api/computer/status'),
        api<any>('/api/config/provider').catch(() => null),
        api<any>('/api/workers').catch(() => null),
      ]).catch(() => null)
      extrasInFlightRef.current = request
      void request.then(() => { if (extrasInFlightRef.current === request) extrasInFlightRef.current = null })
      return request
    }
    void startExtras().then(payload => {
      // A newer refresh (or a decision that bumped the generation) started while this one was
      // in flight. Drop it so a late answer cannot paint over newer data.
      if (isStale(gen, refreshGen.current) || isLockedRef.current) return
      if (payload) {
        const [nodeData, systemData, computerData, providerData, workersPayload] = payload
        setNodes(nodeData.nodes); setSystem(systemData); setComputer(computerData)
        if (providerData) setProviderConfig(providerData.config || providerData)
        if (workersPayload) setWorkersData(workersPayload)
      }
      // 清单的数据到齐了（或确认拿不到）：在此之前缺失一律算「未知」。
      setExtrasLoaded(true)
    }).catch(() => {
      // Extras never fail the app: the previous value simply stays.
      if (!isStale(gen, refreshGen.current) && !isLockedRef.current) setExtrasLoaded(true)
    })
    try {
      const [sessionData, jobData, approvalData, agentData] = await Promise.all([
        api<{ sessions: Session[] }>('/api/sessions'), api<{ jobs: Job[] }>('/api/jobs'),
        api<{ approvals: Approval[] }>('/api/approvals'),
        // One failed agents poll keeps what we had: treating it as "agents off" switched views.
        api<{ enabled: boolean; agents: Agent[] }>('/api/agents').catch(() => agentStateRef.current),
      ])
      // A newer refresh (or a decision that bumped the generation) started
      // while this one was in flight. Drop it so a late poll cannot restore
      // a pending approval or an old job state.
      if (isStale(gen, refreshGen.current)) return
      setInitialLoaded(true)
      setPollFailed(false)
      // 服务器认下了这个令牌：解锁表单再也不需要出现。
      setCheckingStoredToken(false)
      const taskSessions = taskSessionsOnly(sessionData.sessions)
      // 对话 (webchat) sessions are filtered out of the 任务 list, but a message there still counts as the first message.
      setAnySessionHasMessages(sessionData.sessions.some(s => (s.message_count || 0) > 0 || (s.job_count || 0) > 0))
      setChatSessions(chatSessionsOnly(sessionData.sessions))
      setSessions(taskSessions); setJobs(jobData.jobs); setApprovals(approvalData.approvals)
      setAuthenticated(true); setTokenDraft(''); setError('')
      setAgentState(agentData)
      const pinnedAgent = agentData.enabled
        ? (agentData.agents.find(agent => agent.id === (localStorage.getItem('conveyor-agent') || '')) || agentData.agents[0])
        : undefined
      const pinned = agentData.enabled ? (conversationSessionRef.current || pinnedAgent?.session_id || '') : ''
      if (pinned) {
        // An agent's conversation is the session, whether or not it has messages yet.
        if (selectedSessionId !== pinned) { setSelectedSessionId(pinned); setSelectedJobId('') }
        else if (!selectedJobId) {
          const latest = taskSessions.find(item => item.id === pinned)?.latest_job
          if (latest) setSelectedJobId(latest.id)
        }
      } else if (!creatingSession) {
        const savedSessionId = sessionStorage.getItem('conveyor-selected-session')
        const currentTargetId = selectedSessionId || savedSessionId
        const matched = taskSessions.find(item => item.id === currentTargetId)
        if (matched) {
          if (selectedSessionId !== matched.id) {
            setSelectedSessionId(matched.id)
            setSelectedJobId(matched.latest_job?.id || '')
          } else if (!selectedJobId && matched.latest_job) {
            setSelectedJobId(matched.latest_job.id)
          }
        } else if (!selectedSessionId || isChatSessionId(selectedSessionId)) {
          const initial = taskSessions[0]
          if (initial) {
            setSelectedSessionId(initial.id)
            setSelectedJobId(initial.latest_job?.id || '')
            sessionStorage.setItem('conveyor-selected-session', initial.id)
          } else if (selectedSessionId) {
            setSelectedSessionId('')
            setSelectedJobId('')
            sessionStorage.removeItem('conveyor-selected-session')
          }
        }
      }
    } catch (reason) {
      if (reason instanceof Error && reason.name === 'AbortError') return
      setPollFailed(true)
      // 令牌被拒（或网络不通）：落回解锁表单，连同它的错误提示。
      setCheckingStoredToken(false)
      setError(reason instanceof Error ? reason.message : 'Could not connect')
    }
  }, [api, creatingSession, selectedJobId, selectedSessionId, token])
  const refreshRef = useRef(refresh)
  refreshRef.current = refresh

  // The chat panel reports the conversation it is showing (restored, opened or new),
  // so the 对话 sidebar can highlight it and the session list stays current.
  const handleChatSessionChange = useCallback((sessionId: string) => {
    setChatSessionId(sessionId)
    void refresh()
  }, [refresh])

  const refreshTranscript = useCallback(async () => {
    if (selectedSessionId !== transcriptSessionRef.current) return
    if (!authenticated || !selectedSessionId) {
      sessionDetailFetchGen.current++; setTranscript([]); setTranscriptError(false); setSelectedSessionDetail(null); setSessionDetailError(''); return
    }
    const pending = transcriptRequestRef.current
    if (pending?.sessionId === selectedSessionId && pending.generation === sessionDetailFetchGen.current) return
    const request = { sessionId: selectedSessionId, generation: ++sessionDetailFetchGen.current }
    transcriptRequestRef.current = request
    const controller = new AbortController()
    const timeout = window.setTimeout(() => controller.abort(), 15_000)
    try {
      const session = await api<SessionDetail>(`/api/sessions/${encodeURIComponent(selectedSessionId)}`, { signal: controller.signal })
      if (request.generation === sessionDetailFetchGen.current && selectedSessionId === transcriptSessionRef.current) {
        setTranscript(session.messages || []); setTranscriptError(false); setSelectedSessionDetail(session); setSessionDetailError('')
      }
    } catch {
      if (request.generation === sessionDetailFetchGen.current && selectedSessionId === transcriptSessionRef.current) {
        setTranscriptError(true); setSessionDetailError('暂时读不到这个会话的记录，正在自动重试…')
      }
    } finally {
      window.clearTimeout(timeout)
      if (transcriptRequestRef.current === request) transcriptRequestRef.current = null
    }
  }, [api, authenticated, selectedSessionId])
  const refreshTranscriptRef = useRef(refreshTranscript)
  refreshTranscriptRef.current = refreshTranscript

  useEffect(() => { void refreshRef.current() }, [token])
  // Entering 任务 shows the transcript: fetch it now rather than on the next slow tick.
  useEffect(() => { if (view === 'tasks') void refreshTranscriptRef.current() }, [view])
  useEffect(() => {
    if (!authenticated || isLockedRef.current) return
    // The selected session's transcript (~24 KB gzip) is only on screen in 任务: other
    // views refresh it every 5th tick (15 s) so 对话 does not re-download it every 3 s.
    let ticks = 0
    const tick = () => {
      if (document.visibilityState !== 'visible' || isLockedRef.current) return
      ticks += 1
      void refreshRef.current()
      if (viewRef.current === 'tasks' || ticks % 5 === 0) void refreshTranscriptRef.current()
    }
    const timer = window.setInterval(tick, 3_000)
    pollTimerRef.current = timer
    const onVisibilityChange = () => {
      if (document.visibilityState === 'visible' && !isLockedRef.current) {
        void refreshRef.current()
        void refreshTranscriptRef.current()
      }
    }
    document.addEventListener('visibilitychange', onVisibilityChange)
    return () => {
      window.clearInterval(timer)
      pollTimerRef.current = null
      document.removeEventListener('visibilitychange', onVisibilityChange)
    }
  }, [authenticated])

  useEffect(() => {
    const handleOnline = () => { setIsOnline(true); void refresh() }
    const handleOffline = () => setIsOnline(false)
    window.addEventListener('online', handleOnline)
    window.addEventListener('offline', handleOffline)
    return () => {
      window.removeEventListener('online', handleOnline)
      window.removeEventListener('offline', handleOffline)
    }
  }, [refresh])

  useEffect(() => {
    if (!notice) return
    const timer = window.setTimeout(() => setNotice(''), 4000)
    return () => window.clearTimeout(timer)
  }, [notice])

  useEffect(() => {
    if (!agentState.enabled || agentState.agents.length === 0) return
    const params = new URLSearchParams(window.location.search)
    const urlAgent = params.get('agent')
    if (urlAgent) {
      const match = agentState.agents.find(a => a.id === urlAgent)
      if (!match) {
        params.delete('agent')
        const search = params.toString() ? `?${params.toString()}` : ''
        const nextUrl = `${window.location.pathname}${search}${window.location.hash}`
        window.history.replaceState(window.history.state, '', nextUrl)
        const defaultAgent = agentState.agents.find(a => a.is_default) || agentState.agents[0]
        if (defaultAgent) {
          setSelectedAgentId(defaultAgent.id)
          localStorage.setItem('conveyor-agent', defaultAgent.id)
        }
        setNotice('找不到这个助手，已切换到 Conveyor')
      }
    }
  }, [agentState])

  useEffect(() => {
    void refreshTranscript()
  }, [refreshTranscript])

  const fetchApprovalInboxCount = useCallback(async () => {
    if (!system?.features?.approval_inbox || !authenticated || !token || isLockedRef.current) return
    const gen = ++approvalInboxFetchGen.current
    try {
      const res = await fetch('/api/approval-inbox', {
        headers: { Authorization: `Bearer ${token}` },
        signal: pollAbortRef.current.signal,
      })
      if (isStale(gen, approvalInboxFetchGen.current)) return
      if (!res.ok) return
      const data = await res.json()
      if (isStale(gen, approvalInboxFetchGen.current)) return
      setApprovalInboxCount(data.counts?.total ?? data.items?.length ?? 0)
    } catch {}
  }, [system?.features?.approval_inbox, authenticated, token])

  // Count reported by the Approvals panel (fresh after a decision): drop any
  // badge poll that started earlier so it cannot overwrite the new value.
  const setApprovalInboxCountFresh = useCallback((count: number) => {
    approvalInboxFetchGen.current += 1
    setApprovalInboxCount(count)
  }, [])

  useEffect(() => {
    if (!system?.features?.approval_inbox || !authenticated || isLockedRef.current || view === 'pending') return
    void fetchApprovalInboxCount()
    const timer = window.setInterval(() => {
      if (document.visibilityState === 'visible' && !isLockedRef.current) {
        void fetchApprovalInboxCount()
      }
    }, 5_000)
    approvalTimerRef.current = timer
    return () => { window.clearInterval(timer); approvalTimerRef.current = null }
  }, [fetchApprovalInboxCount, system?.features?.approval_inbox, authenticated, view])

  useEffect(() => {
    if (!authenticated || !selectedJobId) return
    let stopped = false; let controller: AbortController | null = null; let retry: number | undefined
    let refreshTimer: number | undefined
    // Historical deltas can arrive in hundreds of frames during page load.
    // Coalesce their invalidations instead of issuing seven requests per delta.
    const scheduleRefresh = () => {
      if (refreshTimer !== undefined) return
      refreshTimer = window.setTimeout(() => {
        refreshTimer = undefined
        if (!stopped) { void refresh(); void refreshTranscript() }
      }, 250)
    }
    lastSequence.current = 0; setEvents([]); setRealtimeState('connecting')
    void api<{ events: EventItem[] }>(`/api/jobs/${selectedJobId}/events`).then(({ events: initial }) => {
      if (stopped) return
      setEvents(previous => mergeJobEvents(previous, initial))
      for (const event of initial) lastSequence.current = Math.max(lastSequence.current, event.sequence)
    }).catch(reason => { if (!stopped) setError(reason instanceof Error ? reason.message : String(reason)) })

    const connect = async () => {
      const connection = new AbortController()
      controller = connection
      try {
        const response = await fetch(`/api/events/stream?job_id=${encodeURIComponent(selectedJobId)}&after=${lastSequence.current}`, {
          headers: { Authorization: `Bearer ${token}` }, signal: connection.signal,
        })
        if (!response.ok || !response.body) throw new Error('Realtime unavailable')
        if (stopped) return
        setRealtimeState('live')
        const reader = response.body.getReader(); const decoder = new TextDecoder(); let buffer = ''
        while (!stopped) {
          const { value, done } = await reader.read(); if (done) break
          buffer += decoder.decode(value, { stream: true })
          const frames = buffer.split('\n\n'); buffer = frames.pop() || ''
          for (const frame of frames) {
            const line = frame.split('\n').find(part => part.startsWith('data: ')); if (!line) continue
            const event = JSON.parse(line.slice(6)) as EventItem
            lastSequence.current = Math.max(lastSequence.current, event.sequence)
            setEvents(previous => mergeJobEvents(previous, [event]))
            if (shouldRefreshForEvent(event.kind)) {
              scheduleRefresh()
            }
          }
        }
      } catch { /* reconnect below unless the selection changed */ }
      finally { connection.abort() }
      if (!stopped) {
        setRealtimeState('reconnecting')
        retry = window.setTimeout(() => void connect(), 1500)
      }
    }
    void connect()
    return () => {
      stopped = true; controller?.abort()
      if (retry) window.clearTimeout(retry)
      if (refreshTimer !== undefined) window.clearTimeout(refreshTimer)
    }
  }, [api, authenticated, refresh, refreshTranscript, selectedJobId, token])

  // Old runs may be older than the global /api/jobs page. Their session
  // history remains available independently of global queue pagination.
  const sessionDetail = selectedSessionDetail?.id === selectedSessionId ? selectedSessionDetail : null
  const selectedJob = useMemo(
    () => (sessionDetail?.jobs || []).find(job => job.id === selectedJobId)
      || jobs.find(job => job.id === selectedJobId),
    [jobs, selectedJobId, sessionDetail],
  )
  const selectedSession = useMemo(() => sessions.find(session => session.id === selectedSessionId), [sessions, selectedSessionId])
  useEffect(() => {
    if (!selectedJob || creatingSession) return
    const matching = sessions.find(session => session.channel === selectedJob.channel
      && session.operator_id === selectedJob.operator_id
      && session.source_chat_id === selectedJob.chat_id)
    const target = matching?.id || selectedJob.chat_id
    if (agentSessionRef.current) return
    if (target && target !== selectedSessionId) setSelectedSessionId(target)
  }, [creatingSession, selectedJob, selectedSessionId, sessions])
  // Apply/Discard from Changes always targets the latest job in the active
  // session chain. When an older run is selected, its approval still belongs
  // to this session and must remain visible; matching only selectedJobId hid
  // the pending decision from the operator.
  const sessionRunIds = useMemo(() => new Set([
    ...(sessionDetail?.runs || []).map(run => run.id),
    sessionDetail?.active_refinement?.latest_queue_job_id,
    selectedSession?.active_refinement?.latest_queue_job_id,
  ].filter((id): id is string => Boolean(id))), [selectedSession, sessionDetail])
  const pendingForJob = approvals.filter(item =>
    (!item.kind || item.kind === 'job')
    && Boolean(item.job_id && (item.job_id === selectedJobId || sessionRunIds.has(item.job_id)))
  )
  const pendingToolApprovals = approvals.filter(item => item.kind === 'tool' && !isChatSessionId(item.session_id || '') && (!selectedSessionId || item.session_id === selectedSessionId))
  const runtimeOwner = runtimeOwnerFromJob(selectedJob)
  const toolEvents = useMemo(() => events.filter(item => item.kind.startsWith('tool.')), [events])
  // started / output / completed events of one call collapse into one row.
  const toolCalls = useMemo(() => groupToolCalls(toolEvents), [toolEvents])
  // The SQLite session chain is authoritative, not the selected job's old
  // events. Viewing turn 1 must not make an already-applied chain look active.
  const activeRefinement = sessionDetail?.active_refinement || selectedSession?.active_refinement || null
  const refinementTurn = activeRefinement?.turn_count || 0
  const runsNewestFirst = useMemo(() => {
    const runs = sessionDetail?.runs || []
    const at = (value?: string) => Date.parse(value || '') || 0
    return [...runs].sort((a, b) => at(b.created_at) - at(a.created_at))
  }, [sessionDetail?.runs])

  const runsAutoExpandKey = useMemo(() => {
    if (sessionDetailError) return `err:${selectedSessionId}`
    if (activeRefinement) return `refinement:${selectedSessionId}:${activeRefinement.chain_id}:${activeRefinement.turn_count}`
    const runs = sessionDetail?.runs || []
    const at = (value?: string) => Date.parse(value || '') || 0
    const latest = runs.reduce<(typeof runs)[number] | null>(
      (best, r) => (!best || at(r.created_at) > at(best.created_at) ? r : best),
      null,
    )
    // Only auto-expand when the newest run itself needs attention (ignore older failures in the list).
    if (latest && ['failed', 'interrupted', 'waiting_for_human', 'waiting_user'].includes(latest.state)) {
      return `action:${selectedSessionId}:${latest.id}:${latest.state}`
    }
    if (selectedJob && ['failed', 'interrupted', 'waiting_for_human', 'waiting_user'].includes(selectedJob.state)) {
      return `action:${selectedSessionId}:${selectedJob.id}:${selectedJob.state}`
    }
    if (pendingForJob.length > 0 || pendingToolApprovals.length > 0) {
      const ids = [...pendingForJob, ...pendingToolApprovals].map(a => a.id).join(',')
      return `approval:${selectedSessionId}:${ids}`
    }
    return null
  }, [activeRefinement, pendingForJob, pendingToolApprovals, selectedJob, selectedSessionId, sessionDetail?.runs, sessionDetailError])
  const changedFilesJob = activeRefinement
    ? (sessionDetail?.jobs?.find(job => job.id === activeRefinement.latest_queue_job_id)
      || selectedSession?.latest_job || selectedJob)
    : selectedJob
  const activeChangedFiles = changedFilesJob?.changed_files?.length || 0
  const changesJobId = changedFilesJob?.id || ''
  useEffect(() => {
    let stopped = false
    if (!authenticated || !changesJobId) { setChangesDiff(emptyChangesDiff); return }
    // Keep the old text while the same job's diff refreshes (no flicker on polls).
    setChangesDiff(previous => previous.jobId === changesJobId ? { ...previous, loading: true, failed: false } : { ...emptyChangesDiff, jobId: changesJobId, loading: true })
    void api<DiffResponse>(`/api/jobs/${encodeURIComponent(changesJobId)}/diff`)
      .then(data => { if (!stopped) setChangesDiff(changesDiffFrom(changesJobId, data)) })
      .catch(() => { if (!stopped) setChangesDiff(previous => ({ ...previous, loading: false, failed: !previous.text })) })
    return () => { stopped = true }
  }, [api, authenticated, changesJobId, changedFilesJob?.updated_at, selectedSessionId])
  const changedFiles = changedFilesJob?.changed_files || []
  const changesBusy = Boolean(changedFilesJob && !terminalJobState(changedFilesJob.state))
  // A chain only reads as "in progress" while its latest run is still going.
  // Once that run finishes, the chain is either waiting for Apply/Discard or
  // produced nothing to apply; neither is an in-progress refinement.
  const refinementRunning = Boolean(activeRefinement && changesBusy)
  const refinementAwaitingApply = Boolean(activeRefinement && !changesBusy && activeChangedFiles > 0)
  const refinementNoChanges = Boolean(activeRefinement && !changesBusy && activeChangedFiles === 0)
  const changeApprovalPending = pendingForJob.some(item => item.job_id === changesJobId)
  // What happened to the last Apply/Discard: the decision reply, or the job's own events after a reload.
  const changesEventOutcome = useMemo(() => {
    const done = [...events].reverse().find(item => item.job_id === changesJobId && (item.kind === 'apply.completed' || item.kind === 'discard.completed'))
    return done ? changesOutcome(done.kind.split('.')[0], 'accepted', String(done.payload.result || '')) : null
  }, [changesJobId, events])
  const changesOutcomeNow = changesResult?.jobId === changesJobId ? changesResult.outcome : changesEventOutcome
  const liveAssistantText = useMemo(() => {
    if (!selectedJob || terminalJobState(selectedJob.state)) return ''
    // Ordered concatenation of the deltas: a cumulative snapshot replaces what came
    // before it instead of being appended (Pi re-sends the whole answer so far).
    return streamedText(events
      .filter(item => item.kind === 'assistant.delta')
      .map(item => String(item.payload.text || '')))
  }, [events, selectedJob])
  // A failed/cancelled run that a newer run has replaced is history: it lives in the run list,
  // not in the badge or notice above the newer conversation.
  const [explicitRunId, setExplicitRunId] = useState('')
  const staleTerminalRun = useMemo(() => {
    if (!selectedJob || selectedJob.id === explicitRunId || !terminalJobState(selectedJob.state) || selectedJob.state === 'completed') return false
    const at = (value?: string) => Date.parse(value || '') || 0
    return [...(sessionDetail?.runs || []), ...(sessionDetail?.jobs || [])].some(run => run.id !== selectedJob.id && at(run.created_at) > at(selectedJob.created_at))
  }, [explicitRunId, selectedJob, sessionDetail])
  // Default to the newest run so an old failed selection does not dominate the Details panel.
  useEffect(() => {
    if (explicitRunId || !sessionDetail?.runs?.length || !staleTerminalRun || !selectedJob) return
    const at = (value?: string) => Date.parse(value || '') || 0
    const newest = sessionDetail.runs.reduce<(typeof sessionDetail.runs)[number]>(
      (best, r) => (!best || at(r.created_at) > at(best.created_at) ? r : best),
      sessionDetail.runs[0],
    )
    if (newest.id !== selectedJob.id) setSelectedJobId(newest.id)
  }, [explicitRunId, selectedJob, sessionDetail, staleTerminalRun])
  const promptAlreadyInTranscript = useMemo(() => {
    if (!selectedJob) return true
    return transcript.some(m =>
      m.job_id === selectedJob.id ||
      (m.role === 'user' && m.content.trim() === selectedJob.prompt_preview.trim())
    )
  }, [selectedJob, transcript])
  // Task runs written before the transcript kept them have no rows; show the
  // request and the run's final event from the run itself, so the session
  // still reads correctly after completion and after a reload.
  const runReplyText = useMemo(() => {
    if (!selectedJobId) return ''
    const done = [...events].reverse().find(item => item.job_id === selectedJobId && (item.kind === 'assistant.completed' || item.kind === 'assistant.failed'))
    return done ? String(done.payload.text || '') : ''
  }, [events, selectedJobId])
  const runTurnFallback = useMemo<TranscriptMessage[]>(() => {
    if (!selectedJob || selectedJob.state !== 'completed' || staleTerminalRun) return []
    if (transcript.some(m => m.job_id === selectedJob.id)) return []
    const at = selectedJob.finished_at || selectedJob.updated_at || selectedJob.created_at
    const base = { session_id: selectedSessionId, job_id: selectedJob.id, kind: 'codex', created_at: at }
    const out: TranscriptMessage[] = []
    if (!promptAlreadyInTranscript && selectedJob.prompt_preview) {
      out.push({ ...base, id: `run-${selectedJob.id}-request`, role: 'user', content: selectedJob.prompt_preview })
    }
    if (runReplyText.trim()) {
      out.push({ ...base, id: `run-${selectedJob.id}-reply`, role: 'assistant', content: runReplyText })
    }
    return out
  }, [promptAlreadyInTranscript, runReplyText, selectedJob, selectedSessionId, staleTerminalRun, transcript])

  useEffect(() => {
    const node = streamRef.current
    if (node) node.scrollTo({ top: node.scrollHeight, behavior: 'smooth' })
  }, [events.length, transcript.length, selectedJobId])

  async function openSettings(focus?: 'intent') {
    setSettingsFocus(focus ?? null)
    setSettingsOpen(true); setError('')
    try {
      const p = await api<any>('/api/config/provider')
      if (p) setProviderConfig(p.config || p)
    }
    catch (reason) { setError(reason instanceof Error ? reason.message : 'Could not load settings') }
  }

  // The draft is cleared once the server accepts it; if the run then fails, give it back.
  const lastSubmitted = useRef<{ jobId: string; prompt: string; mode: 'run' | 'fix' } | null>(null)
  useEffect(() => {
    const sent = lastSubmitted.current
    if (!sent || selectedJob?.id !== sent.jobId || selectedJob.state !== 'failed') return
    lastSubmitted.current = null
    setPrompt(current => current.trim() ? current : sent.prompt)
    setMode(sent.mode)
  }, [selectedJob])
  const coarsePointer = useMediaQuery('(pointer: coarse)')
  // A phone keyboard has no Enter key: the composer hint drops that part on narrow screens too.
  const narrowComposer = useMediaQuery('(max-width: 640px)')
  const touchComposer = coarsePointer || narrowComposer
  // N24: the newest line of this conversation. When it is a failure (a model call that could
  // not be made), the transcript shows it as an error line with 重试 beside the composer.
  const lastTranscriptMessage = transcript.length ? transcript[transcript.length - 1] : null
  const failureBesideComposer = Boolean(lastTranscriptMessage
    && (lastTranscriptMessage.kind === 'error' || lastTranscriptMessage.content.startsWith('[error]')))

  // One place sends to 任务: the composer's 发送 and the 重试 button on a failure line (N24).
  async function sendPrompt(text: string, executionOnlySend = executionOnly) {
    const body = text.trim()
    if (!body || busy) return
    setBusy(true); setError(''); setSubmitError(null)
    try {
      const result = await api<{ job_id: string; session_id?: string }>('/api/tasks', {
        method: 'POST', body: JSON.stringify({ prompt: body, mode, session_id: selectedSessionId || undefined, execution_only: executionOnlySend }),
      })
      lastSubmitted.current = result.job_id ? { jobId: result.job_id, prompt: body, mode } : null
      setPrompt('')
      setExplicitRunId('')
      setExecutionOnly(false)
      setCreatingSession(false)
      if (result.session_id) setSelectedSessionId(result.session_id)
      setSelectedJobId(result.job_id || '')
      await Promise.all([refresh(), refreshTranscript()])
    } catch (reason) {
      const message = reason instanceof Error ? reason.message : 'Submit failed'
      // The server's own reason (Chinese when it has one) belongs next to the composer,
      // not only in the banner at the top of the page (N17).
      setSubmitError(shellErrorText(message))
      setError(message)
    }
    finally { setBusy(false) }
  }
  async function submit(event: FormEvent) {
    event.preventDefault()
    await sendPrompt(prompt)
  }
  async function action(path: string, body: object = {}) {
    setBusy(true); setError('')
    const decided = path.match(/^\/api\/approvals\/([^/]+)\/(approve|reject)$/)
    if (decided) {
      const approvalId = decodeURIComponent(decided[1])
      setApprovals(prev => dropApproval(prev, approvalId))
    }
    // Invalidate a poll that started before this decision.
    refreshGen.current += 1
    try {
      const result = await api<{ job_id?: string; action?: string; status?: string; result?: string }>(path, { method: 'POST', body: JSON.stringify(body) })
      const outcome = decided && result && (result.action === 'apply' || result.action === 'discard') ? changesOutcome(result.action, result.status || '', result.result || '') : null
      if (outcome) setChangesResult({ jobId: result.job_id || '', outcome })
      await refresh(); if (decided) { void fetchApprovalInboxCount(); void refreshTranscript() }
    }
    catch (reason) {
      setError(reason instanceof Error ? reason.message : 'Action failed')
      // The optimistic drop may have been wrong (network error). Re-read.
      try { await refresh() } catch { /* status already reported */ }
    }
    finally { setBusy(false) }
  }
  async function captureHostScreen() {
    if (screenBusy || !computer?.screen_preview_enabled) return
    setScreenBusy(true); setScreenError(null)
    try {
      const result = await api<{ request: NonNullable<ComputerStatus['screen_request']> }>('/api/computer/screenshot', {
        method: 'POST', body: JSON.stringify({}),
      })
      setComputer(previous => previous ? { ...previous, screen_request: result.request } : previous)
      await refresh()
    } catch (reason) {
      setScreenError(describeFailure(reason instanceof Error ? reason.message : '', '没能请求主机截图，请稍后再试。'))
    } finally { setScreenBusy(false) }
  }
  function unlock(event: FormEvent) {
    event.preventDefault(); const value = tokenDraft.trim(); if (!value) return
    isLockedRef.current = false
    pollAbortRef.current = new AbortController()
    sessionStorage.setItem('conveyor-token', value)
    try { if (rememberToken) localStorage.setItem('conveyor-token', value); else localStorage.removeItem('conveyor-token') } catch { /* storage unavailable */ }
    // The draft stays until the server accepts it, so a rejected token can be corrected in place.
    setToken(value)
  }

  // ② 算的是「服务器上任何一个能用的对话模型」：模型设置里存下来的，或者服务器用环境
  // 变量自己配好的（GET /api/config/provider 与 /api/system/status 都会说明这件事）。
  const modelConfigured = Boolean(
    (providerConfig && providerConfig.api_key_configured && providerConfig.model)
    || providerConfig?.chat_model_configured
    || system?.features?.chat_model_configured
  )
  const workersEnabled = Boolean(system?.features?.workers)
  const hasEligibleWorker = Boolean(
    workersData?.active ||
    (Array.isArray(workersData?.workers) && workersData.workers.some((w: any) =>
      w.enabled && w.installed && w.runnable && w.auth !== 'needs_login' && w.quota?.state !== 'cooling'
    ))
  )
  // The built-in Pi has no login of its own: it works as soon as 模型设置 has a provider, so
  // checklist step ① says that instead of 「并登录」 (QA N28).
  const builtinPiInstalled = Boolean(
    Array.isArray(workersData?.workers) && workersData.workers.some((w: any) =>
      w.id === 'pi' && w.installed && w.enabled !== false
    )
  )
  // The executor checklist step ① tests: prefer the built-in Pi, else the active worker, else
  // the first installed one. Its last 测试 decides whether ① is honestly done.
  const chosenWorker: any = (() => {
    const list = Array.isArray(workersData?.workers) ? workersData.workers.filter((w: any) => w.installed) : []
    return list.find((w: any) => w.id === 'pi')
      || list.find((w: any) => w.id === workersData?.active)
      || list[0]
      || null
  })()
  const chosenExecutorCheck: any = chosenWorker?.last_check ?? null
  const executorInstalled = Boolean(chosenWorker)
  const executorTestPassed = chosenExecutorCheck
    ? chosenExecutorCheck.kind === 'unsupported' || chosenExecutorCheck.ok === true
    : false
  // Step ③ ticks from data that survives a reload (any session with messages, or a
  // job) plus the message being sent right now, so it never depends on one poll.
  const hasSentFirstMessage = Boolean(
    chatMessageSent ||
    anySessionHasMessages ||
    (sessions && sessions.length > 0 && sessions.some(s => (s.message_count || 0) > 0 || (s.job_count || 0) > 0)) ||
    (jobs && jobs.length > 0) ||
    (transcript && transcript.length > 0)
  )
  const hasNoUsableWay = Boolean(extrasLoaded && initialLoaded && !modelConfigured && (!workersEnabled || !hasEligibleWorker))
  // ① is honest: the chosen executor must be installed AND actually work (or be untestable).
  // With the 执行者 feature off the owner cannot act, so ① never blocks (today's behaviour).
  const executorStepDone = !workersEnabled || (executorInstalled && executorTestPassed)
  const onboardingStepsOpen = Boolean(extrasLoaded && (hasNoUsableWay || !executorStepDone || !modelConfigured || !hasSentFirstMessage))

  // Checklist step ① inline 测试: really call the chosen executor once (up to ~45s) and adopt the
  // fresh workers payload so the badge / step ticks without a reload.
  async function runExecutorCheck() {
    const id = chosenWorker?.id || 'pi'
    setCheckingExecutor(true)
    try {
      const res = await api<any>(`/api/workers/${encodeURIComponent(id)}/check`, { method: 'POST', body: JSON.stringify({}) })
      if (res && Array.isArray(res.workers)) setWorkersData(res)
    } catch {
      // Leave the previous state; the owner can tap 测试 again.
    } finally {
      setCheckingExecutor(false)
    }
  }

  const ONBOARDING_DISMISSED_KEY = 'conveyor-onboarding-dismissed'
  const ONBOARDING_HEALTHY_KEY = 'conveyor-onboarding-healthy'

  useEffect(() => {
    if (!initialLoaded || !extrasLoaded) return
    if (hasNoUsableWay) {
      try {
        if (localStorage.getItem(ONBOARDING_HEALTHY_KEY) === 'true') {
          localStorage.removeItem(ONBOARDING_DISMISSED_KEY)
          localStorage.removeItem(ONBOARDING_HEALTHY_KEY)
          setChecklistDismissed(false)
        }
      } catch { /* ignore */ }
    } else {
      try {
        localStorage.setItem(ONBOARDING_HEALTHY_KEY, 'true')
      } catch { /* ignore */ }
    }
  }, [hasNoUsableWay, initialLoaded, extrasLoaded])

  const handleDismissChecklist = useCallback(() => {
    setChecklistDismissed(true)
    try {
      localStorage.setItem(ONBOARDING_DISMISSED_KEY, 'true')
    } catch { /* ignore */ }
  }, [])

  // N2: when the last step finishes on this page the card is shown once more, all three ticked
  // with 「都准备好了」, so the owner actually sees ③ tick. A reload (or 关闭) hides it for good.
  // Declared above every early return: hooks must run on every render of this component.
  const stepsOpenAtLoadRef = useRef<boolean | null>(null)
  const [checklistFinished, setChecklistFinished] = useState(false)
  useEffect(() => {
    // The extras (model config, workers) load after the essentials: wait for them, otherwise
    // "were the steps open?" would be answered from data that has not arrived yet.
    if (!initialLoaded || !extrasLoaded || checklistDismissed) return
    // Whether the steps were still open when this page opened: only then is there a
    // completed state worth showing once. A page that opens already finished shows nothing.
    if (stepsOpenAtLoadRef.current === null) stepsOpenAtLoadRef.current = onboardingStepsOpen
    if (!stepsOpenAtLoadRef.current) return
    if (!onboardingStepsOpen) setChecklistFinished(true)
  }, [checklistDismissed, initialLoaded, onboardingStepsOpen])

  // 带着记住的令牌刷新时，先显示「正在打开…」；只有真的没有令牌、或者令牌被拒了，
  // 才亮出解锁表单（连同它的错误提示）。
  if (!authenticated) {
    if (checkingStoredToken) return <OpeningScreen />
    return <UnlockScreen
      tokenDraft={tokenDraft} onTokenDraftChange={value => { setTokenDraft(value); if (error) setError('') }}
      rememberToken={rememberToken} onRememberTokenChange={setRememberToken}
      error={error} canRetry={Boolean(token)} onRetry={() => { setError(''); void refresh() }}
      onSubmit={event => {
        // Submitting the same token again (e.g. after a network error) must retry, not do nothing.
        const retry = Boolean(tokenDraft.trim()) && tokenDraft.trim() === token
        setError(''); unlock(event)
        if (retry) void refresh()
      }}
    />
  }
  return <ConsoleShell
    token={token} setToken={setToken} setRememberToken={setRememberToken} agentState={agentState}
    selectedAgentId={selectedAgentId} setSelectedAgentId={setSelectedAgentId} conversationSession={conversationSession} setConversationSession={setConversationSession}
    conversationSessionRef={conversationSessionRef} agentDialog={agentDialog} setAgentDialog={setAgentDialog} agentTab={agentTab}
    setAgentTab={setAgentTab} selectedAgent={selectedAgent} setAuthenticated={setAuthenticated} sessions={sessions}
    selectedSessionId={selectedSessionId} selectedJobId={selectedJobId} setSelectedJobId={setSelectedJobId} creatingSession={creatingSession}
    setCreatingSession={setCreatingSession} transcript={transcript} sessionDetailError={sessionDetailError} transcriptError={transcriptError}
    events={events} nodes={nodes} system={system} computer={computer}
    changesDiff={changesDiff} setChangesResult={setChangesResult} prompt={prompt} setPrompt={setPrompt}
    mode={mode} setMode={setMode} executionOnly={executionOnly} setExecutionOnly={setExecutionOnly}
    busy={busy} error={error} setError={setError} submitError={submitError}
    setSubmitError={setSubmitError} settingsOpen={settingsOpen} setSettingsOpen={setSettingsOpen} settingsFocus={settingsFocus}
    setSettingsFocus={setSettingsFocus} screenBusy={screenBusy} screenError={screenError} providerConfig={providerConfig}
    setProviderConfig={setProviderConfig} workersData={workersData} checkingExecutor={checkingExecutor} checklistDismissed={checklistDismissed}
    view={view} setView={setView} historyModeRef={historyModeRef} setInboxUnread={setInboxUnread}
    setBrowserPending={setBrowserPending} setGoalsWaiting={setGoalsWaiting} setSupervisorRepos={setSupervisorRepos} setSupervisorRefreshNonce={setSupervisorRefreshNonce}
    chatDraft={chatDraft} setChatDraft={setChatDraft} chatOpenRequest={chatOpenRequest} setChatOpenRequest={setChatOpenRequest}
    supervisorNavRequest={supervisorNavRequest} setSupervisorNavRequest={setSupervisorNavRequest} setChatMessageSent={setChatMessageSent} realtimeState={realtimeState}
    streamRef={streamRef} moreSheetOpen={moreSheetOpen} setMoreSheetOpen={setMoreSheetOpen} sessionsDrawerOpen={sessionsDrawerOpen}
    setSessionsDrawerOpen={setSessionsDrawerOpen} contextDrawerOpen={contextDrawerOpen} setContextDrawerOpen={setContextDrawerOpen} narrowViewport={narrowViewport}
    wideViewport={wideViewport} contextPref={contextPref} setContextPref={setContextPref} chatContextPref={chatContextPref}
    setChatContextPref={setChatContextPref} navMenuOpen={navMenuOpen} setNavMenuOpen={setNavMenuOpen} lockConfirmOpen={lockConfirmOpen}
    setLockConfirmOpen={setLockConfirmOpen} syncStale={syncStale} isOnline={isOnline} initialLoaded={initialLoaded}
    pollFailed={pollFailed} notice={notice} setNotice={setNotice} pollAbortRef={pollAbortRef}
    isLockedRef={isLockedRef} pollTimerRef={pollTimerRef} approvalTimerRef={approvalTimerRef} inboxTimerRef={inboxTimerRef}
    goalsTimerRef={goalsTimerRef} staleTimerRef={staleTimerRef} navMoreRef={navMoreRef} moreSheetRef={moreSheetRef}
    drawerOpenerRef={drawerOpenerRef} sessionsDrawerRef={sessionsDrawerRef} contextDrawerRef={contextDrawerRef} moreButtonRef={moreButtonRef}
    mobileUiOn={mobileUiOn} navItems={navItems} shortcutViewsRef={shortcutViewsRef} areaNav={areaNav}
    openArea={openArea} deciderIssue={deciderIssue} hasRunningGoal={hasRunningGoal} recentProjectName={recentProjectName}
    selectSession={selectSession} sidebarSessions={sidebarSessions} sidebarActiveId={sidebarActiveId} openConversation={openConversation}
    api={api} archiveSession={archiveSession} refresh={refresh} handleChatSessionChange={handleChatSessionChange}
    refreshTranscript={refreshTranscript} fetchApprovalInboxCount={fetchApprovalInboxCount} setApprovalInboxCountFresh={setApprovalInboxCountFresh} sessionDetail={sessionDetail}
    selectedJob={selectedJob} selectedSession={selectedSession} pendingForJob={pendingForJob} pendingToolApprovals={pendingToolApprovals}
    runtimeOwner={runtimeOwner} toolCalls={toolCalls} activeRefinement={activeRefinement} refinementTurn={refinementTurn}
    runsNewestFirst={runsNewestFirst} runsAutoExpandKey={runsAutoExpandKey} changedFilesJob={changedFilesJob} activeChangedFiles={activeChangedFiles}
    changesJobId={changesJobId} changedFiles={changedFiles} changesBusy={changesBusy} refinementRunning={refinementRunning}
    refinementAwaitingApply={refinementAwaitingApply} refinementNoChanges={refinementNoChanges} changeApprovalPending={changeApprovalPending} changesOutcomeNow={changesOutcomeNow}
    liveAssistantText={liveAssistantText} setExplicitRunId={setExplicitRunId} staleTerminalRun={staleTerminalRun} promptAlreadyInTranscript={promptAlreadyInTranscript}
    runTurnFallback={runTurnFallback} openSettings={openSettings} coarsePointer={coarsePointer} touchComposer={touchComposer}
    failureBesideComposer={failureBesideComposer} sendPrompt={sendPrompt} submit={submit} action={action}
    captureHostScreen={captureHostScreen} modelConfigured={modelConfigured} workersEnabled={workersEnabled} builtinPiInstalled={builtinPiInstalled}
    chosenExecutorCheck={chosenExecutorCheck} executorInstalled={executorInstalled} hasSentFirstMessage={hasSentFirstMessage} onboardingStepsOpen={onboardingStepsOpen}
    runExecutorCheck={runExecutorCheck} handleDismissChecklist={handleDismissChecklist} stepsOpenAtLoadRef={stepsOpenAtLoadRef} checklistFinished={checklistFinished}
  />
}
