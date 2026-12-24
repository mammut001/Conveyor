import { type Dispatch, type RefObject, type SetStateAction, useCallback, useEffect, useRef, useState } from 'react';
import type { ChatMessage, HistoryMessage } from './types';
import { mapHistoryMessages } from './history';

const RESUME_LOOKBACK_MS = 15 * 60 * 1000;
const RESUME_WAIT_LIMIT_MS = 10 * 60 * 1000;
const RESUME_POLL_INTERVAL_MS = 3000;
const RESUME_SLOW_POLL_INTERVAL_MS = 10 * 1000;
const RESUME_TICK_TIMEOUT_MS = 15 * 1000;
const INTERIM_KINDS = new Set(['status', 'change_card', 'delegation_card', 'notice']);

function isInterimMessage(m: HistoryMessage | undefined): boolean {
  return Boolean(m?.kind && INTERIM_KINDS.has(m.kind));
}

type ResumeWaitState = {
  sessionId: string;
  jobId: string;
  /** True when following a specific job id (e.g. after background/queued handoff). */
  byId: boolean;
};

function jobHasSession(job: any): boolean {
  return Boolean(
    (typeof job?.chat_id === 'string' && job.chat_id)
    || (typeof job?.session_id === 'string' && job.session_id)
    || (typeof job?.metadata?.session_id === 'string' && job.metadata.session_id),
  );
}

function jobMatchesSession(job: any, sessionId: string): boolean {
  const operatorId = typeof job?.operator_id === 'string' ? job.operator_id : '';
  if (operatorId && sessionId.startsWith('web:') && !sessionId.startsWith(`web:${operatorId}:`)) {
    return false;
  }
  const jobSession = typeof job?.session_id === 'string' && job.session_id
    ? job.session_id
    : typeof job?.metadata?.session_id === 'string'
      ? job.metadata.session_id
      : '';
  const jobChatId = typeof job?.chat_id === 'string' ? job.chat_id : '';
  const prefix = operatorId ? `web:${operatorId}:` : 'web:web-console:';
  if (jobChatId) {
    const sourceChatId = sessionId.startsWith(prefix)
      ? sessionId.slice(prefix.length)
      : sessionId.startsWith('web:web-console:')
        ? sessionId.slice('web:web-console:'.length)
        : sessionId;
    return jobChatId === sourceChatId;
  }
  if (jobSession) {
    return jobSession === sessionId || jobSession.startsWith(`${sessionId}:conversation:`);
  }
  return true;
}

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
  const [resumeWait, setResumeWait] = useState<ResumeWaitState | null>(null);
  // The effect below only runs while a session is open, so a late answer for a
  // conversation the owner has left must not raise the wait in the new one.
  const sessionIdRef = useRef(sessionId);
  sessionIdRef.current = sessionId;

  const startResumeWait = useCallback((jobId: string, sid?: string) => {
    const targetSession = sid || sessionIdRef.current;
    if (!jobId || !targetSession || sessionIdRef.current !== targetSession) return;
    setResumeWait({ sessionId: targetSession, jobId, byId: true });
  }, []);

  const checkResumeWaiting = useCallback(async (msgs: ChatMessage[]) => {
    const askedFor = sessionIdRef.current;
    if (!askedFor || msgs.length === 0) return;
    const lastMessage = [...msgs].reverse().find(m => !m.notice);
    const now = new Date();
    const created = lastMessage ? new Date(lastMessage.created_at) : null;
    const recentUser = Boolean(
      lastMessage
      && lastMessage.role === 'user'
      && created
      && !isNaN(created.getTime())
      && (now.getTime() - created.getTime()) <= RESUME_LOOKBACK_MS,
    );

    try {
      const res = await fetch('/api/jobs', {
        headers: { Authorization: `Bearer ${token}` },
      });
      if (!res.ok) return;
      const data = await res.json();
      const jobs: any[] = Array.isArray(data.jobs) ? data.jobs : [];
      const exactMatch = recentUser
        ? jobs.find(j => (
          j.channel === 'web'
          && (j.state === 'queued' || j.state === 'running')
          && jobMatchesSession(j, askedFor)
          && j.metadata?.original_text === lastMessage?.text
        ))
        : undefined;
      const job = exactMatch || jobs.find(j => (
        j.channel === 'web'
        && (j.state === 'queued' || j.state === 'running')
        && jobHasSession(j)
        && jobMatchesSession(j, askedFor)
      ));
      if (job && !sendingRef.current && sessionIdRef.current === askedFor) {
        const jobId = String(job.id || '');
        setResumeWait({ sessionId: askedFor, jobId, byId: !exactMatch && Boolean(jobId) });
      }
    } catch { }
  }, [token, sendingRef]);
  // Assigned during render so the initial-load effect declared earlier can call it.
  checkResumeWaitingRef.current = checkResumeWaiting;

  // A new message or another conversation ends the wait for the old reply.
  useEffect(() => { if (busy) setResumeWait(null); }, [busy]);
  useEffect(() => {
    setResumeWait(prev => (prev && prev.sessionId === sessionId ? prev : null));
  }, [sessionId]);

  const resumeWaiting = Boolean(resumeWait && resumeWait.sessionId === sessionId && sessionId);
  const waitJobId = resumeWaiting ? (resumeWait?.jobId || '') : '';
  const waitById = resumeWaiting ? Boolean(resumeWait?.byId) : false;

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
      if (!waitById && elapsedVisibleMs() >= RESUME_WAIT_LIMIT_MS) {
        alive = false;
        activeController?.abort();
        setResumeWait(null);
        void loadHistory(sessionId);
        return;
      }
      if (inFlight || document.visibilityState === 'hidden') return;
      inFlight = true;
      const controller = new AbortController();
      activeController = controller;
      const timeoutId = window.setTimeout(() => controller.abort(), RESUME_TICK_TIMEOUT_MS);
      try {
        let lastMessageText: string | undefined;
        if (!waitById) {
          const res = await fetch(`/api/chat/history?session_id=${encodeURIComponent(sessionId)}`, {
            headers: { Authorization: `Bearer ${token}` },
            signal: controller.signal,
          });
          if (!alive || !res.ok) return;
          const data = await res.json();
          if (!alive || !Array.isArray(data.messages)) return;
          const rawMessages = data.messages as HistoryMessage[];
          const lastRaw = [...rawMessages].reverse().find(m => !isInterimMessage(m));
          if (lastRaw && lastRaw.role === 'assistant') {
            setMessages(mapHistoryMessages(rawMessages));
            setResumeWait(null);
            return;
          }
          lastMessageText = lastRaw?.text;
        }

        const jobsRes = await fetch('/api/jobs', {
          headers: { Authorization: `Bearer ${token}` },
          signal: controller.signal,
        });
        if (!alive || !jobsRes.ok) return;
        const jobsData = await jobsRes.json();
        if (!alive) return;
        const jobs: any[] = Array.isArray(jobsData.jobs) ? jobsData.jobs : [];
        const job = waitById
          ? jobs.find(j => (
            j.id === waitJobId
            && j.channel === 'web'
            && (j.state === 'queued' || j.state === 'running')
            && jobMatchesSession(j, sessionId)
          ))
          : jobs.find(j => (
            j.channel === 'web'
            && (j.state === 'queued' || j.state === 'running')
            && jobMatchesSession(j, sessionId)
            && (waitJobId ? j.id === waitJobId : j.metadata?.original_text === lastMessageText)
          ));
        if (!job) {
          setResumeWait(null);
          void loadHistory(sessionId);
        }
      } catch { }
      finally {
        window.clearTimeout(timeoutId);
        if (activeController === controller) activeController = null;
        inFlight = false;
      }
    };

    let timerId: number | null = null;
    const scheduleNext = () => {
      if (!alive) return;
      const delay = waitById && elapsedVisibleMs() >= RESUME_WAIT_LIMIT_MS
        ? RESUME_SLOW_POLL_INTERVAL_MS
        : RESUME_POLL_INTERVAL_MS;
      timerId = window.setTimeout(() => {
        timerId = null;
        void tick();
        scheduleNext();
      }, delay);
    };
    scheduleNext();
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
      if (timerId !== null) window.clearTimeout(timerId);
      document.removeEventListener('visibilitychange', onVisibilityChange);
    };
  }, [resumeWaiting, waitJobId, waitById, sessionId, token, loadHistory, setMessages]);

  return { resumeWaiting, resumeJobId: waitJobId, resumeWaitById: waitById, startResumeWait };
}
