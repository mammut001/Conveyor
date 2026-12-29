import { useEffect, useMemo, useState, type Dispatch, type RefObject, type SetStateAction } from 'react'
import type { ApiCall } from '../http/request'
import { runtimeOwnerFromJob, terminalJobState, type TranscriptMessage } from '../runtime'
import { streamedText, type JobEvent as EventItem } from '../jobEvents'
import { changesDiffFrom, emptyChangesDiff, groupToolCalls, type ChangesDiff, type ChangesOutcome, type DiffResponse } from '../taskText'
import { isChatSessionId, type Approval, type Job, type Session, type SessionDetail } from './consoleModel'
import { autoExpandKey, isStaleTerminalRun, newestFirstRuns, newestRun, outcomeFromEvents, runReplyText as deriveRunReplyText, runTurnFallback as deriveRunTurnFallback } from './sessionView'

export function useRunView({
  api,
  authenticated,
  sessions,
  jobs,
  approvals,
  events,
  transcript,
  selectedSessionId,
  setSelectedSessionId,
  selectedJobId,
  setSelectedJobId,
  creatingSession,
  selectedSessionDetail,
  sessionDetailError,
  agentSessionRef,
}: {
  api: ApiCall
  authenticated: boolean
  sessions: Session[]
  jobs: Job[]
  approvals: Approval[]
  events: EventItem[]
  transcript: TranscriptMessage[]
  selectedSessionId: string
  setSelectedSessionId: Dispatch<SetStateAction<string>>
  selectedJobId: string
  setSelectedJobId: Dispatch<SetStateAction<string>>
  creatingSession: boolean
  selectedSessionDetail: SessionDetail | null
  sessionDetailError: string
  agentSessionRef: RefObject<string>
}) {
  const [changesDiff, setChangesDiff] = useState<ChangesDiff>(emptyChangesDiff)
  const [changesResult, setChangesResult] = useState<{ jobId: string; outcome: ChangesOutcome } | null>(null)
  const [explicitRunId, setExplicitRunId] = useState('')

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
  const runsNewestFirst = useMemo(
    () => newestFirstRuns(sessionDetail?.runs || []),
    [sessionDetail?.runs],
  )

  const runsAutoExpandKey = useMemo(
    () => autoExpandKey({
      sessionDetailError, selectedSessionId, activeRefinement,
      runs: sessionDetail?.runs || [], selectedJob, pendingForJob, pendingToolApprovals,
    }),
    [activeRefinement, pendingForJob, pendingToolApprovals, selectedJob, selectedSessionId, sessionDetail?.runs, sessionDetailError],
  )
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
  const changesEventOutcome = useMemo(
    () => outcomeFromEvents(events, changesJobId),
    [changesJobId, events],
  )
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
  const staleTerminalRun = useMemo(
    () => isStaleTerminalRun(selectedJob, explicitRunId, sessionDetail),
    [explicitRunId, selectedJob, sessionDetail],
  )
  // Default to the newest run so an old failed selection does not dominate the Details panel.
  useEffect(() => {
    if (explicitRunId || !sessionDetail?.runs?.length || !staleTerminalRun || !selectedJob) return
    const newest = newestRun(sessionDetail.runs)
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
  const runReplyText = useMemo(
    () => deriveRunReplyText(events, selectedJobId),
    [events, selectedJobId],
  )
  const runTurnFallback = useMemo<TranscriptMessage[]>(
    () => deriveRunTurnFallback({ selectedJob, staleTerminalRun, transcript, selectedSessionId, promptAlreadyInTranscript, runReplyText }),
    [promptAlreadyInTranscript, runReplyText, selectedJob, selectedSessionId, staleTerminalRun, transcript],
  )

  return {
    sessionDetail, selectedJob, selectedSession, pendingForJob, pendingToolApprovals,
    runtimeOwner, toolCalls, activeRefinement, refinementTurn, runsNewestFirst, runsAutoExpandKey,
    changedFilesJob, activeChangedFiles, changesJobId, changedFiles, changesBusy,
    refinementRunning, refinementAwaitingApply, refinementNoChanges, changeApprovalPending,
    changesDiff, changesOutcomeNow, liveAssistantText, staleTerminalRun,
    promptAlreadyInTranscript, runTurnFallback, setChangesResult, setExplicitRunId,
  }
}
