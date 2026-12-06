import { useCallback, useLayoutEffect, useRef } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useBlocker } from "react-router-dom";
import { api } from "../api";
import { activityQueryKey } from "../hooks/use-activity-read";
import { ErrorNotice } from "./common";
import { Button } from "./ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "./ui/dialog";

// React Router honors only one blocker, so this guard also covers unsaved changes in the form that hosts it.
const UNSAVED_MESSAGE = "Your changes are not saved. Leaving this page discards them.";

function useUnsavedChangesWarning(active: boolean) {
  useLayoutEffect(() => {
    if (!active) return;
    const warn = (event: BeforeUnloadEvent) => {
      event.preventDefault();
      event.returnValue = "";
    };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [active]);
}

/** Asks before leaving a form with unsaved changes. Use useContextGenerationGuard instead where a page already mounts it. */
export function useUnsavedChangesGuard(unsaved: boolean) {
  const blocker = useBlocker(({ currentLocation, nextLocation }) => unsaved && currentLocation.pathname !== nextLocation.pathname);
  useUnsavedChangesWarning(unsaved);
  return blocker.state === "blocked" && (
    <Dialog open onOpenChange={(open) => { if (!open) blocker.reset(); }}>
      <DialogContent showCloseButton={false}>
        <DialogHeader>
          <DialogTitle>Leave this page?</DialogTitle>
          <DialogDescription>{UNSAVED_MESSAGE}</DialogDescription>
        </DialogHeader>
        <DialogFooter>
          <Button type="button" variant="outline" onClick={() => blocker.reset()}>Stay</Button>
          <Button type="button" variant="destructive" onClick={() => blocker.proceed()}>Leave</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

export function useContextGenerationGuard(repositoryId: number, generationId?: string, onCancelled?: (id: string) => void, summaryOnly = false, onStay?: () => void, unsaved = false) {
  const handingOff = useRef(false);
  const previousFocus = useRef<HTMLElement | null>(null);
  const handOff = useCallback(() => { handingOff.current = true; }, []);
  const blocker = useBlocker(({ currentLocation, nextLocation }) =>
    (!!generationId && !handingOff.current
      && (currentLocation.pathname !== nextLocation.pathname
        || new URLSearchParams(currentLocation.search).get("tab") !== new URLSearchParams(nextLocation.search).get("tab")))
    || (unsaved && currentLocation.pathname !== nextLocation.pathname));
  const path = `/repositories/${repositoryId}/background/cancel`;
  const cache = useQueryClient();
  const cancel = useMutation({
    mutationFn: (id: string) => api(path, "POST", { generation_id: id }),
    onSuccess: () => { void cache.invalidateQueries({ queryKey: activityQueryKey }); },
  });

  useUnsavedChangesWarning(unsaved && !generationId);
  useLayoutEffect(() => {
    if (!generationId) return;
    const warn = (event: BeforeUnloadEvent) => {
      event.preventDefault();
      event.returnValue = "";
    };
    // pagehide runs only when the browser actually leaves the page.
    const leave = () => { void api(path, "POST", { generation_id: generationId }, undefined, undefined, true).catch(() => {}); };
    window.addEventListener("beforeunload", warn);
    window.addEventListener("pagehide", leave);
    return () => {
      window.removeEventListener("beforeunload", warn);
      window.removeEventListener("pagehide", leave);
    };
  }, [generationId, path]);

  const stay = () => {
    if (blocker.state !== "blocked" || cancel.isPending) return;
    cancel.reset();
    onStay?.();
    blocker.reset();
  };
  const dialog = blocker.state === "blocked" && (
    <Dialog open onOpenChange={(open) => {
      if (!open) stay();
    }}>
      <DialogContent showCloseButton={false}
        onOpenAutoFocus={() => {
          previousFocus.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
        }}
        onCloseAutoFocus={(event) => {
          if (previousFocus.current?.isConnected) {
            event.preventDefault();
            previousFocus.current.focus();
          }
        }}
        onEscapeKeyDown={(event) => { if (cancel.isPending) event.preventDefault(); }}
      >
        <DialogHeader>
          <DialogTitle>{generationId ? "Leave and cancel generation?" : "Leave this page?"}</DialogTitle>
          <DialogDescription>{generationId
            ? <>{summaryOnly ? "The repository summary" : "Project context"} is being generated. Leaving this page cancels the job{unsaved && " and discards your unsaved changes"}.</>
            : unsaved ? UNSAVED_MESSAGE : "Generation has ended."}</DialogDescription>
        </DialogHeader>
        <ErrorNotice error={cancel.error} />
        <DialogFooter>
          <Button type="button" variant="outline" disabled={cancel.isPending} onClick={stay}>Stay</Button>
          <Button type="button" variant="destructive" disabled={cancel.isPending} onClick={async () => {
            if (generationId) {
              try {
                await cancel.mutateAsync(generationId);
                onCancelled?.(generationId);
              } catch {
                return;
              }
            }
            blocker.proceed();
          }}>{cancel.isPending ? "Cancelling…" : generationId ? "Cancel" : "Leave"}</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
  return { dialog, blocked: blocker.state !== "unblocked", handOff };
}
