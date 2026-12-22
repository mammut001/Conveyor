import { useEffect, useRef, type Dispatch, type RefObject, type SetStateAction } from 'react'
import { shouldRefreshForEvent } from '../approvalFreshness'
import { mergeJobEvents, type JobEvent as EventItem } from '../jobEvents'

export function useJobEvents({
  api,
  authenticated,
  refresh,
  refreshTranscript,
  selectedJobId,
  token,
  lastSequence,
  setEvents,
  setRealtimeState,
  setError,
}: {
  api: <T>(path: string, init?: RequestInit) => Promise<T>
  authenticated: boolean
  refresh: () => Promise<void>
  refreshTranscript: () => Promise<void>
  selectedJobId: string
  token: string
  lastSequence: RefObject<number>
  setEvents: Dispatch<SetStateAction<EventItem[]>>
  setRealtimeState: Dispatch<SetStateAction<'connecting' | 'live' | 'reconnecting'>>
  setError: Dispatch<SetStateAction<string>>
}) {
  const refreshRef = useRef(refresh)
  refreshRef.current = refresh
  const refreshTranscriptRef = useRef(refreshTranscript)
  refreshTranscriptRef.current = refreshTranscript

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
        if (!stopped) { void refreshRef.current(); void refreshTranscriptRef.current() }
      }, 250)
    }
    lastSequence.current = 0; setEvents([]); setRealtimeState('connecting')

    const connect = async () => {
      if (stopped) return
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
          const batch: EventItem[] = []
          try {
            for (const frame of frames) {
              const line = frame.split('\n').find(part => part.startsWith('data: ')); if (!line) continue
              const event = JSON.parse(line.slice(6)) as EventItem
              lastSequence.current = Math.max(lastSequence.current, event.sequence)
              batch.push(event)
              if (shouldRefreshForEvent(event.kind)) {
                scheduleRefresh()
              }
            }
          } finally {
            // Apply events parsed before a malformed frame throws out of the loop.
            if (batch.length > 0 && !stopped) setEvents(previous => mergeJobEvents(previous, batch))
          }
        }
      } catch { /* reconnect below unless the selection changed */ }
      finally { connection.abort() }
      if (!stopped) {
        setRealtimeState('reconnecting')
        retry = window.setTimeout(() => void connect(), 1500)
      }
    }
    // Wait for the initial replay to settle so the stream starts after its last sequence.
    void api<{ events: EventItem[] }>(`/api/jobs/${selectedJobId}/events`).then(({ events: initial }) => {
      if (stopped) return
      setEvents(previous => mergeJobEvents(previous, initial))
      for (const event of initial) lastSequence.current = Math.max(lastSequence.current, event.sequence)
    }).catch(reason => {
      if (!stopped) setError(reason instanceof Error ? reason.message : String(reason))
    }).finally(() => {
      if (!stopped) void connect()
    })
    return () => {
      stopped = true; controller?.abort()
      if (retry) window.clearTimeout(retry)
      if (refreshTimer !== undefined) window.clearTimeout(refreshTimer)
    }
  }, [api, authenticated, selectedJobId, token])
}
