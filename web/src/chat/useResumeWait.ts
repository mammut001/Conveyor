import { type Dispatch, type RefObject, type SetStateAction, useCallback, useEffect, useRef, useState } from 'react';
import type { ChatMessage, HistoryMessage } from './types';
import { mapHistoryMessages } from './history';

const RESUME_LOOKBACK_MS = 15 * 60 * 1000;
const RESUME_WAIT_LIMIT_MS = 10 * 60 * 1000;
const RESUME_POLL_INTERVAL_MS = 3000;
const RESUME_TICK_TIMEOUT_MS = 15 * 1000;

export function useResumeWait({
  sessionId,
  busy,
  token,
  sendingRef,
  checkResumeWaitingRef,
  setMessages,
  loadHistory,
}: {
  sessionId: string;
  busy: boolean;
  token: string;
  sendingRef: RefObject<boolean>;
  checkResumeWaitingRef: RefObject<(msgs: ChatMessage[]) => Promise<void>>;
  setMessages: Dispatch<SetStateAction<ChatMessage[]>>;
  loadHistory: (sid: string) => Promise<HistoryMessage[] | null>;
}) {
  const [resumeWaiting, setResumeWaiting] = useState(false);
  // The effect below only runs while a session is open, so a late answer for a
  // conversation the owner has left must not raise the wait in the new one.
  const sessionIdRef = useRef(sessionId);
  sessionIdRef.current = sessionId;

  const checkResumeWaiting = useCallback(async (msgs: ChatMessage[]) => {
    const lastMessage = [...msgs].reverse().find(m => !m.notice);
    if (!lastMessage || lastMessage.role !== 'user') return;
    const now = new Date();
    const created = new Date(lastMessage.created_at);
    if (isNaN(created.getTime()) || (now.getTime() - created.getTime()) > RESUME_LOOKBACK_MS) return;
    const askedFor = sessionIdRef.current;

    try {
      const res = await fetch('/api/jobs', {
        headers: { Authorization: `Bearer ${token}` },
      });
      if (!res.ok) return;
      const data = await res.json();
      const job = data.jobs.find((j: any) => j.channel === 'web' && (j.state === 'queued' || j.state === 'running') && j.metadata?.original_text === lastMessage.text);
      if (job && !sendingRef.current && sessionIdRef.current === askedFor) setResumeWaiting(true);
    } catch { }
  }, [token, sendingRef]);
  // Assigned during render so the initial-load effect declared earlier can call it.
  checkResumeWaitingRef.current = checkResumeWaiting;

  // A new message or another conversation ends the wait for the old reply.
  useEffect(() => { if (busy) setResumeWaiting(false); }, [busy]);
  useEffect(() => { setResumeWaiting(false); }, [sessionId]);

  useEffect(() => {
    if (!resumeWaiting || !sessionId) return;
    let alive = true;
    let inFlight = false;
    let activeController: AbortController | null = null;
    // Track only visible time so being hidden past the limit does not end the wait early.
    let visibleMs = 0;
    let visibleSince: number | null = document.visibilityState === 'hidden' ? null : Date.now();

    const syncVisibilityClock = (now: number) => {
      if (document.visibilityState === 'hidden') {
        if (visibleSince !== null) {
          visibleMs += now - visibleSince;
          visibleSince = null;
        }
      } else if (visibleSince === null) {
        visibleSince = now;
      }
    };

    const elapsedVisibleMs = (now = Date.now()) => {
      syncVisibilityClock(now);
      return visibleMs + (visibleSince === null ? 0 : now - visibleSince);
    };

    const tick = async () => {
      if (!alive) return;
      if (elapsedVisibleMs() >= RESUME_WAIT_LIMIT_MS) {
        alive = false;
        activeController?.abort();
        setResumeWaiting(false);
        void loadHistory(sessionId);
        return;
      }
      if (inFlight || document.visibilityState === 'hidden') return;
      inFlight = true;
      const controller = new AbortController();
      activeController = controller;
      const timeoutId = window.setTimeout(() => controller.abort(), RESUME_TICK_TIMEOUT_MS);
      try {
        const res = await fetch(`/api/chat/history?session_id=${encodeURIComponent(sessionId)}`, {
          headers: { Authorization: `Bearer ${token}` },
          signal: controller.signal,
        });
        if (!alive || !res.ok) return;
        const data = await res.json();
        if (!alive || !Array.isArray(data.messages)) return;
        const newMessages = mapHistoryMessages(data.messages);
        const lastMessage = [...newMessages].reverse().find(m => !m.notice);
        if (lastMessage && lastMessage.role === 'assistant') {
          setMessages(newMessages);
          setResumeWaiting(false);
          return;
        }

        const jobsRes = await fetch('/api/jobs', {
          headers: { Authorization: `Bearer ${token}` },
          signal: controller.signal,
        });
        if (!alive || !jobsRes.ok) return;
        const jobsData = await jobsRes.json();
        if (!alive) return;
        const job = jobsData.jobs.find((j: any) => j.channel === 'web' && (j.state === 'queued' || j.state === 'running') && j.metadata?.original_text === lastMessage?.text);
        if (!job) {
          setResumeWaiting(false);
          void loadHistory(sessionId);
        }
      } catch { }
      finally {
        window.clearTimeout(timeoutId);
        if (activeController === controller) activeController = null;
        inFlight = false;
      }
    };

    const interval = window.setInterval(() => {
      void tick();
    }, RESUME_POLL_INTERVAL_MS);
    const onVisibilityChange = () => {
      syncVisibilityClock(Date.now());
      if (document.visibilityState === 'visible') {
        void tick();
      }
    };
    document.addEventListener('visibilitychange', onVisibilityChange);
    return () => {
      alive = false;
      activeController?.abort();
      window.clearInterval(interval);
      document.removeEventListener('visibilitychange', onVisibilityChange);
    };
  }, [resumeWaiting, sessionId, token, loadHistory, setMessages]);

  return { resumeWaiting: resumeWaiting && Boolean(sessionId) };
}
