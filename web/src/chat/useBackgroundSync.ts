import { type Dispatch, type RefObject, type SetStateAction, useEffect, useRef } from 'react';
import type { ChatMessage, HistoryMessage } from './types';
import { cardSignature, cardSignatureOf, mapHistoryMessages } from './history';

export function useBackgroundSync({
  active,
  sessionId,
  busy,
  resumeWaiting,
  token,
  sendingRef,
  historyVersionRef,
  setMessages,
}: {
  active: boolean;
  sessionId: string;
  busy: boolean;
  resumeWaiting: boolean;
  token: string;
  sendingRef: RefObject<boolean>;
  historyVersionRef: RefObject<number>;
  setMessages: Dispatch<SetStateAction<ChatMessage[]>>;
}) {
  // Quietly pick up background messages (e.g. goal finish reports) when returning
  // to 对话 or while idle, without ever wiping in-memory messages on empty mocks.
  const wasActiveRef = useRef(active);
  useEffect(() => {
    const becameActive = active && !wasActiveRef.current;
    wasActiveRef.current = active;
    if (!active || !sessionId || busy || resumeWaiting) return;
    let alive = true;
    const syncNewMessages = async () => {
      if (!alive || sendingRef.current) return;
      const versionAtStart = historyVersionRef.current;
      try {
        const res = await fetch(`/api/chat/history?session_id=${encodeURIComponent(sessionId)}`, {
          headers: { Authorization: `Bearer ${token}` },
        });
        if (!alive || !res.ok || versionAtStart !== historyVersionRef.current || sendingRef.current) return;
        const data = await res.json();
        if (!alive || !Array.isArray(data.messages) || versionAtStart !== historyVersionRef.current) return;
        const incoming = data.messages as HistoryMessage[];
        setMessages(prev => {
          if (incoming.length > prev.length) return mapHistoryMessages(incoming);
          // Same rows, but a card moved on (approved in 待处理, a delegation finished): refresh it.
          if (incoming.length === prev.length && cardSignature(incoming) !== cardSignatureOf(prev)) {
            return mapHistoryMessages(incoming);
          }
          return prev;
        });
      } catch {
        // background refresh never surfaces transient errors
      }
    };
    if (becameActive) {
      void syncNewMessages();
    }
    const timer = window.setInterval(() => {
      if (document.visibilityState !== 'hidden') {
        void syncNewMessages();
      }
    }, 15_000);
    return () => {
      alive = false;
      window.clearInterval(timer);
    };
  }, [active, sessionId, busy, resumeWaiting, token]);
}
