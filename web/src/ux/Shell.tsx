import { FormEvent, Suspense, lazy, useCallback, useRef, useState, type RefObject, type SetStateAction } from 'react'
import { ChatPanel, type ChatPanelProps } from '../components/ChatPanel'
import { AgentWorkspace } from '../components/AgentWorkspace'
import { ConversationList, type ConversationRow } from '../components/ConversationList'
import { FormattedText } from '../components/FormattedText'
import { PwaNotifications } from '../components/PwaNotifications'
import { leavePwa } from '../pwa'
import { AgentLibrary } from '../components/AgentLibrary'
import { AgentAvatar, AgentDialog, AgentList, agentTag, relativeTime, type Agent, type AgentDraft } from '../components/AgentList'
import { RuntimeOwnerCard } from '../components/RuntimeOwnerCard'
import { TranscriptPanel } from '../components/TranscriptPanel'
import { terminalJobState, type TranscriptMessage } from '../runtime'
import type { JobEvent as EventItem } from '../jobEvents'
import type { ApiCall } from '../http/request'
import { AREA_ICONS, AREA_LABELS, CONNECTION_LABELS, LockConfirmDialog, SETTINGS_GROUPS, SHORTCUT_PREFIX, ShellIcon, VIEW_AREA, VIEW_DESCRIPTIONS, VIEW_LABELS, VIEW_SUBTITLES, shellErrorText, type ConnectionState, type ShellArea, type ShellView } from './shellNav'
import { ChangedFileList, ClampedText, DiffBody, DiffStat, ToolCallCard } from '../components/TaskParts'
import { SetupChecklist } from '../components/SetupChecklist'
import { describeJobError, durationText, eventKindLabel, expiryText, modeLabel, nodeStatusLabel, nodeTypeLabel, toolDisplayName, type ChangesOutcome, type ToolCall } from '../taskText'
import { formatTime, forgetToken, hostScreenRequestDetail, hostScreenRequestLabel, hostScreenRequestPending, isChatSessionId, isSupervisorWorktreeSessionId, sessionLabel, sessionListTitle, stateLabel, type ActiveRefinement, type Approval, type ComputerStatus, type Job, type NodeInfo, type ProviderConfig, type RunSummary, type Session, type SessionDetail, type SystemStatus } from './consoleModel'
import { AuthenticatedImage, ContextSection, Empty, KeyValue, ProviderSettings, StatusBadge } from './lateConsole'
import { WorkFrame, WorkList } from '../components/WorkList'

const SupervisorWorkspace = lazy(() => import('../components/SupervisorWorkspace'))
const InboxPanel = lazy(() => import('../components/InboxPanel').then(m => ({ default: m.InboxPanel })))
const MemoryPanel = lazy(() => import('../components/MemoryPanel').then(m => ({ default: m.MemoryPanel })))
const SkillsPanel = lazy(() => import('../components/SkillsPanel').then(m => ({ default: m.SkillsPanel })))
const WorkflowPanel = lazy(() => import('../components/WorkflowPanel').then(m => ({ default: m.WorkflowPanel })))
const ConnectorsPanel = lazy(() => import('../components/ConnectorsPanel').then(m => ({ default: m.ConnectorsPanel })))
const SecretsPanel = lazy(() => import('../components/SecretsPanel').then(m => ({ default: m.SecretsPanel })))
const WorkersPanel = lazy(() => import('../components/WorkersPanel').then(m => ({ default: m.WorkersPanel })))
const PendingPanel = lazy(() => import('../components/PendingPanel').then(m => ({ default: m.PendingPanel })))
const BrowserApprovalsPanel = lazy(() => import('../components/BrowserApprovalsPanel').then(m => ({ default: m.BrowserApprovalsPanel })))
const TeammatePanel = lazy(() => import('../components/TeammatePanel').then(m => ({ default: m.TeammatePanel })))
const LiveScreenPanel = lazy(() => import('../components/LiveScreenPanel').then(m => ({ default: m.LiveScreenPanel })))

type ConsoleShellProps = {
  token: string
  setToken: (value: SetStateAction<string>) => void
  setRememberToken: (value: SetStateAction<boolean>) => void
  agentState: { enabled: boolean; agents: Agent[]; }
  selectedAgentId: string
  setSelectedAgentId: (value: SetStateAction<string>) => void
  conversationSession: string
  setConversationSession: (value: SetStateAction<string>) => void
  conversationSessionRef: RefObject<string>
  agentDialog: { agent?: Agent; } | null
  setAgentDialog: (value: SetStateAction<{ agent?: Agent; } | null>) => void
  agentTab: "computer" | "details" | "library"
  setAgentTab: (value: SetStateAction<"computer" | "details" | "library">) => void
  selectedAgent: Agent | undefined
  setAuthenticated: (value: SetStateAction<boolean>) => void
  sessions: Session[]
  selectedSessionId: string
  selectedJobId: string
  setSelectedJobId: (value: SetStateAction<string>) => void
  creatingSession: boolean
  setCreatingSession: (value: SetStateAction<boolean>) => void
  transcript: TranscriptMessage[]
  sessionDetailError: string
  transcriptError: boolean
  events: EventItem[]
  nodes: NodeInfo[]
  system: SystemStatus | null
  computer: ComputerStatus | null
  changesDiff: { jobId: string; text: string; loading: boolean; failed: boolean; additions: number; deletions: number; files: Record<string, { additions: number; deletions: number; }>; }
  setChangesResult: (value: SetStateAction<{ jobId: string; outcome: ChangesOutcome; } | null>) => void
  prompt: string
  setPrompt: (value: SetStateAction<string>) => void
  mode: "fix" | "run"
  setMode: (value: SetStateAction<"fix" | "run">) => void
  executionOnly: boolean
  setExecutionOnly: (value: SetStateAction<boolean>) => void
  busy: boolean
  error: string
  setError: (value: SetStateAction<string>) => void
  submitError: { text: string; detail?: string; } | null
  setSubmitError: (value: SetStateAction<{ text: string; detail?: string; } | null>) => void
  settingsOpen: boolean
  setSettingsOpen: (value: SetStateAction<boolean>) => void
  settingsFocus: "intent" | null
  setSettingsFocus: (value: SetStateAction<"intent" | null>) => void
  screenBusy: boolean
  screenError: { text: string; detail?: string; } | null
  providerConfig: ProviderConfig | null
  setProviderConfig: (value: SetStateAction<ProviderConfig | null>) => void
  workersData: any
  checkingExecutor: boolean
  checklistDismissed: boolean
  view: "browser" | "chat" | "code" | "connectors" | "memory" | "pending" | "secrets" | "skills" | "tasks" | "teammate" | "workers" | "workflows"
  setView: (value: SetStateAction<ShellView>) => void
  historyModeRef: RefObject<"push" | "replace">
  setInboxUnread: (value: SetStateAction<number>) => void
  setBrowserPending: (value: SetStateAction<number>) => void
  setGoalsWaiting: (value: SetStateAction<number>) => void
  setSupervisorRepos: (value: SetStateAction<{ id?: string; name?: string; archived_at?: string | null; updated_at?: string; created_at?: string; }[]>) => void
  setSupervisorRefreshNonce: (value: SetStateAction<number>) => void
  chatDraft: string
  setChatDraft: (value: SetStateAction<string>) => void
  chatOpenRequest: { id: string; nonce: number; } | null
  setChatOpenRequest: (value: SetStateAction<{ id: string; nonce: number; } | null>) => void
  supervisorNavRequest: { nonce: number; repoId: string; worktreeId?: string; tab?: 'goals' | 'workspace'; goalOutcome?: string; goalId?: string; showChanges?: boolean; } | null
  setSupervisorNavRequest: (value: SetStateAction<{ nonce: number; repoId: string; worktreeId?: string; tab?: 'goals' | 'workspace'; goalOutcome?: string; goalId?: string; showChanges?: boolean; } | null>) => void
  setChatMessageSent: (value: SetStateAction<boolean>) => void
  realtimeState: "connecting" | "live" | "reconnecting"
  streamRef: RefObject<HTMLDivElement | null>
  moreSheetOpen: boolean
  setMoreSheetOpen: (value: SetStateAction<boolean>) => void
  sessionsDrawerOpen: boolean
  setSessionsDrawerOpen: (value: SetStateAction<boolean>) => void
  contextDrawerOpen: boolean
  setContextDrawerOpen: (value: SetStateAction<boolean>) => void
  narrowViewport: boolean
  wideViewport: boolean
  contextPref: "closed" | "open" | null
  setContextPref: (value: SetStateAction<"closed" | "open" | null>) => void
  chatContextPref: "closed" | "open" | null
  setChatContextPref: (value: SetStateAction<"closed" | "open" | null>) => void
  navMenuOpen: boolean
  setNavMenuOpen: (value: SetStateAction<boolean>) => void
  lockConfirmOpen: boolean
  setLockConfirmOpen: (value: SetStateAction<boolean>) => void
  syncStale: boolean
  isOnline: boolean
  initialLoaded: boolean
  pollFailed: boolean
  notice: string
  setNotice: (value: SetStateAction<string>) => void
  pollAbortRef: RefObject<AbortController>
  isLockedRef: RefObject<boolean>
  pollTimerRef: RefObject<number | null>
  approvalTimerRef: RefObject<number | null>
  inboxTimerRef: RefObject<number | null>
  goalsTimerRef: RefObject<number | null>
  staleTimerRef: RefObject<number | null>
  navMoreRef: RefObject<HTMLDivElement | null>
  moreSheetRef: RefObject<HTMLDivElement | null>
  drawerOpenerRef: RefObject<HTMLElement | null>
  sessionsDrawerRef: RefObject<HTMLElement | null>
  contextDrawerRef: RefObject<HTMLElement | null>
  moreButtonRef: RefObject<HTMLButtonElement | null>
  mobileUiOn: boolean
  navItems: { view: ShellView; area: ShellArea; badge?: number; badgeLabel?: string; }[]
  shortcutViewsRef: RefObject<ShellView[]>
  areaNav: { area: "chat" | "pending" | "work"; items: { view: ShellView; area: ShellArea; badge?: number; badgeLabel?: string; }[]; badge: number; badgeLabel: string | undefined; }[]
  openArea: (area: ShellArea) => void
  deciderIssue: string
  hasRunningGoal: boolean
  recentProjectName: string
  selectSession: (sessionId: string, jobId?: string) => void
  sidebarSessions: Session[]
  sidebarActiveId: string
  openConversation: (session: Session) => void
  api: ApiCall
  archiveSession: (sessionId: string) => Promise<void>
  refresh: () => Promise<void>
  handleChatSessionChange: (sessionId: string) => void
  refreshTranscript: () => Promise<void>
  fetchApprovalInboxCount: () => Promise<void>
  setApprovalInboxCountFresh: (count: number) => void
  sessionDetail: SessionDetail | null
  selectedJob: Job | undefined
  selectedSession: Session | undefined
  pendingForJob: Approval[]
  pendingToolApprovals: Approval[]
  runtimeOwner: { id: string | null; boundAt?: string | null; }
  toolCalls: ToolCall[]
  activeRefinement: ActiveRefinement | null
  refinementTurn: number
  runsNewestFirst: RunSummary[]
  runsAutoExpandKey: string | null
  changedFilesJob: Job | undefined
  activeChangedFiles: number
  changesJobId: string
  changedFiles: { status: string; path: string; }[]
  changesBusy: boolean
  refinementRunning: boolean
  refinementAwaitingApply: boolean
  refinementNoChanges: boolean
  changeApprovalPending: boolean
  changesOutcomeNow: ChangesOutcome | null
  liveAssistantText: string
  setExplicitRunId: (value: SetStateAction<string>) => void
  staleTerminalRun: boolean
  promptAlreadyInTranscript: boolean
  runTurnFallback: TranscriptMessage[]
  openSettings: (focus?: 'intent') => Promise<void>
  coarsePointer: boolean
  touchComposer: boolean
  failureBesideComposer: boolean
  sendPrompt: (text: string, executionOnlySend?: boolean) => Promise<void>
  submit: (event: FormEvent) => Promise<void>
  action: (path: string, body?: object) => Promise<void>
  captureHostScreen: () => Promise<void>
  modelConfigured: boolean
  workersEnabled: boolean
  builtinPiInstalled: boolean
  chosenExecutorCheck: any
  executorInstalled: boolean
  hasSentFirstMessage: boolean
  onboardingStepsOpen: boolean
  runExecutorCheck: () => Promise<void>
  handleDismissChecklist: () => void
  stepsOpenAtLoadRef: RefObject<boolean | null>
  checklistFinished: boolean
}

export function ConsoleShell({
    token,
    setToken,
    setRememberToken,
    agentState,
    selectedAgentId,
    setSelectedAgentId,
    conversationSession,
    setConversationSession,
    conversationSessionRef,
    agentDialog,
    setAgentDialog,
    agentTab,
    setAgentTab,
    selectedAgent,
    setAuthenticated,
    sessions,
    selectedSessionId,
    selectedJobId,
    setSelectedJobId,
    creatingSession,
    setCreatingSession,
    transcript,
    sessionDetailError,
    transcriptError,
    events,
    nodes,
    system,
    computer,
    changesDiff,
    setChangesResult,
    prompt,
    setPrompt,
    mode,
    setMode,
    executionOnly,
    setExecutionOnly,
    busy,
    error,
    setError,
    submitError,
    setSubmitError,
    settingsOpen,
    setSettingsOpen,
    settingsFocus,
    setSettingsFocus,
    screenBusy,
    screenError,
    providerConfig,
    setProviderConfig,
    workersData,
    checkingExecutor,
    checklistDismissed,
    view,
    setView,
    historyModeRef,
    setInboxUnread,
    setBrowserPending,
    setGoalsWaiting,
    setSupervisorRepos,
    setSupervisorRefreshNonce,
    chatDraft,
    setChatDraft,
    chatOpenRequest,
    setChatOpenRequest,
    supervisorNavRequest,
    setSupervisorNavRequest,
    setChatMessageSent,
    realtimeState,
    streamRef,
    moreSheetOpen,
    setMoreSheetOpen,
    sessionsDrawerOpen,
    setSessionsDrawerOpen,
    contextDrawerOpen,
    setContextDrawerOpen,
    narrowViewport,
    wideViewport,
    contextPref,
    setContextPref,
    chatContextPref,
    setChatContextPref,
    navMenuOpen,
    setNavMenuOpen,
    lockConfirmOpen,
    setLockConfirmOpen,
    syncStale,
    isOnline,
    initialLoaded,
    pollFailed,
    notice,
    setNotice,
    pollAbortRef,
    isLockedRef,
    pollTimerRef,
    approvalTimerRef,
    inboxTimerRef,
    goalsTimerRef,
    staleTimerRef,
    navMoreRef,
    moreSheetRef,
    drawerOpenerRef,
    sessionsDrawerRef,
    contextDrawerRef,
    moreButtonRef,
    mobileUiOn,
    navItems,
    shortcutViewsRef,
    areaNav,
    openArea,
    deciderIssue,
    hasRunningGoal,
    recentProjectName,
    selectSession,
    sidebarSessions,
    sidebarActiveId,
    openConversation,
    api,
    archiveSession,
    refresh,
    handleChatSessionChange,
    refreshTranscript,
    fetchApprovalInboxCount,
    setApprovalInboxCountFresh,
    sessionDetail,
    selectedJob,
    selectedSession,
    pendingForJob,
    pendingToolApprovals,
    runtimeOwner,
    toolCalls,
    activeRefinement,
    refinementTurn,
    runsNewestFirst,
    runsAutoExpandKey,
    changedFilesJob,
    activeChangedFiles,
    changesJobId,
    changedFiles,
    changesBusy,
    refinementRunning,
    refinementAwaitingApply,
    refinementNoChanges,
    changeApprovalPending,
    changesOutcomeNow,
    liveAssistantText,
    setExplicitRunId,
    staleTerminalRun,
    promptAlreadyInTranscript,
    runTurnFallback,
    openSettings,
    coarsePointer,
    touchComposer,
    failureBesideComposer,
    sendPrompt,
    submit,
    action,
    captureHostScreen,
    modelConfigured,
    workersEnabled,
    builtinPiInstalled,
    chosenExecutorCheck,
    executorInstalled,
    hasSentFirstMessage,
    onboardingStepsOpen,
    runExecutorCheck,
    handleDismissChecklist,
    stepsOpenAtLoadRef,
    checklistFinished,
}: ConsoleShellProps) {
  const [workflowFocusId, setWorkflowFocusId] = useState('')
  const rememberConversation = (sessionId: string) => {
    conversationSessionRef.current = sessionId
    setConversationSession(sessionId)
    try { sessionStorage.setItem('conveyor-open-conversation', sessionId) } catch { /* storage unavailable */ }
  }
  const selectAgent = (agent: Agent) => {
    rememberConversation(agent.session_id)
    setSelectedAgentId(agent.id)
    localStorage.setItem('conveyor-agent', agent.id)
    selectSession(agent.session_id)
    setView('chat')
    setSessionsDrawerOpen(false)
  }
  const chooseConversation = (row: ConversationRow) => {
    rememberConversation(row.session_id)
    setSelectedAgentId(row.agent_id)
    try { localStorage.setItem('conveyor-agent', row.agent_id) } catch { /* storage unavailable */ }
    selectSession(row.session_id)
    setView('chat')
    setSessionsDrawerOpen(false)
  }
  // A conversation found by 记忆 → 「搜索过去的对话」 opens where the 对话 / 任务 lists
  // would open it: an agent's conversation on its 对话 page, a web chat in 对话,
  // anything else (task runs, Telegram, 飞书) in 任务.
  const openSearchedSession = (sessionId: string) => {
    if (!sessionId) return
    historyModeRef.current = 'push'
    if (isSupervisorWorktreeSessionId(sessionId)) { setView('code'); return }
    const agent = agentState.enabled ? agentState.agents.find(item => item.session_id === sessionId) : undefined
    if (agent) { selectAgent(agent); return }
    if (isChatSessionId(sessionId) && !agentState.enabled) {
      setChatOpenRequest(previous => ({ id: sessionId, nonce: (previous?.nonce ?? 0) + 1 }))
      setView('chat')
      return
    }
    const known = sessions.find(item => item.id === sessionId)
    selectSession(sessionId, known?.latest_job?.id)
    setView('tasks')
  }
  const saveAgent = async (draft: AgentDraft, agent?: Agent) => {
    const saved = await api<Agent>(agent ? `/api/agents/${encodeURIComponent(agent.id)}` : '/api/agents', {
      method: agent ? 'PUT' : 'POST', json: draft,
    })
    if (saved && !agent) { setSelectedAgentId(saved.id); localStorage.setItem('conveyor-agent', saved.id); selectSession(saved.session_id); setView('chat') }
    await refresh()
  }
  const archiveAgent = async (agent: Agent) => {
    await api(`/api/agents/${encodeURIComponent(agent.id)}`, { method: 'DELETE' })
    if (selectedAgentId === agent.id) { setSelectedAgentId(''); localStorage.removeItem('conveyor-agent') }
    await refresh()
  }
  function lock() {
    isLockedRef.current = true
    pollAbortRef.current.abort()
    pollAbortRef.current = new AbortController()

    if (pollTimerRef.current !== null) { window.clearInterval(pollTimerRef.current); pollTimerRef.current = null }
    if (approvalTimerRef.current !== null) { window.clearInterval(approvalTimerRef.current); approvalTimerRef.current = null }
    if (inboxTimerRef.current !== null) { window.clearInterval(inboxTimerRef.current); inboxTimerRef.current = null }
    if (goalsTimerRef.current !== null) { window.clearInterval(goalsTimerRef.current); goalsTimerRef.current = null }
    if (staleTimerRef.current !== null) { window.clearTimeout(staleTimerRef.current); staleTimerRef.current = null }

    // With PWA disabled, locking retains exactly the legacy console behaviour.
    if (system?.features?.pwa) void leavePwa(token).catch(() => undefined)
    forgetToken(); sessionStorage.removeItem('conveyor-token')
    setToken(''); setAuthenticated(false); setRememberToken(false)
  }

  const showChecklist = initialLoaded && !checklistDismissed
    && (onboardingStepsOpen || (checklistFinished && stepsOpenAtLoadRef.current === true))

  const checklistNode = showChecklist ? (
    <SetupChecklist
      workersEnabled={workersEnabled}
      builtinPiInstalled={builtinPiInstalled}
      executorInstalled={executorInstalled}
      executorCheck={chosenExecutorCheck}
      checkingExecutor={checkingExecutor}
      modelConfigured={modelConfigured}
      hasSentFirstMessage={hasSentFirstMessage}
      allDone={checklistFinished}
      onNavigateWorkers={() => {
        historyModeRef.current = 'push'
        setView('workers')
      }}
      onOpenSettings={() => void openSettings()}
      onRunExecutorCheck={() => void runExecutorCheck()}
      onDismiss={handleDismissChecklist}
    />
  ) : null

  const conversationProps: ChatPanelProps = {
    token, active: view === 'chat',
    onPrepareTask: suggestion => {
      selectSession(suggestion.session_id)
      setCreatingSession(true)
      setPrompt(suggestion.prompt)
      setMode('run')
      setExecutionOnly(true)
      setView('tasks')
    },
    onApprovalDecided: () => { void refresh(); void fetchApprovalInboxCount() },
    onSessionChange: handleChatSessionChange, initialInput: chatDraft,
    onInitialInputConsumed: () => setChatDraft(''),
    // A 会话 sidebar row in 对话 asks the panel to open that conversation.
    openSessionRequest: chatOpenRequest,
    // Sending from 对话 counts as the first message immediately (step ③ of the checklist).
    onMessageSent: () => setChatMessageSent(true),
    setupChecklist: view === 'chat' ? checklistNode : undefined,
    // A failed turn whose explanation points at 模型设置 can open that dialog in one tap.
    onOpenModelSettings: () => void openSettings(),
    // An intent-decider notice can jump straight to the 理解指令 section inside 模型设置.
    onOpenIntentSettings: () => void openSettings('intent'),
    onOpenSupervisorProject: (req) => {
      if (req.repoId) {
        try {
          localStorage.setItem('conveyor-supervisor-context-v1', JSON.stringify({
            repoId: req.repoId,
            worktreeId: req.worktreeId || '',
          }))
        } catch {
          // ignore storage unavailability
        }
      }
      setSupervisorNavRequest(prev => ({
        nonce: Math.max(Date.now(), (prev?.nonce ?? 0) + 1),
        repoId: req.repoId,
        worktreeId: req.worktreeId,
        tab: req.tab,
        goalOutcome: req.goalOutcome,
        goalId: req.goalId,
        showChanges: req.showChanges,
      }))
      historyModeRef.current = 'push'
      setView('code')
    },
    onOpenWorkers: () => {
      historyModeRef.current = 'push'
      setView('workers')
    },
    recentProjectName,
    hasRunningGoal,
    onSupervisorActivity: () => setSupervisorRefreshNonce(n => n + 1),
  }

  const supervisorOpenedRepoRef = useRef('')
  const handleSupervisorNavHandled = useCallback((nonce: number) => {
    setSupervisorNavRequest(prev => (prev && prev.nonce === nonce ? null : prev))
  }, [setSupervisorNavRequest])

  // Shell values for this render: right panel, connection, navigation groups and header text.
  const contextAvailable = view === 'chat' || view === 'tasks'
  const contextPanelOpen = view === 'chat'
    ? chatContextPref === 'open'
    : (contextPref ? contextPref === 'open' : wideViewport)
  const contextShown = contextAvailable && contextPanelOpen
  const toggleContextPanel = (event: React.MouseEvent<HTMLButtonElement>) => {
    if (narrowViewport) { drawerOpenerRef.current = event.currentTarget; setSessionsDrawerOpen(false); setContextDrawerOpen(true); return }
    const next = contextPanelOpen ? 'closed' : 'open'
    if (view === 'chat') {
      setChatContextPref(next)
      try { localStorage.setItem('conveyor-chat-context-panel', next) } catch { /* storage unavailable */ }
      return
    }
    setContextPref(next)
    try { localStorage.setItem('conveyor-context-panel', next) } catch { /* storage unavailable */ }
  }
  const openAgentDrawer = (event: React.MouseEvent<HTMLButtonElement>) => {
    drawerOpenerRef.current = event.currentTarget
    setContextDrawerOpen(false)
    setSessionsDrawerOpen(true)
  }
  // Close button of the phone 助手 / 会话 drawer; it sits in the list heading (hidden on desktop).
  const listDrawerClose = <button type="button" className="drawer-close-btn" aria-label="关闭" onClick={() => setSessionsDrawerOpen(false)}>×</button>
  const connection: ConnectionState = !isOnline
    ? 'offline'
    : !initialLoaded
      ? (pollFailed ? 'reconnecting' : 'connecting')
      : (pollFailed || syncStale)
        ? 'reconnecting'
        : (selectedJobId && realtimeState !== 'live')
          ? realtimeState
          : 'live'
  const runningCount = system?.queue.states.running || 0
  const errorMessage = error ? shellErrorText(error) : null
  const currentArea = VIEW_AREA[view]
  const settingsNav = navItems.filter(item => item.area === 'settings')
  const settingsGroups = SETTINGS_GROUPS
    .map(group => ({ label: group.label, items: settingsNav.filter(item => group.views.includes(item.view)) }))
    .filter(group => group.items.length > 0)
  const activeSettingsItem = settingsNav.find(item => item.view === view)
  // The pages of the current area, as tabs under the page title (none for 对话).
  // 工作 is one list. 项目 / 任务 / 工作流 stay as hashes that select a row, not as tabs.
  const areaTabs = currentArea === 'chat' || currentArea === 'work' ? [] : navItems.filter(item => item.area === currentArea)
  const badgeText = (count: number) => count > 99 ? '99+' : String(count)
  const shortcutLabel = (target: ShellView) => {
    const index = shortcutViewsRef.current.indexOf(target)
    return index >= 0 ? `${SHORTCUT_PREFIX}${index + 1}` : ''
  }
  const navButton = (item: (typeof navItems)[number], inMenu = false) => {
    const shortcut = shortcutLabel(item.view)
    const titleId = inMenu ? `shell-nav-item-${item.view}-title` : undefined
    const descId = inMenu ? `shell-nav-item-${item.view}-desc` : undefined
    return <button key={item.view} type="button"
      className={`shell-nav-item ${inMenu ? 'shell-nav-item--menu' : ''} ${view === item.view ? 'active' : ''}`}
      aria-current={view === item.view ? 'page' : undefined}
      aria-labelledby={titleId}
      aria-describedby={descId}
      title={shortcut ? `${VIEW_LABELS[item.view]}（${shortcut}）` : VIEW_LABELS[item.view]}
      onClick={() => { setView(item.view); setNavMenuOpen(false) }}>
      {inMenu ? (
        <>
          <span className="shell-nav-menu-icon"><ShellIcon name={item.view} size={16} /></span>
          <span className="shell-nav-menu-copy">
            <span className="shell-nav-menu-head">
              <span id={titleId} className="shell-nav-menu-title">{VIEW_LABELS[item.view]}</span>
              {item.badge ? <span className="shell-nav-badge" role={item.badgeLabel ? 'img' : undefined} aria-label={item.badgeLabel}>{item.badge > 99 ? '99+' : item.badge}</span> : null}
              {shortcut && <kbd aria-hidden="true">{shortcut}</kbd>}
            </span>
            <span id={descId} className="shell-nav-menu-desc">{VIEW_DESCRIPTIONS[item.view]}</span>
          </span>
        </>
      ) : (
        <>
          <span>{VIEW_LABELS[item.view]}</span>
          {item.badge ? <span className="shell-nav-badge" role={item.badgeLabel ? 'img' : undefined} aria-label={item.badgeLabel}>{item.badge > 99 ? '99+' : item.badge}</span> : null}
        </>
      )}
    </button>
  }
  const agentRole = selectedAgent ? [selectedAgent.is_default ? '默认助手' : '助手', agentTag(selectedAgent)].filter(Boolean).join(' · ') : ''
  const scopedAgent = selectedAgent && !selectedAgent.is_default ? selectedAgent : undefined
  const taskTitle = (selectedSession?.title && selectedSession.title !== '新会话' ? selectedSession.title : '')
    || selectedSession?.latest_job?.prompt_preview?.trim() || selectedJob?.prompt_preview?.trim() || '新会话'
  const headerTitle = view === 'chat' ? (selectedAgent?.name || VIEW_LABELS.chat)
    : view === 'tasks' ? (executionOnly ? '继续聊天任务' : creatingSession ? '新会话' : taskTitle)
    : VIEW_LABELS[view]
  const headerSubtitle = view === 'chat' && agentRole ? agentRole
    : view === 'memory' && scopedAgent ? `${scopedAgent.name} 长期记住的信息`
    : VIEW_SUBTITLES[view]

  return <main className={`app-shell ${mobileUiOn ? 'mobile-ui' : ''}`} data-view={view}>
    <header className="topbar">
      <div className="brand"><span className="brand-mark small">C</span><div><strong>Conveyor</strong><small>控制台</small></div></div>
      <nav className="shell-nav" aria-label="主导航">
        <div className="shell-nav-group">{areaNav.map(entry => (
          <button key={entry.area} type="button"
            className={`shell-nav-item ${currentArea === entry.area ? 'active' : ''}`}
            aria-current={currentArea === entry.area ? 'page' : undefined}
            title={entry.items.map(item => VIEW_LABELS[item.view]).join(' · ')}
            onClick={() => { openArea(entry.area); setNavMenuOpen(false) }}>
            <span>{AREA_LABELS[entry.area]}</span>
            {entry.badge ? <span className="shell-nav-badge" role={entry.badgeLabel ? 'img' : undefined} aria-label={entry.badgeLabel}>{badgeText(entry.badge)}</span> : null}
          </button>
        ))}</div>
      </nav>
      <div className="top-actions">
        {system?.features?.pwa && <PwaNotifications token={token} />}
        <div className={`top-status ${deciderIssue ? 'has-config-issue' : ''}`} data-connection={connection}
          title={`${connection === 'live' ? '已连接服务器' : connection === 'connecting' ? '正在连接实时进度' : connection === 'offline' ? '网络已断开' : '连接中断，正在重新连接'}${system?.queue.paused ? ' · 队列已暂停' : ''}${deciderIssue ? ' · 理解指令的密钥被拒绝或连不上，聊天先按普通方式回答' : ''}`}>
          <span className="live-dot" aria-hidden="true" />
          <span className="top-status-label">{CONNECTION_LABELS[connection]}</span>
          <span className="separator" aria-hidden="true" />
          {runningCount > 0 && <span className="top-status-running">运行中 {runningCount}</span>}
          <span className="top-status-queue">队列 {system?.queue.depth ?? 0}{system?.queue.paused ? '（已暂停）' : ''}</span>
          {deciderIssue && <button type="button" className="top-status-issue" onClick={() => void openSettings('intent')}
            title="理解指令的密钥被拒绝或连不上，聊天先按普通方式回答。点这里去修">
            {deciderIssue} · 去修
          </button>}
        </div>
        <div className="shell-nav-more shell-settings-menu" ref={navMoreRef}>
          <button type="button" className={`settings-button ${activeSettingsItem ? 'active' : ''}`}
            aria-current={activeSettingsItem ? 'page' : undefined}
            aria-expanded={navMenuOpen} aria-controls="shell-nav-menu" onClick={() => setNavMenuOpen(open => !open)}>
            <ShellIcon name="settings" size={16} /><span>设置</span>
          </button>
          {navMenuOpen && <div className="shell-nav-menu" id="shell-nav-menu" role="group" aria-label="设置">
            <button type="button" className="shell-nav-item shell-nav-item--menu" onClick={() => { setNavMenuOpen(false); void openSettings() }}>
              <span className="shell-nav-menu-icon"><ShellIcon name="settings" size={16} /></span>
              <span className="shell-nav-menu-copy">
                <span className="shell-nav-menu-head"><span className="shell-nav-menu-title">模型与理解指令</span></span>
                <span className="shell-nav-menu-desc">聊天用哪个模型、API Key、理解指令</span>
              </span>
            </button>
            {settingsGroups.map(group => (
              <div key={group.label} className="shell-nav-menu-group" role="group" aria-label={group.label}>
                <div className="shell-nav-menu-group-label" aria-hidden="true">{group.label}</div>
                {group.items.map(item => navButton(item, true))}
              </div>
            ))}
          </div>}
        </div>
        <button type="button" className="shell-lock-button" onClick={() => setLockConfirmOpen(true)} title="锁定控制台（需确认）"><ShellIcon name="lock" size={16} /><span>锁定</span></button>
      </div>
    </header>
    {errorMessage && <div className="error-banner global" aria-live="polite">
      <span className="shell-error-text">{errorMessage.text}{errorMessage.detail && <small>{errorMessage.detail}</small>}</span>
      <button type="button" aria-label="关闭提示" onClick={() => setError('')}>×</button>
    </div>}
    {notice && <div className="shell-notice global" role="status" aria-live="polite">
      <span>{notice}</span>
      <button type="button" aria-label="关闭提示" onClick={() => setNotice('')}>×</button>
    </div>}
    <section className={`workspace ${contextShown ? 'shell-context-open' : 'shell-context-closed'}`}>
      <aside ref={sessionsDrawerRef} id="shell-side-panel" tabIndex={sessionsDrawerOpen ? -1 : undefined} role={sessionsDrawerOpen ? 'dialog' : undefined} aria-modal={sessionsDrawerOpen ? true : undefined} aria-label={agentState.enabled ? '助手' : '会话'} className={`sessions-panel panel ${sessionsDrawerOpen ? 'drawer-open' : ''}`}>
        {/* In the phone drawer the list heading doubles as the drawer header (title, 新建, close). */}
        {agentState.enabled
          ? (view === 'chat'
            ? <ConversationList token={token} agents={agentState.agents} selectedSessionId={conversationSession || selectedAgent?.session_id || ''} onSelect={chooseConversation} onNewAgent={() => { setSessionsDrawerOpen(false); setAgentDialog({}) }} onEditAgent={agent => { setSessionsDrawerOpen(false); setAgentDialog({ agent }) }} headerEnd={listDrawerClose} />
            : <AgentList agents={agentState.agents} selectedId={selectedAgent?.id || ''} onSelect={selectAgent} onNew={() => { setSessionsDrawerOpen(false); setAgentDialog({}) }} onEdit={agent => { setSessionsDrawerOpen(false); setAgentDialog({ agent }) }} headerEnd={listDrawerClose} />)
          : <>
        <div className="panel-heading session-list-heading"><h2>会话</h2><button type="button" className="agent-new-btn" onClick={() => { selectSession('', ''); setCreatingSession(true); setPrompt(''); setSessionsDrawerOpen(false); }} aria-label="新建会话" title="新建会话"><span aria-hidden="true">+</span> 新建</button>{listDrawerClose}</div>
        <div className="session-list">
          {sidebarSessions.map(session => (
            <div key={session.id} className="session-item-row">
              <button
                className={`session-item ${session.id === sidebarActiveId ? 'active' : ''}`}
                title={sessionLabel(session)}
                aria-pressed={session.id === sidebarActiveId}
                onClick={() => { openConversation(session); setSessionsDrawerOpen(false); }}
              >
                <span className={`status-rail ${session.latest_job?.state || ''}`} />
                <span>
                  <span className="session-item-title"><strong>{sessionListTitle(session)}</strong><time dateTime={session.last_activity} title={formatTime(session.last_activity)}>{relativeTime(session.last_activity)}</time></span>
                  <small>{session.message_count ?? 0} 条消息 · {session.job_count} 次运行</small>
                </span>
              </button>
              <button
                type="button"
                className="session-archive-btn"
                title="归档会话：从列表中移除，记录仍保留"
                aria-label="归档会话"
                onClick={(e) => { e.stopPropagation(); void archiveSession(session.id) }}
              >
                ×
              </button>
            </div>
          ))}
          {!sidebarSessions.length && <Empty text="还没有会话，点“新建”开始。" />}
        </div>
          </>}
      </aside>

      <section className={`stream-panel panel ${areaTabs.length > 1 ? 'has-subnav' : ''}`} id="main-content">
        <div className={`stream-header ${!mobileUiOn ? 'stream-header-standard' : ''} ${view === 'chat' ? 'stream-header-chat' : ''}`}>
          {narrowViewport && <button type="button" className="shell-header-button shell-agent-switch" onClick={openAgentDrawer}
            aria-haspopup="dialog" aria-expanded={sessionsDrawerOpen} aria-controls="shell-side-panel"
            aria-label={selectedAgent ? `切换助手，当前：${selectedAgent.name}` : '会话列表'}>
            {selectedAgent ? <AgentAvatar agent={selectedAgent} size={22} /> : <ShellIcon name="agents" size={18} />}
            <span>{selectedAgent ? selectedAgent.name : '会话'}</span>
            <ShellIcon name="chevron" size={14} />
          </button>}
          <div className="shell-heading">
            {/* The page title is the one <h1>; section headings below stay <h2>/<h3>. */}
            <h1 title={headerTitle}>{headerTitle}</h1>
            {view === 'tasks' && selectedJob && !staleTerminalRun && <StatusBadge state={selectedJob.state} />}
            {headerSubtitle && <p className="shell-subtitle">{headerSubtitle}</p>}
          </div>
          <div className="shell-header-actions">
            {contextAvailable && <button type="button" className={`shell-header-button shell-context-toggle ${!narrowViewport && contextPanelOpen ? 'active' : ''}`}
              onClick={toggleContextPanel} aria-controls="shell-context-panel"
              aria-expanded={narrowViewport ? contextDrawerOpen : contextPanelOpen}
              title={narrowViewport ? '查看详情和改动' : contextPanelOpen ? '收起右侧详情栏' : '展开右侧详情栏'}>
              <ShellIcon name="panel" size={16} /><span>详情</span>
            </button>}
          </div>
        </div>
        {areaTabs.length > 1 && (
          <nav className="shell-subnav" aria-label={`${AREA_LABELS[currentArea]}分区`}>
            {areaTabs.map(item => (
              <button key={item.view} type="button"
                className={`shell-subnav-item ${view === item.view ? 'active' : ''}`}
                aria-current={view === item.view ? 'page' : undefined}
                title={VIEW_DESCRIPTIONS[item.view]}
                onClick={() => setView(item.view)}>
                <span>{VIEW_LABELS[item.view]}</span>
                {item.badge ? <span className="shell-nav-badge" role={item.badgeLabel ? 'img' : undefined} aria-label={item.badgeLabel}>{badgeText(item.badge)}</span> : null}
              </button>
            ))}
          </nav>
        )}
        <div className="stream-chat-column" style={{ display: view === 'chat' ? 'flex' : 'none', flexDirection: 'column', minWidth: 0, minHeight: 0, height: '100%', flex: '1 1 auto', overflow: 'hidden' }} aria-hidden={view !== 'chat'}>
          {selectedAgent
            ? <AgentWorkspace key={selectedAgent.id} agent={selectedAgent} sessionId={conversationSession || selectedAgent.session_id} mentionAgents={agentState.agents.map(agent => ({ id: agent.id, name: agent.name }))} onAddressAgent={(agentId, rest) => {
                const agent = agentState.agents.find(item => item.id === agentId)
                if (!agent) return
                rememberConversation(agent.session_id)
                setSelectedAgentId(agent.id)
                try { localStorage.setItem('conveyor-agent', agent.id) } catch { /* storage unavailable */ }
                selectSession(agent.session_id)
                setChatDraft(rest)
              }} {...conversationProps} />
            : <ChatPanel key="free-chat" {...conversationProps} />}
        </div>
        <WorkFrame
          active={view === 'code' || view === 'tasks' || view === 'workflows'}
          list={view === 'code' || view === 'tasks' || view === 'workflows' ? (
            <WorkList
              token={token}
              view={view}
              supervisor={Boolean(system?.features?.agent_supervisor)}
              workflows={Boolean(system?.features?.workflows)}
              selectedSessionId={selectedSessionId}
              onOpenGoal={row => {
                setSupervisorNavRequest({ nonce: Date.now(), repoId: row.repoId || '', worktreeId: row.worktreeId, goalId: row.id, tab: 'goals' })
                historyModeRef.current = 'push'
                setView('code')
              }}
              onOpenTask={row => {
                setSupervisorNavRequest({ nonce: Date.now(), repoId: row.repoId || '', worktreeId: row.worktreeId, tab: 'workspace' })
                historyModeRef.current = 'push'
                setView('code')
              }}
              onOpenJob={row => {
                historyModeRef.current = 'push'
                if (row.sessionId) selectSession(row.sessionId)
                setView('tasks')
              }}
              onOpenWorkflow={row => {
                setWorkflowFocusId(row.id)
                historyModeRef.current = 'push'
                setView('workflows')
              }}
              onBackToChat={sessionId => {
                historyModeRef.current = 'push'
                selectSession(sessionId)
                setView('chat')
              }}
            />
          ) : null}
        >
        <Suspense fallback={<p className="kn-loading">加载中…</p>}>
        {view === 'pending' ? (
          <PendingPanel
            token={token}
            flags={{
              inbox: Boolean(system?.features?.routines),
              approvals: Boolean(system?.features?.approval_inbox),
              goals: Boolean(system?.features?.agent_supervisor),
              browser: true,
            }}
            onCounts={counts => {
              if (counts.inbox != null) setInboxUnread(counts.inbox)
              if (counts.approvals != null) setApprovalInboxCountFresh(counts.approvals)
              if (counts.goals != null) setGoalsWaiting(counts.goals)
              if (counts.browser != null) setBrowserPending(counts.browser)
            }}
            onReplyGoal={goal => {
              setSupervisorNavRequest({ nonce: Date.now(), repoId: goal.repoId, goalId: goal.id, tab: 'goals' })
              historyModeRef.current = 'push'
              setView('code')
            }}
            onOpenBrowser={() => { historyModeRef.current = 'push'; setView('browser') }}
            routines={<InboxPanel
              agentId={selectedAgent && !selectedAgent.is_default ? selectedAgent.id : undefined}
              agentName={selectedAgent?.name}
              token={token}
              webhooksEnabled={Boolean(system?.features?.webhooks)}
              routinesEnabled={system ? Boolean(system.features?.routines) : undefined}
              onApprovalDecided={() => { void refresh(); void fetchApprovalInboxCount() }}
            />}
          />
        ) : view === 'browser' ? (
          <BrowserApprovalsPanel token={token} />
        ) : view === 'skills' ? (
          <SkillsPanel
            token={token}
            onUseInChat={(skillSlug) => {
              setChatDraft(`/skill ${skillSlug} `)
              setView('chat')
            }}
          />
        ) : view === 'workflows' ? (
          <WorkflowPanel token={token} focusId={workflowFocusId} />
        ) : view === 'connectors' ? (
          <ConnectorsPanel token={token} />
        ) : view === 'secrets' ? (
          <SecretsPanel token={token} />
        ) : view === 'workers' ? (
          <WorkersPanel token={token} />
        ) : view === 'memory' ? (
          <MemoryPanel key={selectedAgent?.id || 'operator'} token={token} agentId={selectedAgent && !selectedAgent.is_default ? selectedAgent.id : undefined} agentName={selectedAgent?.name} onOpenSession={openSearchedSession} />
        ) : view === 'chat' ? null : view === 'code' ? (
          system && !system.features?.agent_supervisor ? (
            <div className="welcome-state">
              <div className="brand-mark">C</div>
              <h2>Code 工作台尚未启用</h2>
              <p>当前服务器未开启 <code>agent_supervisor</code> 功能开关。</p>
            </div>
          ) : (
            <Suspense fallback={<div className="empty">正在加载项目…</div>}>
              <SupervisorWorkspace
                token={token}
                active={view === 'code'}
                coordinatorFallbackName={providerConfig ? `${providerConfig.provider_name} · ${providerConfig.model}` : selectedAgent?.name}
                onOpenWorkers={workersEnabled ? () => { historyModeRef.current = 'push'; setView('workers') } : undefined}
                workersData={workersData}
                navigationRequest={supervisorNavRequest}
                onNavigationHandled={handleSupervisorNavHandled}
                openedRepoRef={supervisorOpenedRepoRef}
                onRepositoriesChange={setSupervisorRepos}
              />
            </Suspense>
          )
        ) : view === 'teammate' ? (
          <TeammatePanel
            token={token}
            onSendToChat={(cmd) => {
              setChatDraft(cmd)
              setView('chat')
            }}
          />
        ) : (
          <>
            <div className="event-stream task-stream" ref={streamRef}>
              {view === 'tasks' && checklistNode}
              {refinementRunning && <div className="job-notice task-notice task-notice--sticky" role="status"><strong>正在继续修改</strong><span>第 {refinementTurn} 轮还在运行。继续输入会在同一个隔离副本里接着改。</span></div>}
              {refinementAwaitingApply && <div className="job-notice task-notice task-notice--sticky"><strong>改动还没应用</strong><span>已连续修改 {refinementTurn} 轮，{activeChangedFiles} 个文件有改动。继续输入会在同一个隔离副本里接着改；满意后在右侧「改动」里应用或放弃。</span></div>}
              {refinementNoChanges && <div className="job-notice task-notice" role="status"><strong>这次没有改动文件</strong><span>可以在下方重新描述要做的事，再试一次。</span></div>}
              {selectedJob && !terminalJobState(selectedJob.state) && realtimeState === 'reconnecting' && <div className="job-notice task-notice" role="status"><strong>正在重新连接任务进度</strong><span>已收到的记录会保留，连接恢复后继续同步。</span></div>}
              {selectedJob?.state === 'completed' && !transcript.length && !runTurnFallback.length && <div className="job-notice task-notice" role="status"><strong>任务已完成</strong><span>这次运行没有保存文字回复，可以在右侧「运行日志」里查看结果。</span></div>}

              {transcriptError && <div className="job-notice task-notice" role="status"><strong>暂时无法更新会话记录</strong><span>已收到的内容会保留。</span><button type="button" onClick={() => void refreshTranscript()}>重试读取</button></div>}

              {sessionDetail?.messages_truncated && transcript.length > 0 && <p className="transcript-truncated-note" role="note">只显示最近 {transcript.length} 条，共 {sessionDetail.messages_total} 条。</p>}
              {transcript.length > 0 && <TranscriptPanel messages={transcript} agent={selectedAgent} onRetry={question => void sendPrompt(question, false)} onOpenModelSettings={() => void openSettings()} />}
              {runTurnFallback.length > 0 && <TranscriptPanel messages={runTurnFallback} agent={selectedAgent} onOpenModelSettings={() => void openSettings()} />}

              {selectedJob && selectedJob.prompt_preview && selectedJob.state !== 'completed' && !staleTerminalRun && !promptAlreadyInTranscript && (
                <article className="transcript-message role-user pending-turn">
                  <div className="transcript-content">
                    <p className="formatted-paragraph">{selectedJob.prompt_preview}</p>
                  </div>
                </article>
              )}

              {selectedJob?.state === 'failed' && !staleTerminalRun && (() => {
                const info = describeJobError(selectedJob.error)
                return (
                  <div className="job-notice failed task-notice" role="alert">
                    <strong>任务执行失败</strong>
                    <span>{info.message}</span>
                    {info.retryable !== false && <small className="task-notice-hint">这段内容已留在下方输入框，修改后可以重新发送。</small>}
                    {info.action === 'workers' && (
                      <button
                        type="button"
                        className="task-notice-action"
                        onClick={() => {
                          historyModeRef.current = 'push'
                          setView('workers')
                        }}
                      >
                        {info.actionLabel || '去执行者'}
                      </button>
                    )}
                    {info.action === 'settings' && (
                      <button
                        type="button"
                        className="task-notice-action"
                        onClick={() => void openSettings()}
                      >
                        {info.actionLabel || '去设置'}
                      </button>
                    )}
                    {selectedJob.error && (
                      <details className="task-notice-raw">
                        <summary>详情</summary>
                        <small className="task-notice-detail">{selectedJob.error}</small>
                      </details>
                    )}
                  </div>
                )
              })()}
              {selectedJob?.state === 'cancelled' && !staleTerminalRun && <div className="job-notice task-notice" role="status"><strong>任务已取消</strong><span>已有记录已保留，可以在下方输入下一步。</span></div>}
              {selectedJob?.state === 'interrupted' && !staleTerminalRun && <div className="job-notice task-notice" role="status"><strong>任务已中断</strong><span>已有记录已保留，可以在下方补充说明继续处理。</span>{selectedJob.error && <details className="task-notice-raw"><summary>详情</summary><small className="task-notice-detail">{selectedJob.error}</small></details>}</div>}

              {selectedJob && !terminalJobState(selectedJob.state) && (
                <div className="live-job-turn">
                  <div className={`live-job-banner ${selectedJob.state}`}>
                    <span className={`live-pulse ${selectedJob.state}`} aria-hidden="true" />
                    <span>{selectedJob.state === 'queued' ? '排队中，前面的运行结束后开始' : `${selectedAgent?.name || 'Conveyor'} 正在处理…`}</span>
                    {toolCalls.length > 0 && <span className="live-job-count">已执行 {toolCalls.length} 个操作</span>}
                  </div>

                  {toolCalls.length > 0 && (
                    <div className="live-tools-list">
                      {toolCalls.map(call => (
                        <ToolCallCard key={call.id} call={call} jobFinished={false} time={formatTime(call.timestamp)} />
                      ))}
                    </div>
                  )}

                  {liveAssistantText && (
                    <article className="transcript-message role-assistant live-streaming">
                      <div className="transcript-avatar" aria-hidden="true">🤖</div>
                      <div className="transcript-body">
                        <div className="transcript-header" style={{ marginBottom: 4 }}>
                          <span className="streaming-indicator">● 生成中</span>
                        </div>
                        <div className="transcript-content">
                          <FormattedText content={liveAssistantText} />
                          <span className="typing-cursor">▌</span>
                        </div>
                      </div>
                    </article>
                  )}
                </div>
              )}

              {selectedJob && terminalJobState(selectedJob.state) && toolCalls.length > 0 && (
                <details className="completed-tools-drawer">
                  <summary className="completed-tools-summary">
                    <span className="tool-summary-icon" aria-hidden="true">⚡</span>
                    <span className="completed-tools-text">
                      <strong>这次运行执行了 {toolCalls.length} 个操作</strong>
                      {toolCalls.some(call => call.status === 'failed') && <span className="completed-tools-failed">其中 {toolCalls.filter(call => call.status === 'failed').length} 个失败</span>}
                    </span>
                    <span className="expand-hint" aria-hidden="true"><span className="when-closed">展开</span><span className="when-open">收起</span></span>
                  </summary>
                  <div className="completed-tools-body">
                    {toolCalls.map(call => (
                      <ToolCallCard key={call.id} call={call} jobFinished time={formatTime(call.timestamp)} />
                    ))}
                  </div>
                </details>
              )}

              {!transcript.length && !selectedJob && (
                <div className="welcome-state task-welcome">
                  <div className="brand-mark">C</div>
                  <h2>要 {selectedAgent?.name || 'Conveyor'} 做什么？</h2>
                  <p>「提问」只回答问题、查资料，不动文件；「改代码」会在一份隔离的项目副本里修改，改完你先看差异，再决定是否应用。</p>
                  <div className="suggested-prompts">
                    <button type="button" className="prompt-chip" onClick={() => setPrompt('检查当前系统状态和任务队列')}>
                      🔍 检查系统与任务队列
                    </button>
                    <button type="button" className="prompt-chip" onClick={() => setPrompt('查看最近的代码修改和 Git 提交记录')}>
                      🛠️ 查看最近代码变更
                    </button>
                    <button type="button" className="prompt-chip" onClick={() => setPrompt('帮我梳理今天的工作进展和待办事项')}>
                      📝 总结今日工作进展
                    </button>
                  </div>
                </div>
              )}
            </div>
            {submitError && (
              <div className="composer task-composer task-composer--notice" role="alert">
                <div className="composer-handoff-note task-composer-error-text">
                  <span>{submitError.text}</span>
                  {submitError.detail && <small>{submitError.detail}</small>}
                </div>
                <div className="task-composer-bar">
                  <button type="button" className="shell-button" onClick={() => setSubmitError(null)}>知道了</button>
                </div>
              </div>
            )}
            {isSupervisorWorktreeSessionId(selectedSessionId) ? (
              // 项目 里的工作目录对话：在这里发送只会被服务器拒绝（409）。说清楚，并给出两条出路。
              <div className="composer task-composer task-composer--notice" role="status">
                <div className="composer-handoff-note task-composer-readonly-text">
                  <span>这是「项目」里的工作目录对话，请到「项目」页讨论或派发。</span>
                </div>
                <div className="task-composer-bar">
                  <button type="button" className="shell-button primary" onClick={() => { historyModeRef.current = 'push'; setView('code') }}>去项目</button>
                  <button
                    type="button"
                    className="shell-button"
                    onClick={() => { selectSession('', ''); setCreatingSession(true); setPrompt(''); setSubmitError(null) }}
                  >
                    新建会话
                  </button>
                </div>
              </div>
            ) : (
            <form className={`composer task-composer ${failureBesideComposer ? 'task-composer--settled' : ''}`} onSubmit={submit}>
              {executionOnly && <div className="composer-handoff-note" role="status">原请求已带入任务页。你可以编辑内容，再点击发送执行。</div>}
              <textarea aria-label="任务内容" value={prompt} onChange={event => { setPrompt(event.target.value); if (submitError) setSubmitError(null) }} placeholder={activeRefinement ? '继续说明要怎么改…' : '描述要做的事…'} rows={2} maxLength={8000} onKeyDown={event => { if (event.nativeEvent.isComposing || event.nativeEvent.keyCode === 229) return; if (coarsePointer) return; if (event.key === 'Enter' && !event.shiftKey) { event.preventDefault(); event.currentTarget.form?.requestSubmit() } }} />
              <div className="task-composer-bar">
                <div className="mode-switch task-mode-switch" role="group" aria-label="运行方式">
                  <button type="button" className={mode === 'run' ? 'active' : ''} aria-pressed={mode === 'run'} title="提问：只回答问题、查资料，不修改项目文件" onClick={() => setMode('run')}>提问</button>
                  <button type="button" className={mode === 'fix' ? 'active' : ''} aria-pressed={mode === 'fix'} title="改代码：在一份隔离的项目副本里修改。完成后你先查看差异，再决定是否应用改动。" onClick={() => setMode('fix')}>改代码</button>
                </div>
                <span className="task-composer-hint">{mode === 'fix' ? '在隔离副本里改，看过差异再应用' : touchComposer ? '点「发送」提交' : <>Enter 发送<span className="chat-hint-newline"> · Shift + Enter 换行</span></>}</span>
                <button className="send-button" onPointerDown={event => event.preventDefault()} onMouseDown={event => event.preventDefault()} disabled={!prompt.trim() || busy}>{busy ? '发送中…' : '发送'}</button>
              </div>
            </form>
            )}
          </>
        )}
        </Suspense>
        </WorkFrame>
      </section>

      <aside ref={contextDrawerRef} id="shell-context-panel" tabIndex={contextDrawerOpen ? -1 : undefined} role={contextDrawerOpen ? 'dialog' : undefined} aria-modal={contextDrawerOpen ? true : undefined} aria-label="详情" className={`context-panel panel ${contextDrawerOpen ? 'drawer-open' : ''} ${contextShown ? '' : 'shell-context-hidden'}`}>
        <div className="mobile-drawer-header">
          <strong>详情</strong>
          <button type="button" className="drawer-close-btn" aria-label="关闭详情" onClick={() => setContextDrawerOpen(false)}>×</button>
        </div>
        {selectedAgent && <div className="agent-card agent-card--compact">
          <div className="agent-card-header">
            <AgentAvatar agent={selectedAgent} size={40} />
            <div className="agent-card-title">
              <h2>{selectedAgent.name}</h2>
              {agentTag(selectedAgent) && <p className="agent-card-tag" title={selectedAgent.workspace_path}>{agentTag(selectedAgent)}</p>}
            </div>
          </div>
          <div className="agent-tabs" role="tablist" aria-label="助手面板">
            {(['details', 'library', 'computer'] as const).map(tab => (
              <button key={tab} type="button" role="tab" aria-selected={agentTab === tab} className={agentTab === tab ? 'active' : ''} onClick={() => setAgentTab(tab)}>
                {tab === 'details' ? '详情' : tab === 'library' ? '资料' : '电脑'}
              </button>
            ))}
          </div>
        </div>}
        {/* An open human takeover renders here (HumanTakeoverPanel), on every tab. */}
        <div className="takeover-active-slot" />
        {pendingForJob.map(approval => (
          <section className={`approval-card approval-card--${approval.action === 'discard' ? 'discard' : 'apply'}`} key={approval.id}>
            <h3>需要你确认：{approval.action === 'discard' ? '放弃这些改动？' : '应用这些改动？'}</h3>
            <p>{approval.action === 'discard' ? '隔离副本里的改动会被删除，无法恢复。' : '改动会写进项目文件夹，提交前你还可以再检查。'}</p>
            <p className="approval-expiry">只作用于运行 <code>{approval.job_id}</code> · {expiryText(approval.expires_at)}</p>
            <div className="action-row">
              <button type="button" disabled={busy} onClick={() => action(`/api/approvals/${approval.id}/reject`)}>拒绝</button>
              <button type="button" className={approval.action === 'discard' ? 'danger' : 'primary'} disabled={busy} onClick={() => action(`/api/approvals/${approval.id}/approve`)}>批准</button>
            </div>
          </section>
        ))}
        {pendingToolApprovals.map(approval => (
          <section className="approval-card approval-card--tool" key={approval.id}>
            <h3>需要你确认：{toolDisplayName(approval.tool_name)}？</h3>
            {approval.arg && <pre className="approval-arg">{approval.arg}</pre>}
            <p className="approval-expiry">
              {approval.summary && toolDisplayName(approval.tool_name) === approval.tool_name && <>{approval.summary} · </>}
              {approval.tool_name && <><code>{approval.tool_name}</code> · </>}{expiryText(approval.expires_at)}
            </p>
            <div className="action-row">
              <button type="button" disabled={busy} onClick={() => action(`/api/approvals/${approval.id}/reject`)}>拒绝</button>
              <button type="button" className="primary" disabled={busy} onClick={() => action(`/api/approvals/${approval.id}/approve`)}>批准</button>
            </div>
          </section>
        ))}
        {selectedAgent && agentTab === 'library' && <ContextSection title="资料" className="context-section--library" hideTitle>
          <AgentLibrary key={selectedAgent.id} agentId={selectedAgent.id} token={token} />
        </ContextSection>}
        {(!selectedAgent || agentTab === 'details') && <>
        <ContextSection title="改动" className="context-section--changes" collapsible storageKey="conveyor-changes-collapsed" meta={changedFiles.length ? `${changedFiles.length} 个文件` : undefined}>
          {changesOutcomeNow && !changeApprovalPending && <p className={`changes-outcome ${changesOutcomeNow.tone}`} role="status">{changesOutcomeNow.text}{changesOutcomeNow.detail && <small>{changesOutcomeNow.detail}</small>}</p>}
          {!changedFiles.length ? <Empty text={changesBusy && changedFilesJob?.mode === 'fix' ? '正在修改，改动会显示在这里' : '暂无改动'} /> : <>
            {activeRefinement && <p className="changes-note">已连续修改 {refinementTurn} 轮，改动都累积在同一个隔离副本里。</p>}
            <ChangedFileList files={changedFiles} stats={changesDiff.files} />
            <details className="diff-view">
              <summary><span>查看差异</span><DiffStat additions={changesDiff.additions} deletions={changesDiff.deletions} /></summary>
              <DiffBody diff={changesDiff.text} loading={changesDiff.loading} failed={changesDiff.failed} />
            </details>
            {!changesOutcomeNow?.applied && <>
              <div className="action-row changes-actions">
                <button type="button" className="danger" disabled={busy || changesBusy || changeApprovalPending} onClick={() => { setChangesResult(null); void action(`/api/jobs/${changesJobId}/discard`) }}>放弃改动</button>
                <button type="button" className="primary" disabled={busy || changesBusy || changeApprovalPending} onClick={() => { setChangesResult(null); void action(`/api/jobs/${changesJobId}/apply`) }}>应用改动</button>
              </div>
              {(changesBusy || changeApprovalPending) && <p className="changes-hint">{changeApprovalPending ? '已发出确认，请在上方批准或拒绝。' : '运行结束后才能应用或放弃。'}</p>}
            </>}
          </>}
        </ContextSection>
        {selectedAgent && <ContextSection title="助手设定" className="context-section--agent">
          <ClampedText className="agent-instructions" text={selectedAgent.instructions || '还没有设置长期指令。'} lines={4} />
          {selectedAgent.workspace_path && <div className="agent-folder"><span>工作目录</span><code title={selectedAgent.workspace_path}>{selectedAgent.workspace_path}</code></div>}
          {selectedAgent.workspace_status === 'missing' && <p className="screen-request-status failed" role="alert">主机上找不到这个文件夹，修好之前这个助手的任务都会失败。</p>}
          {selectedAgent.workspace_status === 'not_git' && <p className="screen-request-status failed" role="alert">这个文件夹不是 Git 仓库的根目录，修好之前这个助手的任务都会失败。</p>}
          {!selectedAgent.workspace_path && !selectedAgent.is_default && <p className="screen-privacy-note">没有设置项目文件夹，任务会在共享工作区里运行。</p>}
          <div className="action-row"><button type="button" onClick={() => setAgentDialog({ agent: selectedAgent })}>编辑助手</button></div>
        </ContextSection>}
        <ContextSection
          title="运行记录"
          className="context-section--runs"
          collapsible
          defaultCollapsed
          resetKey={selectedSessionId}
          autoExpandKey={runsAutoExpandKey}
          meta={sessionDetail?.runs?.length ? `${sessionDetail.runs.length} 条` : (!sessionDetailError ? '这个会话还没有运行' : undefined)}
        >
          {(refinementRunning || refinementAwaitingApply) && <div className="session-chain-summary">
            <strong>{refinementRunning ? `正在继续修改 · 第 ${refinementTurn} 轮` : `修改待应用 · 第 ${refinementTurn} 轮`}</strong>
            <small>这些运行共用一个隔离副本，应用或放弃改动后结束。</small>
          </div>}
          <div className="session-run-list" role="group" aria-label="本会话的运行记录">
            {sessionDetailError
              ? <p className="screen-request-status failed" role="alert">暂时读不到这个会话的运行记录，正在自动重试…</p>
              : <>
                {runsNewestFirst.map(run => (
                  <button key={run.id} type="button"
                    className={`session-run ${run.id === selectedJobId ? 'selected' : ''}`}
                    aria-pressed={run.id === selectedJobId}
                    onClick={() => { setExplicitRunId(run.id); setSelectedJobId(run.id) }}>
                    <span className="session-run-heading">
                      <strong>{run.prompt_preview || run.id}</strong>
                      <span className={`status-rail ${run.state}`} />
                    </span>
                    <small>{modeLabel(run.mode)} · {stateLabel(run.state)} · {formatTime(run.created_at)}
                      {run.refinement_turn ? ` · 第 ${run.refinement_turn} 轮` : ''}
                    </small>
                  </button>
                ))}
                {!sessionDetail?.runs?.length && <Empty text="这个会话还没有运行" />}
              </>}
          </div>
        </ContextSection>
        <ContextSection title="运行详情" className="context-section--job">
          {selectedJob ? <>
            <div className="job-summary">
              <StatusBadge state={selectedJob.state} />
              <span className="job-mode">{modeLabel(selectedJob.mode)}</span>
              {['queued', 'running'].includes(selectedJob.state) && <button type="button" className="job-stop" disabled={busy} title="停止这次运行" onClick={() => action(`/api/jobs/${selectedJob.id}/cancel`)}>停止</button>}
            </div>
            <KeyValue label="开始时间" value={formatTime(selectedJob.started_at || selectedJob.created_at)} />
            {selectedJob.finished_at && <KeyValue label="结束时间" value={formatTime(selectedJob.finished_at)} />}
            {activeRefinement && <KeyValue label="继续修改" value={`第 ${refinementTurn} 轮 · ${refinementRunning ? '进行中' : refinementAwaitingApply ? '待应用' : '没有改动'}`} />}
            <KeyValue label="运行编号" value={selectedJob.id} mono />
            {!terminalJobState(selectedJob.state) && <RuntimeOwnerCard owner={runtimeOwner} state={selectedJob.state} />}
            {events.length > 0 && (
              <details className="telemetry-drawer">
                <summary className="telemetry-summary">
                  <span>运行日志（{events.length} 条）</span>
                  <b aria-hidden="true">⌄</b>
                </summary>
                <div className="telemetry-list">
                  {events.map(ev => (
                    <div key={ev.event_id} className="telemetry-item">
                      <div className="telemetry-item-header">
                        <span className={`telemetry-pill ${ev.kind.split('.')[0]}`}>{eventKindLabel(ev.kind)}</span>
                        <time>{formatTime(ev.timestamp)}</time>
                      </div>
                      {Boolean(ev.payload?.text) && <div className="telemetry-text">{String(ev.payload.text)}</div>}
                      {Boolean(ev.payload?.name) && <div className="telemetry-text">工具：{toolDisplayName(String(ev.payload.name))}</div>}
                      {Boolean(ev.payload?.prompt) && <div className="telemetry-text">请求：{String(ev.payload.prompt).slice(0, 100)}</div>}
                      {Boolean(ev.payload?.result) && <div className="telemetry-text">{String(ev.payload.result).slice(0, 400)}</div>}
                      {Boolean(ev.payload?.error) && <div className="telemetry-error">{String(ev.payload.error)}</div>}
                    </div>
                  ))}
                </div>
              </details>
            )}
          </> : <Empty text="选一次运行查看详情" />}
        </ContextSection>
        </>}
        {(!selectedAgent || agentTab === 'computer') && <>
        <ContextSection title="电脑" className="context-section--computer" hideTitle={Boolean(selectedAgent)}>
          <div className="computer-status-row">
            <div className="computer-status-text">
              <span>自动操作电脑</span>
              <strong className={computer?.armed ? 'on' : ''}>{computer?.armed ? (computer.arm_remaining_seconds > 0 ? `已开启 · 还剩 ${durationText(computer.arm_remaining_seconds)}` : '已开启') : '未开启'}</strong>
            </div>
            <button type="button" className={`emergency ${computer?.armed ? '' : 'is-idle'}`.trim()} title="立即停止助手对电脑的所有自动操作（仅在助手正在操作电脑时需要）" onClick={() => action('/api/computer/stop')}>紧急停止</button>
          </div>
          {computer?.active_task && <KeyValue label="正在执行" value={computer.active_task.status ? stateLabel(String(computer.active_task.status)) : String(computer.active_task.task_id || '进行中')} />}
          <Suspense fallback={<p className="kn-loading">加载中…</p>}>
            <LiveScreenPanel key={selectedAgent?.id || 'host'} token={token} agentId={selectedAgent?.id} agentName={selectedAgent?.name} />
          </Suspense>
          {/* HumanTakeoverPanel renders the idle 人工接管 card here. */}
          <div className="takeover-slot" />
          {computer?.screen_preview_enabled || computer?.screenshots[0] ? <div className="host-screen-card">
            <div className="host-screen-heading">
              <div><strong>主机截图</strong><small>只读 · 手动截取一张</small></div>
              <button type="button" className="screen-capture-button" disabled={!computer?.screen_preview_enabled || screenBusy || hostScreenRequestPending(computer?.screen_request)} onClick={() => void captureHostScreen()}>
                {screenBusy ? '请求中…' : hostScreenRequestPending(computer?.screen_request) ? '截取中…' : '截取'}
              </button>
            </div>
            {computer?.screenshots[0]
              ? <AuthenticatedImage artifact={computer.screenshots[0]} token={token} />
              : <div className="screen-empty"><span aria-hidden="true">▣</span><strong>还没有截图</strong><p>点「截取」后，Mac 会传来一张缩小的截图，原图留在 Mac 上。</p></div>}
            {!computer?.screen_preview_enabled && <p className="screen-privacy-note">截图分享已关闭，画面只保留在 Mac 上。</p>}
            {computer?.screen_request && <p className={`screen-request-status ${computer.screen_request.status === 'failed' ? 'failed' : ''}`} aria-live="polite">{hostScreenRequestLabel(computer.screen_request)}{hostScreenRequestDetail(computer.screen_request) && <small className="screen-request-detail">{hostScreenRequestDetail(computer.screen_request)}</small>}</p>}
            {screenError && <p className="screen-request-status failed" role="alert">{screenError.text}{screenError.detail && <small className="screen-request-detail">{screenError.detail}</small>}</p>}
          </div> : <p className="screen-privacy-note host-screen-off">主机截图未开启</p>}
          {nodes.length > 0 && <div className="node-list" role="group" aria-label="执行节点">
            <p className="computer-subhead">执行节点</p>
            {nodes.map(node => <div className="node-card" key={node.id}>
              <span className={`node-dot ${node.status}`} aria-hidden="true" />
              <strong>{node.name}</strong>
              <small>{nodeTypeLabel(node.type)} · {nodeStatusLabel(node.status)}{node.status !== 'online' && node.last_seen_at ? ` · 最后在线 ${formatTime(node.last_seen_at)}` : ''}</small>
            </div>)}
          </div>}
          {!nodes.length && <Empty text="没有可用的执行节点" />}
        </ContextSection>
        </>}
      </aside>
    </section>
    {mobileUiOn && sessionsDrawerOpen && (
      <div className="mobile-backdrop" role="button" aria-label="关闭列表" onClick={() => setSessionsDrawerOpen(false)} />
    )}
    {mobileUiOn && contextDrawerOpen && (
      <div className="mobile-backdrop" role="button" aria-label="关闭详情" onClick={() => setContextDrawerOpen(false)} />
    )}
    {mobileUiOn && moreSheetOpen && (
      <div className="mobile-sheet-overlay" onClick={() => setMoreSheetOpen(false)}>
        <div ref={moreSheetRef} tabIndex={-1} className="mobile-sheet" onClick={e => e.stopPropagation()} role="dialog" aria-modal="true" aria-label="更多">
          <div className="mobile-sheet-header">
            <strong>更多</strong>
            <button type="button" className="drawer-close-btn" aria-label="关闭" onClick={() => setMoreSheetOpen(false)}>×</button>
          </div>
          <div className="mobile-sheet-items">
            {settingsNav.map(item => {
              const titleId = `mobile-sheet-item-${item.view}-title`
              const descId = `mobile-sheet-item-${item.view}-desc`
              return (
                <button key={item.view} type="button" className={`mobile-sheet-item ${view === item.view ? 'active' : ''}`}
                  aria-current={view === item.view ? 'page' : undefined}
                  aria-labelledby={titleId}
                  aria-describedby={descId}
                  onClick={() => { setView(item.view); setMoreSheetOpen(false) }}>
                  <span className="mobile-sheet-label">
                    <ShellIcon name={item.view} size={20} />
                    <span className="mobile-sheet-copy">
                      <span id={titleId} className="mobile-sheet-title">{VIEW_LABELS[item.view]}</span>
                      <span id={descId} className="mobile-sheet-desc">{VIEW_DESCRIPTIONS[item.view]}</span>
                    </span>
                  </span>
                  {item.badge ? <span className="mobile-badge" role={item.badgeLabel ? 'img' : undefined} aria-label={item.badgeLabel}>{item.badge}</span> : null}
                </button>
              )
            })}
          </div>
          <div className="mobile-sheet-items mobile-sheet-system">
            <button type="button" className="mobile-sheet-item" onClick={() => { setMoreSheetOpen(false); void openSettings() }}>
              <span className="mobile-sheet-label"><ShellIcon name="settings" size={20} />设置</span>
            </button>
            <button type="button" className="mobile-sheet-item" onClick={() => { setMoreSheetOpen(false); setLockConfirmOpen(true) }}>
              <span className="mobile-sheet-label"><ShellIcon name="lock" size={20} />锁定</span>
            </button>
          </div>
        </div>
      </div>
    )}
    {mobileUiOn && (
      <nav className="mobile-bottom-nav" aria-label="底部导航">
        {areaNav.map(entry => (
          <button key={entry.area} type="button" className={`mobile-nav-item ${currentArea === entry.area && !moreSheetOpen ? 'active' : ''}`}
            aria-current={currentArea === entry.area ? 'page' : undefined}
            aria-label={entry.badgeLabel ? `${AREA_LABELS[entry.area]}，${entry.badgeLabel}` : undefined}
            onClick={() => { openArea(entry.area); setMoreSheetOpen(false) }}>
            <span className="mobile-nav-icon" style={{ position: 'relative' }}>
              <ShellIcon name={AREA_ICONS[entry.area]} size={22} />
              {entry.badge ? <span className="mobile-badge-pill" role={entry.badgeLabel ? 'img' : undefined} aria-label={entry.badgeLabel}>{badgeText(entry.badge)}</span> : null}
            </span>
            <span>{AREA_LABELS[entry.area]}</span>
          </button>
        ))}
        <button type="button" ref={moreButtonRef}
          className={`mobile-nav-item ${moreSheetOpen || activeSettingsItem ? 'active' : ''}`}
          aria-haspopup="dialog" aria-expanded={moreSheetOpen}
          onClick={() => setMoreSheetOpen(prev => !prev)}>
          <span className="mobile-nav-icon" style={{ position: 'relative' }}>
            <ShellIcon name="more" size={22} />
          </span>
          <span>更多</span>
        </button>
      </nav>
    )}
    {lockConfirmOpen && <LockConfirmDialog onCancel={() => setLockConfirmOpen(false)} onConfirm={() => { setLockConfirmOpen(false); lock() }} />}
    {agentDialog && <AgentDialog
      agent={agentDialog.agent}
      existingAgents={agentState.agents}
      onClose={() => setAgentDialog(null)}
      onSave={draft => saveAgent(draft, agentDialog.agent)}
      onArchive={agentDialog.agent ? () => archiveAgent(agentDialog.agent as Agent) : undefined}
    />}
    {settingsOpen && <ProviderSettings
      config={providerConfig} loadError={providerConfig ? '' : error}
      system={system}
      token={token}
      focusSection={settingsFocus}
      onOpenSecrets={() => {
        setSettingsOpen(false)
        setSettingsFocus(null)
        historyModeRef.current = 'push'
        setView('secrets')
      }}
      onRetry={() => void openSettings(settingsFocus ?? undefined)}
      onClose={() => { setSettingsOpen(false); setSettingsFocus(null) }}
      onSave={async payload => {
        const result = await api<{ config: ProviderConfig }>('/api/config/provider', { json: payload })
        if (result) setProviderConfig(result.config)
        else await openSettings(settingsFocus ?? undefined)
      }}
      onActivate={async payload => {
        const result = await api<{ config: ProviderConfig }>('/api/config/provider/activate', { json: payload })
        if (result) setProviderConfig(result.config)
        else await openSettings(settingsFocus ?? undefined)
      }} />}
  </main>
}
