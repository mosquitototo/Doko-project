import { useEffect, useState, type Dispatch, type SetStateAction } from "react";
import { fetchChatRun, withChatResponse, type ChatRun, type ChatSession } from "../../api/chat";

export function useChatRunPolling(
  run: ChatRun | null,
  setRun: Dispatch<SetStateAction<ChatRun | null>>,
  sessionId: string | undefined,
  setSession: Dispatch<SetStateAction<ChatSession | null>>,
) {
  const [interrupted, setInterrupted] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const runId = run?.status === "queued" || run?.status === "running" ? run.id : null;

  useEffect(() => {
    if (run?.status !== "completed" || !run.response_text) return;
    setSession(current => {
      if (!current || current.id !== sessionId) return current;
      const messages = withChatResponse(current.messages ?? [], run);
      return messages === current.messages ? current : { ...current, messages };
    });
  }, [run, sessionId, setSession]);

  useEffect(() => {
    setInterrupted(false);
    if (!runId || !sessionId) return;

    const controller = new AbortController();
    let failures = 0;
    let timer: number;
    const poll = async () => {
      try {
        const updated = await fetchChatRun(runId, controller.signal);
        if (controller.signal.aborted) return;
        failures = 0;
        setRun(current => current?.id === runId ? updated : current);
        if (updated.status !== "queued" && updated.status !== "running") return;
      } catch (error) {
        if (controller.signal.aborted) return;
        const status = (error as { response?: { status?: number } })?.response?.status;
        const transient = !status || status === 408 || status === 429 || status >= 500;
        if (!transient || ++failures > 3) {
          setInterrupted(true);
          return;
        }
      }
      timer = window.setTimeout(poll, 1500 * 2 ** Math.max(0, failures - 1));
    };

    timer = window.setTimeout(poll, 1500);
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [runId, sessionId, attempt, setRun]);

  return interrupted && runId ? (
    <div role="alert" className="flex items-center gap-3 text-sm text-muted-foreground">
      Response tracking interrupted.
      <button type="button" className="font-medium text-foreground underline" onClick={() => setAttempt(n => n + 1)}>Retry</button>
    </div>
  ) : null;
}
