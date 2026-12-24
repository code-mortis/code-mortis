import { useEffect, useState } from "react";

export const chatPhases = {
  queued: "Answer queued…",
  researching: "Finding repository evidence…",
  planning: "Preparing the feature plan…",
  answering: "Writing the answer…",
  checking: "Checking the answer and sources…",
} as const;

export type ChatProgress = { phase: keyof typeof chatPhases; text: string; retryAt?: number };
type Update = { path: string; progress?: ChatProgress; blocked?: boolean };

export function useRepositoryChatProgress(path: string | null, refresh: () => Promise<boolean>) {
  const [update, setUpdate] = useState<Update>();
  useEffect(() => {
    setUpdate(undefined);
    if (!path || typeof EventSource === "undefined") return;
    let source: EventSource | undefined;
    let retry: ReturnType<typeof setTimeout> | undefined;
    let failures = 0;
    let disposed = false;
    const close = () => { source?.close(); source = undefined; };

    function check(reconnect: boolean, blocked = false) {
      close();
      if (blocked) setUpdate({ path: path!, blocked: true });
      void refresh().then((stillActive) => {
        if (disposed) return;
        if (blocked) setUpdate({ path: path! });
        if (reconnect && stillActive && failures < 3) {
          failures += 1;
          retry = setTimeout(connect, 1000 * 2 ** (failures - 1));
        }
      });
    }

    function connect() {
      if (disposed) return;
      const current = new EventSource(path!);
      source = current;
      current.addEventListener("progress", (event: MessageEvent<string>) => {
        if (disposed || source !== current) return;
        try {
          const payload: unknown = JSON.parse(event.data);
          if (payload && typeof payload === "object" && "phase" in payload && "text" in payload &&
              typeof payload.phase === "string" && Object.hasOwn(chatPhases, payload.phase) && typeof payload.text === "string") {
            failures = 0; // Retry each drop of a long turn; only consecutive failures stop reconnecting.
            const retryAt = "retry_at" in payload && typeof payload.retry_at === "number" ? payload.retry_at : undefined;
            setUpdate({ path: path!, progress: { phase: payload.phase as ChatProgress["phase"], text: payload.text.slice(0, 12000), retryAt } });
          }
        } catch { /* A malformed event cannot replace an authorized preview. */ }
      });
      current.addEventListener("end", () => {
        if (!disposed && source === current) check(false);
      });
      current.addEventListener("unavailable", () => {
        if (!disposed && source === current) check(false, true);
      });
      current.onerror = () => {
        if (!disposed && source === current) {
          setUpdate({ path: path! });
          check(true);
        }
      };
    }
    connect();

    return () => {
      disposed = true;
      close();
      clearTimeout(retry);
    };
  }, [path, refresh]);
  return path && update?.path === path ? update : undefined;
}
