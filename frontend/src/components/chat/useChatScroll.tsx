import { useLayoutEffect, useRef, useState } from "react";
import type { ChatMessage } from "../../api/chat";
import { DownButton } from "../ui/IconButton";

export function useChatScroll(sessionId: string | undefined, last: ChatMessage | undefined) {
  const scrollRef = useRef<HTMLDivElement>(null);
  const contentRef = useRef<HTMLDivElement>(null);
  const following = useRef(true);
  const lastTop = useRef(0);
  const previous = useRef<{ sessionId: string; messageId?: string } | null>(null);
  const [away, setAway] = useState(false);

  function toBottom() {
    const box = scrollRef.current;
    following.current = true;
    if (box) {
      box.scrollTop = box.scrollHeight;
      lastTop.current = box.scrollTop;
    }
    setAway(false);
  }

  function onScroll() {
    const box = scrollRef.current;
    if (!box) return;
    if (box.scrollHeight - box.scrollTop - box.clientHeight <= 1) following.current = true;
    else if (box.scrollTop < lastTop.current) following.current = false;
    lastTop.current = box.scrollTop;
    setAway(!following.current);
  }

  useLayoutEffect(() => {
    const box = scrollRef.current;
    const content = contentRef.current;
    if (!sessionId || !box || !content) {
      previous.current = null;
      return;
    }

    const prior = previous.current;
    previous.current = { sessionId, messageId: last?.id };
    if (prior?.sessionId !== sessionId || last?.role === "user") {
      toBottom();
    } else if (following.current && prior.messageId !== last?.id) {
      const row = content.querySelector<HTMLElement>("[data-last-message]");
      if (row && row.offsetHeight > box.clientHeight - 24) {
        box.scrollTop += row.getBoundingClientRect().top - box.getBoundingClientRect().top - 12;
        following.current = false;
        onScroll();
      } else {
        toBottom();
      }
    }

    const observer = new ResizeObserver(() => {
      if (following.current) toBottom();
      else onScroll();
    });
    observer.observe(box);
    observer.observe(content);
    return () => observer.disconnect();
  }, [sessionId, last?.id, last?.role]);

  const jumpButton = away && sessionId ? (
    <DownButton type="button" title="Scroll to bottom" onClick={toBottom}
      className="absolute bottom-3 left-1/2 z-10 h-8 w-8 -translate-x-1/2 rounded-full shadow-md" />
  ) : null;

  return { scrollRef, contentRef, following, onScroll, jumpButton };
}
