import { lazy, Suspense, useRef, useState, type FormEvent } from "react";
import { CircleDot, GitPullRequest, Play, ShieldCheck } from "lucide-react";
import { Link, useNavigate } from "react-router-dom";
import { toast } from "sonner";
import { useAction, useApi, type Schema } from "../api";
import { ErrorNotice } from "./common";
import { Button } from "./ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "./ui/dialog";
import { Textarea } from "./ui/textarea";

export type ChatAction = Extract<Schema["ChatAnswer"]["artifacts"][number], { kind: "action" }>;

const ScanDialog = lazy(() => import("../security").then((module) => ({ default: module.ScanDialog })));

const statusLabels: Record<string, string> = {
  open: "Reopen", resolved: "Mark resolved", dismissed: "Dismiss", false_positive: "Mark false positive", accepted_risk: "Accept risk",
};

// The chat proposes; the person confirms here, and the existing endpoint checks their permission again.
export function ChatActionCard({ action, repositoryId, enabled, chatBranch }: {
  action: ChatAction; repositoryId: string; enabled: boolean; chatBranch?: string | null;
}) {
  const [open, setOpen] = useState(false);
  const target = action.resolved;
  const Icon = action.action === "start_review" ? GitPullRequest : action.action === "start_scan" ? ShieldCheck : CircleDot;
  const label = action.action === "start_review" ? "Start review" : action.action === "start_scan" ? "Run scan"
    : statusLabels[action.status ?? ""] ?? "Change status";
  // Answers saved before the server resolved targets cannot run.
  const ready = Boolean(target) && (action.action === "start_scan" || Boolean(target?.pull_request_id || target?.finding_id));
  return <section aria-label={action.title} className="flex items-start gap-3 rounded-lg border bg-card p-3">
    <Icon aria-hidden="true" className="mt-0.5 size-4 shrink-0 text-primary" />
    <div className="min-w-0 flex-1 space-y-0.5">
      <h4 className="wrap-anywhere text-sm font-medium">{action.title}</h4>
      <p className="wrap-anywhere text-xs leading-relaxed text-muted-foreground">{action.rationale}</p>
      {/* Scans always cover the default branch, so a branch chat says which branch it is not. */}
      {action.action === "start_scan" && chatBranch && <p className="wrap-anywhere text-xs font-medium text-muted-foreground">
        Scans the default branch, not <code>{chatBranch}</code>.</p>}
    </div>
    <Button type="button" size="sm" variant="outline" className="shrink-0 pointer-coarse:min-h-11" disabled={!enabled || !ready}
      onClick={() => setOpen(true)}><Play aria-hidden="true" className="size-3.5" />{label}</Button>
    {open && (action.action === "start_scan"
      ? <Suspense fallback={null}><ScanDialog repositoryId={Number(repositoryId)} onClose={() => setOpen(false)} /></Suspense>
      : <ConfirmAction action={action} label={label} onClose={() => setOpen(false)} />)}
  </section>;
}

function ConfirmAction({ action, label, onClose }: { action: ChatAction; label: string; onClose: () => void }) {
  const navigate = useNavigate();
  const mutation = useAction<{ id?: string }>();
  const target = action.resolved!;
  const scan = target.finding_kind === "scan";
  const finding = action.action === "set_finding_status";
  const needsReason = finding && (scan || action.status === "dismissed");
  // The rationale is the model's text, so it is a hint; the saved reason must be the person's own.
  const [reason, setReason] = useState("");
  const submitting = useRef(false);
  const path = finding ? (scan ? "/security/findings/" : "/findings/") + target.finding_id : "";
  // Show the live state, and send the version the person saw, so a newer decision is never overwritten silently.
  const current = useApi<{ finding?: { version?: number; state?: string; status?: string } }>(path, false, finding);
  const state = current.data?.finding?.state ?? current.data?.finding?.status;
  const findingLink = target.record_id && (scan ? "/security/scans/" : "/runs/") + encodeURIComponent(target.record_id)
    + "?" + new URLSearchParams({ finding: target.finding_id ?? "" });
  const description = finding
    ? `${label} for this ${scan ? "security" : "review"} finding. The change is recorded with your name and reason.`
    : `Start a new review of pull request #${target.pull_number ?? ""}. This uses the repository's review connection and budget.`;
  const rows = finding
    ? [["Finding", target.label], ["File", target.path], ["Severity", target.severity],
      ["Current status", current.isPending ? "Loading…" : state?.replaceAll("_", " ")]]
    : [["Pull request", "#" + (target.pull_number ?? "") + (target.label ? " · " + target.label : "")]];

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (submitting.current) return;
    submitting.current = true;
    try { await run(); } finally { submitting.current = false; }
  }

  async function run() {
    if (!finding) {
      const started = await mutation.mutateAsync({ path: `/pulls/${target.pull_request_id}/runs`, body: {} }).catch(() => null);
      if (!started) return;
      onClose();
      toast.success("Review started", { action: { label: "View run", onClick: () => navigate(`/runs/${started.id}`) } });
      return;
    }
    const body = scan ? { state: action.status, reason: reason.trim(), version: current.data?.finding?.version }
      : { status: action.status, reason: reason.trim() };
    if (await mutation.mutateAsync({ path, method: "PATCH", body }).catch(() => null) === null) return;
    onClose();
    // A published review finding changes after its GitHub thread syncs.
    toast.success("Finding status change requested");
  }

  return <Dialog open onOpenChange={(open) => { if (!open) onClose(); }}>
    <DialogContent className="sm:max-w-lg">
      <form onSubmit={submit} className="space-y-4">
        <DialogHeader>
          <DialogTitle>{action.title}</DialogTitle>
          <DialogDescription>{description}</DialogDescription>
        </DialogHeader>
        <dl aria-label="Action target" className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 rounded-md border bg-muted/30 p-3 text-sm">
          {rows.filter(([, value]) => value).map(([name, value]) => <div key={name} className="contents">
            <dt className="text-muted-foreground">{name}</dt><dd className="min-w-0 wrap-anywhere">{value}</dd>
          </div>)}
        </dl>
        {finding && findingLink && <Link to={findingLink} className="inline-flex min-h-8 items-center text-sm font-medium text-primary pointer-coarse:min-h-11">Open finding</Link>}
        {finding && <div className="space-y-1.5">
          <label htmlFor="chat-action-reason" className="text-sm font-medium">Reason{needsReason ? "" : " (optional)"}</label>
          <Textarea id="chat-action-reason" value={reason} maxLength={scan ? 4000 : 2000} required={needsReason}
            placeholder={action.rationale}
            onChange={(event) => setReason(event.target.value)} />
        </div>}
        <ErrorNotice error={current.error ?? mutation.error} />
        <DialogFooter>
          <Button type="button" variant="outline" onClick={onClose}>Cancel</Button>
          <Button type="submit" disabled={mutation.isPending || (finding && !current.data) || (needsReason && !reason.trim())}>
            {mutation.isPending ? "Working…" : label}
          </Button>
        </DialogFooter>
      </form>
    </DialogContent>
  </Dialog>;
}
