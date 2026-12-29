import { useEffect, useRef, useState, type Dispatch, type FormEvent, type SetStateAction } from 'react'
import type { ApiCall } from '../http/request'
import { shellErrorText } from './shellNav'
import type { Job } from './consoleModel'

export function useTaskComposer({
  api,
  busy,
  setBusy,
  setError,
  executionOnly,
  setExecutionOnly,
  setCreatingSession,
  setExplicitRunId,
  selectedSessionId,
  setSelectedSessionId,
  setSelectedJobId,
  selectedJob,
  refresh,
  refreshTranscript,
}: {
  api: ApiCall
  busy: boolean
  setBusy: Dispatch<SetStateAction<boolean>>
  setError: Dispatch<SetStateAction<string>>
  executionOnly: boolean
  setExecutionOnly: Dispatch<SetStateAction<boolean>>
  setCreatingSession: Dispatch<SetStateAction<boolean>>
  setExplicitRunId: Dispatch<SetStateAction<string>>
  selectedSessionId: string
  setSelectedSessionId: Dispatch<SetStateAction<string>>
  setSelectedJobId: Dispatch<SetStateAction<string>>
  selectedJob: Job | undefined
  refresh: () => Promise<void>
  refreshTranscript: () => Promise<void>
}) {
  const [prompt, setPrompt] = useState('')
  const [mode, setMode] = useState<'run' | 'fix'>('run')
  // POST /api/tasks failed: the reason sits next to the composer, never only as a border.
  const [submitError, setSubmitError] = useState<{ text: string; detail?: string } | null>(null)
  // The draft is cleared once the server accepts it; if the run then fails, give it back.
  const lastSubmitted = useRef<{ jobId: string; prompt: string; mode: 'run' | 'fix' } | null>(null)
  useEffect(() => {
    const sent = lastSubmitted.current
    if (!sent || selectedJob?.id !== sent.jobId || selectedJob.state !== 'failed') return
    lastSubmitted.current = null
    setPrompt(current => current.trim() ? current : sent.prompt)
    setMode(sent.mode)
  }, [selectedJob])

  // One place sends to 任务: the composer's 发送 and the 重试 button on a failure line (N24).
  async function sendPrompt(text: string, executionOnlySend = executionOnly) {
    const body = text.trim()
    if (!body || busy) return
    setBusy(true); setError(''); setSubmitError(null)
    try {
      const result = await api<{ job_id: string; session_id?: string }>('/api/tasks', {
        json: { prompt: body, mode, session_id: selectedSessionId || undefined, execution_only: executionOnlySend },
      })
      // Without the reply, the lists that are read again below show the run.
      lastSubmitted.current = result?.job_id ? { jobId: result.job_id, prompt: body, mode } : null
      setPrompt('')
      setExplicitRunId('')
      setExecutionOnly(false)
      setCreatingSession(false)
      if (result?.session_id) setSelectedSessionId(result.session_id)
      setSelectedJobId(result?.job_id || '')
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

  return { prompt, setPrompt, mode, setMode, submitError, setSubmitError, sendPrompt, submit }
}
