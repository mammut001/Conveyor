import { type HTMLAttributes, type RefObject, useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import type { ChatError, ChatMessage, SubagentProgress } from './types';

export function useChatScroll({
  streamRef,
  contentRef,
  textareaRef,
  active,
  input,
  messages,
  streamingDelta,
  statusText,
  subagents,
  error,
}: {
  streamRef: RefObject<HTMLDivElement | null>;
  contentRef: RefObject<HTMLDivElement | null>;
  textareaRef: RefObject<HTMLTextAreaElement | null>;
  active: boolean;
  input: string;
  messages: ChatMessage[];
  streamingDelta: string;
  statusText: string;
  subagents: SubagentProgress[];
  error: ChatError | null;
}) {
  const lastScrollTopRef = useRef(0);
  const lastClientHeightRef = useRef(0);
  const followStreamRef = useRef(true);
  const adjustingLayoutRef = useRef(false);
  const adjustingRafRef = useRef<number | null>(null);
  const lastUserScrollAtRef = useRef(0);
  const [showLatest, setShowLatest] = useState(false);
  const [unseen, setUnseen] = useState(false);

  const scheduleClearAdjusting = useCallback(() => {
    if (adjustingRafRef.current !== null) {
      cancelAnimationFrame(adjustingRafRef.current);
    }
    adjustingRafRef.current = requestAnimationFrame(() => {
      adjustingRafRef.current = null;
      adjustingLayoutRef.current = false;
    });
  }, []);

  useEffect(() => () => {
    if (adjustingRafRef.current !== null) {
      cancelAnimationFrame(adjustingRafRef.current);
      adjustingRafRef.current = null;
    }
  }, []);

  const scrollToLatest = useCallback(() => {
    const node = streamRef.current;
    if (node) {
      adjustingLayoutRef.current = true;
      node.scrollTo({ top: node.scrollHeight, behavior: 'instant' });
      lastScrollTopRef.current = node.scrollTop;
      lastClientHeightRef.current = node.clientHeight;
      scheduleClearAdjusting();
    }
  }, [scheduleClearAdjusting]);

  useLayoutEffect(() => {
    if (active && followStreamRef.current) scrollToLatest();
  }, [active, messages, streamingDelta, statusText, subagents, error, scrollToLatest]);

  // New content while the reader is up in the history: offer a jump instead of moving them.
  useEffect(() => {
    if (!followStreamRef.current) setUnseen(true);
  }, [messages, streamingDelta]);

  // Markdown can finish loading after the message render; viewport changes can
  // also reflow a long answer. Follow those size changes only for readers at end.
  useEffect(() => {
    if (!active || !streamRef.current || !contentRef.current) return;
    const observer = new ResizeObserver(() => {
      if (followStreamRef.current) scrollToLatest();
    });
    observer.observe(streamRef.current);
    observer.observe(contentRef.current);
    return () => observer.disconnect();
  }, [active, scrollToLatest]);

  // The box grows with its text (1 to about 8 lines), then scrolls.
  const resizeComposer = useCallback(() => {
    const node = textareaRef.current;
    if (!node || node.offsetParent === null) return;
    // Measuring briefly collapses the box, which lets the browser clamp the
    // message list's scroll position; put the reader back where they were.
    const stream = streamRef.current;
    const previousTop = stream?.scrollTop ?? 0;
    lastUserScrollAtRef.current = 0;
    adjustingLayoutRef.current = true;
    node.style.height = 'auto';
    const max = parseFloat(getComputedStyle(node).maxHeight) || 200;
    node.style.height = `${Math.min(node.scrollHeight, max)}px`;
    node.style.overflowY = node.scrollHeight > max ? 'auto' : 'hidden';
    if (stream) {
      stream.scrollTo({ top: followStreamRef.current ? stream.scrollHeight : previousTop, behavior: 'instant' });
      lastScrollTopRef.current = stream.scrollTop;
      lastClientHeightRef.current = stream.clientHeight;
    }
    scheduleClearAdjusting();
  }, [scheduleClearAdjusting]);
  useLayoutEffect(() => { resizeComposer(); }, [input, active, resizeComposer]);
  useEffect(() => {
    window.addEventListener('resize', resizeComposer);
    return () => window.removeEventListener('resize', resizeComposer);
  }, [resizeComposer]);
  useEffect(() => {
    if (streamRef.current) lastClientHeightRef.current = streamRef.current.clientHeight;
  }, []);

  const jumpToLatest = () => {
    followStreamRef.current = true;
    lastUserScrollAtRef.current = 0;
    setShowLatest(false);
    setUnseen(false);
    scrollToLatest();
  };

  const resetFollow = () => {
    followStreamRef.current = true;
    lastUserScrollAtRef.current = 0;
    setShowLatest(false);
    setUnseen(false);
  };

  const streamHandlers: HTMLAttributes<HTMLDivElement> = {
    onWheel: e => {
      if (e.deltaY < 0) lastUserScrollAtRef.current = performance.now();
    },
    onTouchMove: () => {
      lastUserScrollAtRef.current = performance.now();
    },
    onKeyDown: e => {
      if (e.key === 'ArrowUp' || e.key === 'PageUp' || e.key === 'Home' || (e.key === ' ' && e.shiftKey)) {
        lastUserScrollAtRef.current = performance.now();
      }
    },
    onPointerDown: e => {
      if (e.target === e.currentTarget) lastUserScrollAtRef.current = performance.now();
    },
    onScroll: e => {
      const node = e.currentTarget;
      const isSyntheticScroll = !e.nativeEvent.isTrusted;
      const recentUserInput = performance.now() - lastUserScrollAtRef.current < 250;
      const resized = node.clientHeight !== lastClientHeightRef.current;
      const scrollDecreased = node.scrollTop < lastScrollTopRef.current;

      // Ignore layout/resize-induced scroll clamping unless a real user scroll or explicit synthetic scroll occurred.
      if (adjustingLayoutRef.current && !recentUserInput && !isSyntheticScroll) {
        lastScrollTopRef.current = node.scrollTop;
        lastClientHeightRef.current = node.clientHeight;
        return;
      }

      lastClientHeightRef.current = node.clientHeight;
      const nearBottom = node.scrollHeight - node.scrollTop - node.clientHeight < 80;
      if (nearBottom) {
        followStreamRef.current = true;
      } else if (
        scrollDecreased
        && (recentUserInput || isSyntheticScroll || (!adjustingLayoutRef.current && !resized))
      ) {
        followStreamRef.current = false;
      }
      lastScrollTopRef.current = node.scrollTop;
      setShowLatest(!followStreamRef.current);
      if (followStreamRef.current) setUnseen(false);
    },
  };

  return { showLatest, unseen, jumpToLatest, resetFollow, streamHandlers };
}
