import type { JobEvent as EventItem } from '../jobEvents'
import { terminalJobState, type TranscriptMessage } from '../runtime'
import { changesOutcome, type ChangesOutcome } from '../taskText'
import type { ActiveRefinement, Approval, Job, RunSummary, SessionDetail } from './consoleModel'

export function newestFirstRuns(runs: RunSummary[]): RunSummary[] {
  const at = (value?: string) => Date.parse(value || '') || 0
  return [...runs].sort((a, b) => at(b.created_at) - at(a.created_at))
}

export function autoExpandKey({
  sessionDetailError,
  selectedSessionId,
  activeRefinement,
  runs,
  selectedJob,
  pendingForJob,
  pendingToolApprovals,
}: {
  sessionDetailError: string
  selectedSessionId: string
  activeRefinement: ActiveRefinement | null
  runs: RunSummary[]
  selectedJob: Job | undefined
  pendingForJob: Approval[]
  pendingToolApprovals: Approval[]
}): string | null {
  if (sessionDetailError) return `err:${selectedSessionId}`
  if (activeRefinement) return `refinement:${selectedSessionId}:${activeRefinement.chain_id}:${activeRefinement.turn_count}`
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
}

export function outcomeFromEvents(events: EventItem[], changesJobId: string): ChangesOutcome | null {
  const done = [...events].reverse().find(item => item.job_id === changesJobId && (item.kind === 'apply.completed' || item.kind === 'discard.completed'))
  return done ? changesOutcome(done.kind.split('.')[0], 'accepted', String(done.payload.result || '')) : null
}

export function isStaleTerminalRun(selectedJob: Job | undefined, explicitRunId: string, sessionDetail: SessionDetail | null): boolean {
  if (!selectedJob || selectedJob.id === explicitRunId || !terminalJobState(selectedJob.state) || selectedJob.state === 'completed') return false
  const at = (value?: string) => Date.parse(value || '') || 0
  return [...(sessionDetail?.runs || []), ...(sessionDetail?.jobs || [])].some(run => run.id !== selectedJob.id && at(run.created_at) > at(selectedJob.created_at))
}

export function newestRun(runs: RunSummary[]): RunSummary {
  const at = (value?: string) => Date.parse(value || '') || 0
  return runs.reduce<RunSummary>(
    (best, r) => (!best || at(r.created_at) > at(best.created_at) ? r : best),
    runs[0],
  )
}

export function runReplyText(events: EventItem[], selectedJobId: string): string {
  if (!selectedJobId) return ''
  const done = [...events].reverse().find(item => item.job_id === selectedJobId && (item.kind === 'assistant.completed' || item.kind === 'assistant.failed'))
  return done ? String(done.payload.text || '') : ''
}

export function runTurnFallback({
  selectedJob,
  staleTerminalRun,
  transcript,
  selectedSessionId,
  promptAlreadyInTranscript,
  runReplyText,
}: {
  selectedJob: Job | undefined
  staleTerminalRun: boolean
  transcript: TranscriptMessage[]
  selectedSessionId: string
  promptAlreadyInTranscript: boolean
  runReplyText: string
}): TranscriptMessage[] {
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
}
