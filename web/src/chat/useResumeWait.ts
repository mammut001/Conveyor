import { type Dispatch, type RefObject, type SetStateAction, useCallback, useEffect, useState } from 'react';
import type { ChatMessage, HistoryMessage } from './types';
import { mapHistoryMessages } from './history';

const RESUME_LOOKBACK_MS = 15 * 60 * 1000;
const RESUME_WAIT_LIMIT_MS = 10 * 60 * 1000;
const RESUME_POLL_INTERVAL_MS = 3000;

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

  const checkResumeWaiting = useCallback(async (msgs: ChatMessage[]) => {
    const lastMessage = [...msgs].reverse().find(m => !m.notice);
    if (!lastMessage || lastMessage.role !== 'user') return;
    const now = new Date();
    const created = new Date(lastMessage.created_at);
    if (isNaN(created.getTime()) || (now.getTime() - created.getTime()) > RESUME_LOOKBACK_MS) return;

    try {
      const res = await fetch('/api/jobs', {
        headers: { Authorization: `Bearer ${token}` },
      });
      if (!res.ok) return;
      const data = await res.json();
      const job = data.jobs.find((j: any) => j.channel === 'web' && (j.state === 'queued' || j.state === 'running') && j.metadata?.original_text === lastMessage.text);
      if (job && !sendingRef.current) setResumeWaiting(true);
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
    const startTime = Date.now();

    const tick = async () => {
      if (!alive || inFlight) return;
      if (Date.now() - startTime > RESUME_WAIT_LIMIT_MS) {
        setResumeWaiting(false);
        return;
      }
      if (document.visibilityState === 'hidden') return;
      inFlight = true;
      try {
        const res = await fetch(`/api/chat/history?session_id=${encodeURIComponent(sessionId)}`, {
          headers: { Authorization: `Bearer ${token}` },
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
        inFlight = false;
      }
    };

    const interval = window.setInterval(() => {
      void tick();
    }, RESUME_POLL_INTERVAL_MS);
    const onVisibilityChange = () => {
      if (document.visibilityState === 'visible') {
        void tick();
      }
    };
    document.addEventListener('visibilitychange', onVisibilityChange);
    return () => {
      alive = false;
      window.clearInterval(interval);
      document.removeEventListener('visibilitychange', onVisibilityChange);
    };
  }, [resumeWaiting, sessionId, token, loadHistory, setMessages]);

  return { resumeWaiting };
}
