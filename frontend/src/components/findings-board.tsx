import { useRef, useState, type ComponentProps, type ReactNode } from "react";
import { Kanban, List } from "lucide-react";
import { useLocation, useSearchParams } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";
import { label } from "../lib/inbox-filters";
import { cn, controlHover, controlSurface } from "../lib/utils";
import { ErrorNotice, Field } from "./common";
import { listPanel } from "./page-header";
import { Button } from "./ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "./ui/dialog";
import { Textarea } from "./ui/textarea";

function savedLayout(key: string) {
  try { return localStorage.getItem(key) ?? "list"; } catch { return "list"; }
}

// Each area keeps its own choice. The board replaces the status tabs, so switching layouts returns to the Findings tab.
export function useFindingsLayout(area: "pulls" | "security") {
  const [params, setParams] = useSearchParams();
  const location = useLocation();
  const layoutKey = `findings-layout:${area}`;
  const board = (params.get("view") ?? savedLayout(layoutKey)) === "board";
  function setBoard(value: boolean) {
    if (value === board) return;
    try { localStorage.setItem(layoutKey, value ? "board" : "list"); } catch { /* The choice still applies to this page. */ }
    const next = new URLSearchParams(params);
    if (value) next.set("view", "board"); else next.delete("view");
    next.delete("tab");
    setParams(next, { state: location.state });
  }
  return [board, setBoard] as const;
}

export function LayoutToggle({ board, onChange }: { board: boolean; onChange: (board: boolean) => void }) {
  // Same segmented surface as the ordering control beside it.
  return <div role="group" aria-label="Findings layout" className={cn(controlSurface, "flex h-9 shrink-0 items-center rounded-lg")}>
    {([["List", false, List], ["Board", true, Kanban]] as const).map(([name, value, Icon], index) => <Button key={name} variant="ghost" size="icon" aria-pressed={board === value}
      aria-label={name} tooltip={name} className={cn(index ? "rounded-l-none" : "rounded-r-none", controlHover, "text-muted-foreground aria-pressed:bg-foreground/10 aria-pressed:text-foreground")}
      onClick={() => onChange(value)}><Icon aria-hidden="true" /></Button>)}
  </div>;
}

export function SyncFrame({ pending, children, className, ...props }: ComponentProps<"div"> & { pending: boolean }) {
  return <div {...props} aria-busy={pending || undefined} className={cn(pending && "bg-primary/5 motion-safe:animate-pulse", className)}>
    {children}{pending && <span className="sr-only">Syncing</span>}
  </div>;
}

export type BoardColumn<T> = { status: string; items: T[]; total: number; empty: string; footer?: ReactNode };
export type BoardReason = { title: string; label: string; confirm: string; description?: string; note?: string };

export function FindingsBoard<T extends { id: string }>({ columns, status, syncTarget, canDrag, allowed, reason, move, renderCard }: {
  columns: BoardColumn<T>[];
  status: (item: T) => string;
  /** A saved change that still waits for outside confirmation, such as GitHub. */
  syncTarget?: (item: T) => string | null;
  canDrag: (item: T) => boolean;
  allowed: (from: string, to: string) => boolean;
  /** The reason prompt for a move, or null when the move needs no reason. */
  reason: (item: T, to: string) => BoardReason | null;
  move: (item: T, to: string, reason: string) => Promise<unknown>;
  renderCard: (item: T) => ReactNode;
}) {
  const cache = useQueryClient();
  const [moving, setMoving] = useState<{ id: string; status: string } | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [dragging, setDragging] = useState<string | null>(null);
  const [over, setOver] = useState<string | null>(null);
  const [asking, setAsking] = useState<{ id: string; to: string; prompt: BoardReason } | null>(null);
  const [text, setText] = useState("");
  // State updates land after the next render, so a ref stops a quick double submit from saving twice.
  const saving = useRef(false);
  const all = columns.flatMap((column) => column.items);
  // Moves use the latest loaded row, so a refetch while dragging or in the dialog is not overwritten.
  const current = (id: string) => all.find((item) => item.id === id);
  const movable = (item: T | undefined, to: string): item is T => !!item && canDrag(item) && allowed(status(item), to);
  async function save(item: T, to: string, reason = "") {
    if (saving.current) return false;
    saving.current = true;
    setError(null);
    setMoving({ id: item.id, status: to });
    try {
      await move(item, to, reason);
      // Hold the card in its new column until the lists reload, so it does not jump back first.
      await cache.invalidateQueries().catch(() => undefined);
      return true;
    } catch (failure) {
      setError(failure);
      return false;
    } finally {
      saving.current = false;
      setMoving(null);
    }
  }
  function drop(to: string) {
    const item = dragging ? current(dragging) : undefined;
    setDragging(null);
    setOver(null);
    // Draggable already blocks these; recheck at drop so a stale drag cannot race a pending move.
    if (moving || asking || !movable(item, to)) return;
    const prompt = reason(item, to);
    if (prompt) { setError(null); setText(""); setAsking({ id: item.id, to, prompt }); } else void save(item, to);
  }
  async function confirm() {
    if (!asking) return;
    const item = current(asking.id);
    if (!movable(item, asking.to)) { setError(new Error("This finding changed. Close this dialog and try again.")); return; }
    if (await save(item, asking.to, text.trim())) setAsking(null);
  }
  function closeAsking() {
    setAsking(null);
    setError(null);
  }
  // Cards show where they will end: an in-flight move or a pending sync sits in its target column.
  // Highlights follow the latest loaded row, the same row a drop checks.
  const dragged = dragging ? current(dragging) : undefined;
  const target = (item: T) => moving?.id === item.id ? moving.status : syncTarget?.(item) ?? status(item);
  return <>
    {!asking && <ErrorNotice error={error as Error | null} />}
    <section aria-label="Findings board" className={cn("grid items-start gap-4", columns.length > 3 ? "lg:grid-cols-2 xl:grid-cols-4" : "lg:grid-cols-3")} aria-busy={!!moving}>
      {columns.map(({ status: column, items: loaded, total: saved, empty, footer }) => {
        const items = all.filter((item) => target(item) === column);
        const total = saved + items.filter((item) => status(item) !== column).length - loaded.filter((item) => target(item) !== column).length;
        const accepts = movable(dragged, column);
        return <section key={column} aria-labelledby={`board-${column}`} className={cn("min-w-0 rounded-xl transition-opacity", dragged && !accepts && status(dragged) !== column && "opacity-50")}
          onDragOver={(event) => { if (!accepts) return; event.preventDefault(); event.dataTransfer.dropEffect = "move"; setOver(column); }}
          onDragLeave={(event) => { if (!event.currentTarget.contains(event.relatedTarget as Node | null)) setOver(null); }}
          onDrop={(event) => { event.preventDefault(); drop(column); }}>
          <h2 id={`board-${column}`} className="mb-2 flex items-baseline gap-2 px-1 text-sm font-medium">{label(column)}<span className="text-xs font-normal tabular-nums text-muted-foreground">{total}</span></h2>
          <div className={cn(listPanel, "flex flex-col", accepts && "outline-2 outline-offset-2 outline-dashed outline-primary/40", over === column && "outline-primary")}>
            {items.length ? items.map((item) => {
              const draggable = canDrag(item) && !moving;
              return <SyncFrame key={item.id} data-testid="board-card" pending={moving?.id === item.id || syncTarget?.(item) != null} draggable={draggable}
                className={cn(draggable && "cursor-grab active:cursor-grabbing", dragging === item.id && "opacity-40")}
                onDragStart={(event) => { event.dataTransfer.effectAllowed = "move"; event.dataTransfer.setData("text/plain", item.id); setDragging(item.id); }}
                onDragEnd={() => { setDragging(null); setOver(null); }}>
                {renderCard(item)}
              </SyncFrame>;
            }) : <p className="px-4 py-6 text-center text-xs text-muted-foreground">{accepts ? "Drop here" : empty}</p>}
            {footer}
          </div>
        </section>;
      })}
    </section>
    <Dialog open={!!asking} onOpenChange={(open) => { if (!open && !moving) closeAsking(); }}>
      <DialogContent showCloseButton={!moving}>
        <form className="space-y-4" onSubmit={(event) => { event.preventDefault(); void confirm(); }}>
          <DialogHeader>
            <DialogTitle>{asking?.prompt.title}</DialogTitle>
            {asking?.prompt.description && <DialogDescription className="line-clamp-2">{asking.prompt.description}</DialogDescription>}
          </DialogHeader>
          <Field label={asking?.prompt.label ?? "Reason"}>{(id) => <Textarea id={id} autoFocus required maxLength={2000} value={text} onChange={(event) => setText(event.target.value)} />}</Field>
          {asking?.prompt.note && <p className="text-xs leading-relaxed text-muted-foreground">{asking.prompt.note}</p>}
          <ErrorNotice error={error as Error | null} />
          <DialogFooter>
            <Button type="button" variant="outline" disabled={!!moving} onClick={closeAsking}>Cancel</Button>
            <Button disabled={!text.trim() || !!moving}>{moving ? "Saving…" : asking?.prompt.confirm}</Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  </>;
}
