import { Fragment, useEffect, useId, useState } from "react";
import { Navigate, useLocation, useParams, useSearchParams } from "react-router-dom";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { FolderGit2, Gauge, GitPullRequest, Plug, Shield, Sparkles } from "lucide-react";
import { toast } from "sonner";
import { accessLost, api, ApiError, useApi, type Connection, type Schema } from "../api";
import { ExecutionLimitField, languages, reviewSensitivities, secondPassHint, secondPassOptions, type SecondPass } from "../settings";
import { ErrorNotice, Field, Loading, PageTitle } from "./common";
import { useUnsavedChangesGuard } from "./context-generation-guard";
import { ModelPicker } from "./model-picker";
import { listPanel } from "./page-header";
import { SearchSelect } from "./search-select";
import { SettingsNavigation } from "./settings-navigation";
import { Button } from "./ui/button";
import { Dialog, DialogClose, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "./ui/dialog";
import { Switch } from "./ui/switch";
import { Textarea } from "./ui/textarea";

type Saved = Schema["OrganizationSettingsOut"];
const tokenCount = new Intl.NumberFormat();
type Draft = Pick<Saved, "connection_id" | "review" | "scan" | "chat" | "context" | "monthly_token_cap">;
type Preview = Schema["OrganizationApplyOut"];

const fieldLabels: Record<string, string> = {
  connection_id: "AI connection",
  "settings.model": "Model",
  "settings.automatic": "Automatic reviews",
  "settings.include_bot_prs": "Bot pull requests",
  "settings.auto_resolve": "Resolve verified fixes",
  "settings.effort": "Review effort",
  "settings.review_sensitivity": "Finding sensitivity",
  "settings.second_pass": "Second pass",
  "settings.language": "Review language",
  "scan_settings.effort": "Scan reasoning effort",
  "scan_settings.concurrency": "Parallel scan tasks",
  "scan_settings.exclusions": "AI path exclusions",
  "chat_settings.enabled": "Repository chat",
};

function toDraft(saved: Saved): Draft {
  return { connection_id: saved.connection_id ?? null, review: saved.review, scan: saved.scan, chat: saved.chat,
    context: saved.context, monthly_token_cap: saved.monthly_token_cap ?? null };
}

function SwitchRow({ id, label, hint, checked, onChange }: {
  id: string; label: string; hint: string; checked: boolean; onChange: (value: boolean) => void;
}) {
  return <div className="flex items-start justify-between gap-4 p-5">
    <div className="space-y-2">
      <label htmlFor={id} className="text-sm font-medium">{label}</label>
      <p id={`${id}-hint`} className="text-xs leading-relaxed text-muted-foreground">{hint}</p>
    </div>
    <Switch id={id} aria-describedby={`${id}-hint`} checked={checked} onCheckedChange={onChange} className="mt-0.5 shrink-0" />
  </div>;
}

export function OrganizationSettings({ admin }: { admin: boolean }) {
  const { owner = "" } = useParams();
  const endpoint = `/organizations/${encodeURIComponent(owner)}/settings`;
  const saved = useApi<Saved>(endpoint, false, admin);
  if (!admin) return <Navigate to={`/organizations/${encodeURIComponent(owner)}/repositories`} replace />;
  if (saved.isPending) return <Loading />;
  const failure = saved.error && <div className="mb-4 space-y-3"><ErrorNotice error={saved.error} />
    <Button variant="outline" onClick={() => saved.refetch()}>Retry organization settings</Button></div>;
  if (!saved.data || accessLost(saved.error)) return failure;
  return <>{failure}<OrganizationSettingsForm key={owner.toLowerCase()} endpoint={endpoint} saved={saved.data} /></>;
}

function OrganizationSettingsForm({ endpoint, saved }: { endpoint: string; saved: Saved }) {
  const id = useId();
  const location = useLocation();
  const [params, setParams] = useSearchParams();
  const cache = useQueryClient();
  const connections = useApi<Connection[]>("/connections");
  const sharedConnections = connections.data?.filter((item) => item.kind === "api") ?? [];
  // The baseline is the version this draft started from; saves send its updated_at as the concurrency fence.
  const [baseline, setBaseline] = useState(saved);
  const initial = toDraft(baseline);
  const [draft, setDraft] = useState<Draft>(initial);
  const [conflict, setConflict] = useState(false);
  const [invalid, setInvalid] = useState<ReadonlySet<string>>(() => new Set());
  const [error, setError] = useState<unknown>();
  // The preview keeps the template version it was computed from; confirming sends that version as the fence.
  const [preview, setPreview] = useState<(Preview & { fence: string | null }) | null>(null);
  const [fieldsVersion, setFieldsVersion] = useState(0);
  const dirty = JSON.stringify(draft) !== JSON.stringify(initial) || invalid.size > 0;
  const leaveGuard = useUnsavedChangesGuard(dirty);
  function adopt(next: Saved) {
    setBaseline(next);
    setDraft(toDraft(next));
    setConflict(false);
  }
  useEffect(() => {
    // A newer saved version replaces a clean form; a dirty draft is kept until the next save reports the conflict.
    if (saved.updated_at !== baseline.updated_at && !dirty) adopt(saved);
  }, [saved, baseline.updated_at, dirty]);
  const selectedConnection = sharedConnections.find((item) => item.id === draft.connection_id);
  const sections = [
    { value: "reviews", label: "Pull request reviews", icon: GitPullRequest },
    { value: "scans", label: "Security scans", icon: Shield },
    { value: "chat", label: "Chat", icon: Sparkles },
    { value: "connection", label: "AI defaults", icon: Plug },
    { value: "context", label: "Project context", icon: FolderGit2 },
    { value: "budget", label: "Budget", icon: Gauge },
  ];
  const section = sections.find(({ value }) => value === params.get("tab"))?.value ?? "reviews";
  const sensitivityIndex = Math.max(0, reviewSensitivities.findIndex((item) => item.value === draft.review.review_sensitivity));
  const sensitivity = reviewSensitivities[sensitivityIndex];

  const save = useMutation({
    mutationFn: (submitted: Draft) => api<Saved>(endpoint, "PUT", { ...submitted, expected_updated_at: baseline.updated_at ?? null }),
    onSuccess: (next, submitted) => {
      cache.setQueryData([endpoint], next);
      setBaseline(next);
      setConflict(false);
      // Edits made while the save was in flight stay in the draft and remain unsaved.
      setDraft((current) => current === submitted ? toDraft(next) : current);
      toast.success("Organization settings saved.");
    },
    onError: (failure) => {
      setError(failure);
      if (failure instanceof ApiError && failure.status === 409) {
        setConflict(true);
        void cache.invalidateQueries({ queryKey: [endpoint], exact: true });
      }
    },
  });
  const apply = useMutation({
    mutationFn: (body: Schema["OrganizationApplyInput"]) => api<Preview>(`${endpoint}/apply`, "POST", body),
  });

  function review<K extends keyof Draft["review"]>(key: K, value: Draft["review"][K]) {
    setDraft((current) => ({ ...current, review: { ...current.review, [key]: value } }));
  }
  function scan<K extends keyof Draft["scan"]>(key: K, value: Draft["scan"][K]) {
    setDraft((current) => ({ ...current, scan: { ...current.scan, [key]: value } }));
  }
  function context<K extends keyof Draft["context"]>(key: K, value: Draft["context"][K]) {
    setDraft((current) => ({ ...current, context: { ...current.context, [key]: value } }));
  }
  function trackInvalid(fieldId: string, isInvalid: boolean) {
    setInvalid((current) => {
      if (current.has(fieldId) === isInvalid) return current;
      const next = new Set(current);
      if (isInvalid) next.add(fieldId); else next.delete(fieldId);
      return next;
    });
  }
  function display(field: string, value: unknown) {
    if (field === "connection_id") return sharedConnections.find((item) => item.id === value)?.name ?? (value ? "Unavailable connection" : "No connection");
    if (typeof value === "boolean") return value ? "On" : "Off";
    if (field === "settings.second_pass") return secondPassOptions.find((item) => item.value === value)?.label ?? String(value);
    if (value === "" || value === null || value === undefined) return field === "settings.model" ? "Connection model" : "None";
    return String(value);
  }
  async function openPreview() {
    setError(undefined);
    try {
      const fence = baseline.updated_at ?? null;
      setPreview({ ...await apply.mutateAsync({ dry_run: true, expected_updated_at: fence }), fence });
    } catch (failure) {
      setError(failure);
    }
  }
  const changed = preview?.repositories.filter((repo) => repo.changes.length > 0 && !repo.skipped_reason) ?? [];

  return <div className="space-y-6">
    {leaveGuard}
    <PageTitle title="Organization settings">
      New repositories in this organization start with these settings. Reviews stay off until you turn them on for each repository.
    </PageTitle>
    <div className="grid gap-6 border-t pt-6 lg:grid-cols-[192px_minmax(0,1fr)] lg:gap-8">
      <SettingsNavigation label="Organization settings sections" value={section}
        items={sections.map((item) => ({ ...item, to: `?tab=${item.value}`, state: location.state }))} />
      <form aria-label="Organization settings" className="min-w-0 max-w-2xl" onInvalidCapture={(event) => {
        event.preventDefault();
        const invalidField = event.currentTarget.querySelector<HTMLInputElement>(":invalid");
        if (!invalidField || invalidField !== event.target) return;
        setError(new Error(invalidField.validationMessage));
        const target = invalidField.closest<HTMLElement>("[data-settings-section]")?.dataset.settingsSection;
        if (target && target !== section) {
          const next = new URLSearchParams(params);
          next.set("tab", target);
          setParams(next, { state: location.state });
        }
        requestAnimationFrame(() => invalidField.focus());
      }} onSubmit={(event) => {
        event.preventDefault();
        setError(undefined);
        save.mutate(draft);
      }}>
        <Fragment key={fieldsVersion}>
        <section hidden={section !== "reviews"} data-settings-section="reviews" aria-labelledby={`${id}-reviews`} className="space-y-6">
          <div>
            <h2 id={`${id}-reviews`} className="text-xl font-semibold tracking-tight">Pull request reviews</h2>
            <p className="mt-1 text-sm text-muted-foreground">Choose how reviews behave in new repositories.</p>
          </div>
          <section aria-labelledby={`${id}-review-triggers`} className="space-y-3">
            <h3 id={`${id}-review-triggers`} className="text-base font-semibold">When reviews run</h3>
            <div className={listPanel}>
              <SwitchRow id={`${id}-automatic`} label="Automatically review new commits"
                hint="Reviews new commits on open, non-draft pull requests after reviews are turned on for the repository."
                checked={draft.review.automatic ?? true} onChange={(value) => review("automatic", value)} />
              <SwitchRow id={`${id}-bots`} label="Include bot pull requests"
                hint="Import pull requests from bots such as Dependabot and apply the automatic review settings."
                checked={draft.review.include_bot_prs ?? false} onChange={(value) => review("include_bot_prs", value)} />
            </div>
          </section>
          <section aria-labelledby={`${id}-review-behavior`} className="space-y-3">
            <h3 id={`${id}-review-behavior`} className="text-base font-semibold">Review behavior</h3>
            <div className={listPanel}>
              <div className="space-y-2 p-5">
                <label htmlFor={`${id}-sensitivity`} className="text-sm font-medium">Finding sensitivity</label>
                <input id={`${id}-sensitivity`} type="range" min={0} max={2} step={1} value={sensitivityIndex}
                  aria-valuetext={sensitivity.label} aria-describedby={`${id}-sensitivity-hint`}
                  onChange={(event) => review("review_sensitivity", reviewSensitivities[Number(event.target.value)].value)}
                  className="block h-11 w-full cursor-pointer rounded-sm accent-primary" />
                <div aria-hidden="true" className="grid grid-cols-3 gap-3 text-xs">
                  {reviewSensitivities.map((item) => <span key={item.value}
                    className={`text-center first:text-left last:text-right ${item.value === sensitivity.value ? "font-medium text-foreground" : "text-muted-foreground"}`}>
                    {item.label}
                  </span>)}
                </div>
                <p id={`${id}-sensitivity-hint`} className="text-xs leading-relaxed text-muted-foreground">{sensitivity.description}</p>
              </div>
              <div className="p-5">
                <Field label="Review effort" hint="Higher effort lets the review gather more evidence, which can take longer and use more tokens.">
                  {(fieldId) => <SearchSelect id={fieldId} required value={draft.review.effort ?? "medium"}
                    onChange={(value) => review("effort", value as "low" | "medium" | "high")}
                    options={["low", "medium", "high"].map((value) => ({ value, label: value }))} placeholder="Choose review effort" />}
                </Field>
              </div>
              <div className="p-5">
                <Field label="Second pass" hint={secondPassHint}>
                  {(fieldId) => <SearchSelect id={fieldId} required value={draft.review.second_pass ?? "off"}
                    onChange={(value) => review("second_pass", value as SecondPass)}
                    options={[...secondPassOptions]} placeholder="Choose second pass" />}
                </Field>
              </div>
              <SwitchRow id={`${id}-resolve`} label="Automatically resolve verified fixes"
                hint="Verifies earlier findings in reviews. Requires GitHub App Contents: Read and write."
                checked={draft.review.auto_resolve ?? false} onChange={(value) => review("auto_resolve", value)} />
              <div className="p-5">
                <Field label="Review language">
                  {(fieldId) => <SearchSelect id={fieldId} required value={draft.review.language ?? "English"}
                    onChange={(value) => review("language", value)} options={languages.map((value) => ({ value, label: value }))}
                    placeholder="Choose or enter a language" allowCustom />}
                </Field>
              </div>
            </div>
          </section>
        </section>

        <section hidden={section !== "scans"} data-settings-section="scans" aria-labelledby={`${id}-scans`} className="space-y-6">
          <div>
            <h2 id={`${id}-scans`} className="text-xl font-semibold tracking-tight">Security scans</h2>
            <p className="mt-1 text-sm text-muted-foreground">Choose how new scans run in new repositories.</p>
          </div>
          <div className={listPanel}>
            <ExecutionLimitField id={`${id}-scan-concurrency`} label="Parallel scan tasks"
              hint="Maximum number of scan tasks running in parallel. All tasks share the scan budget."
              min={1} max={8} value={draft.scan.concurrency ?? 4}
              onChange={(value) => { if (value !== null) scan("concurrency", value); }} onInvalidDraft={trackInvalid} />
            <div className="p-5">
              <Field label="Scan reasoning effort" hint="Higher effort can take longer and use more tokens.">
                {(fieldId) => <SearchSelect id={fieldId} required value={draft.scan.effort ?? "high"}
                  onChange={(value) => scan("effort", value as "low" | "medium" | "high")}
                  options={[{ value: "low", label: "Low" }, { value: "medium", label: "Medium" }, { value: "high", label: "High" }]} />}
              </Field>
            </div>
            <div className="p-5">
              <Field label="AI path exclusions"
                hint="Separate glob patterns with commas or new lines, for example fixtures/**. Patterns only exclude files. Trivy still checks eligible files.">
                {(fieldId) => <Textarea id={fieldId} rows={3} maxLength={4000} value={draft.scan.exclusions ?? ""}
                  onChange={(event) => {
                    const input = event.currentTarget;
                    input.setCustomValidity(input.value.split(/[,\n]/).some((pattern) => pattern.trim().startsWith("!"))
                      ? "Inclusion overrides are not allowed." : "");
                    trackInvalid(fieldId, !input.validity.valid);
                    scan("exclusions", input.value);
                  }} />}
              </Field>
            </div>
          </div>
        </section>

        <section hidden={section !== "chat"} data-settings-section="chat" aria-labelledby={`${id}-chat`} className="space-y-6">
          <h2 id={`${id}-chat`} className="text-xl font-semibold tracking-tight">Repository chat</h2>
          <div className={listPanel}>
            <SwitchRow id={`${id}-chat-enabled`} label="Enable repository chat"
              hint="New repositories start with chat on or off. Each repository can change this later."
              checked={draft.chat.enabled ?? true} onChange={(enabled) => setDraft((current) => ({ ...current, chat: { ...current.chat, enabled } }))} />
          </div>
        </section>

        <section hidden={section !== "connection"} data-settings-section="connection" aria-labelledby={`${id}-connection`} className="space-y-6">
          <div>
            <h2 id={`${id}-connection`} className="text-xl font-semibold tracking-tight">AI defaults</h2>
            <p className="mt-1 text-sm text-muted-foreground">New repositories use this connection and model. Reviews still need to be turned on for each repository.</p>
          </div>
          <Field label="Default AI connection">
            {(fieldId) => <SearchSelect id={fieldId} value={draft.connection_id ?? ""} disabled={connections.isPending}
              placeholder={connections.isPending ? "Loading connections…" : "Choose a connection"}
              onChange={(value) => setDraft((current) => ({ ...current, connection_id: value || null, review: { ...current.review, model: "" } }))}
              options={[
                { value: "", label: "No connection" },
                ...(draft.connection_id && !selectedConnection ? [{ value: draft.connection_id, label: connections.isPending ? "Loading connections…" : "Connection unavailable" }] : []),
                ...sharedConnections.map((item) => ({ value: item.id, label: item.name })),
              ]} />}
          </Field>
          <ModelPicker key={draft.connection_id ?? ""} label="Model override (optional)" value={draft.review.model ?? ""}
            onChange={(value) => review("model", value)}
            path={draft.connection_id ? `/connections/${draft.connection_id}/models` : undefined}
            enabled={!!selectedConnection} emptyLabel={selectedConnection?.model || "Use connection model"}
            hint="Choose an AI connection to load its models." />
        </section>

        <section hidden={section !== "context"} data-settings-section="context" aria-labelledby={`${id}-context`} className="space-y-6">
          <div>
            <h2 id={`${id}-context`} className="text-xl font-semibold tracking-tight">Project context</h2>
            <p className="mt-1 text-sm text-muted-foreground">These values apply to every repository in this organization now, and add to each repository’s own values.</p>
          </div>
          <Field label="Organization context" hint="Reviewers receive this text before each repository’s own project context. Describe shared stacks, conventions and ownership.">
            {(fieldId) => <Textarea id={fieldId} rows={6} maxLength={20000} value={draft.context.background ?? ""}
              onChange={(event) => context("background", event.target.value)} />}
          </Field>
          <Field label="Additional file exclusions"
            hint="Separate glob patterns with commas or new lines, such as vendor-src/**. These add to each repository’s exclusions for reviews, context and code graph indexing. Inclusion overrides are not allowed.">
            {(fieldId) => <Textarea id={fieldId} rows={3} maxLength={4000} value={draft.context.exclusions ?? ""}
              onChange={(event) => {
                const input = event.currentTarget;
                input.setCustomValidity(input.value.split(/[,\n]/).some((pattern) => pattern.trim().startsWith("!"))
                  ? "Inclusion overrides are not allowed." : "");
                trackInvalid(fieldId, !input.validity.valid);
                context("exclusions", input.value);
              }} />}
          </Field>
          <p className="text-xs text-muted-foreground">Changing exclusions schedules a fresh code graph index for repositories that use one.</p>
        </section>

        <section hidden={section !== "budget"} data-settings-section="budget" aria-labelledby={`${id}-budget`} className="space-y-6">
          <div>
            <h2 id={`${id}-budget`} className="text-xl font-semibold tracking-tight">Budget</h2>
            <p className="mt-1 text-sm text-muted-foreground">Warn administrators when this organization uses most of its monthly tokens. Reviews, scans and chat keep running.</p>
          </div>
          <div className={listPanel}>
            <div className="space-y-2 p-5">
              <p className="text-sm font-medium">Used this month</p>
              <p className="text-2xl font-semibold tabular-nums">{tokenCount.format(saved.usage.tokens)}{saved.monthly_token_cap
                ? <span className="text-sm font-normal text-muted-foreground"> of {tokenCount.format(saved.monthly_token_cap)} tokens ({Math.floor(saved.usage.tokens * 100 / saved.monthly_token_cap)}%)</span>
                : <span className="text-sm font-normal text-muted-foreground"> tokens</span>}</p>
              <p className="text-xs leading-relaxed text-muted-foreground">Counts Mortis engine calls for reviews, summaries, scans, chat and context generation since {new Date(`${saved.usage.month}T00:00:00Z`).toLocaleDateString(undefined, { month: "long", day: "numeric", timeZone: "UTC" })} (UTC). Calls with unknown usage count their reserved tokens.</p>
            </div>
            <ExecutionLimitField id={`${id}-token-cap`} label="Monthly token cap"
              hint="Administrators get an inbox warning at 80% and at 100% of this amount, once each month."
              min={1000} max={1000000000000} fallback={10000000} unsetLabel="No cap" value={draft.monthly_token_cap ?? null}
              onChange={(monthly_token_cap) => setDraft((current) => ({ ...current, monthly_token_cap }))} onInvalidDraft={trackInvalid} />
          </div>
        </section>

        </Fragment>

        <footer className="sticky bottom-0 z-10 mt-8 space-y-3 bg-background py-4">
          {!!(connections.error || error) && <div role="region" aria-label="Settings errors" tabIndex={0}
            className="max-h-[25dvh] space-y-3 overflow-y-auto rounded-md">
            <ErrorNotice error={connections.error} />
            <ErrorNotice error={error} />
            {/* Until the refresh succeeds, the loaded settings are still the version that conflicted. */}
            {conflict && saved.updated_at !== baseline.updated_at && <Button type="button" variant="outline" onClick={() => {
              setError(undefined);
              adopt(saved);
              // Number fields keep typed text until they remount, so the discard starts them fresh.
              setInvalid(new Set());
              setFieldsVersion((version) => version + 1);
            }}>
              Discard my changes and load the latest settings
            </Button>}
          </div>}
          <div className="flex flex-wrap items-center justify-end gap-2">
            <p role="status" className="mr-auto text-sm text-muted-foreground empty:sr-only">{dirty ? "Unsaved changes" : ""}</p>
            <Button type="button" variant="outline" disabled={dirty || !baseline.updated_at || apply.isPending || save.isPending}
              aria-haspopup="dialog" title={dirty || !baseline.updated_at ? "Save your changes first." : undefined} onClick={() => void openPreview()}>
              {apply.isPending && !preview ? "Checking repositories…" : "Apply to existing repositories"}
            </Button>
            <Button type="submit" disabled={save.isPending}>{save.isPending ? "Saving…" : "Save"}</Button>
          </div>
        </footer>
      </form>
    </div>

    <Dialog open={preview !== null} onOpenChange={(open) => { if (!open && !apply.isPending) { setPreview(null); apply.reset(); } }}>
      <DialogContent className="max-h-[90dvh] overflow-y-auto" showCloseButton={!apply.isPending}>
        <DialogHeader>
          <DialogTitle>Apply to existing repositories?</DialogTitle>
          <DialogDescription>
            {changed.length ? "These values replace the saved repository settings. Reviews stay on or off as they are now."
              : "Every repository already matches the organization settings."}
          </DialogDescription>
        </DialogHeader>
        {preview && <ul aria-label="Repository changes" className="space-y-4 text-sm">
          {preview.repositories.filter((repo) => repo.changes.length > 0 || repo.skipped_reason).map((repo) => <li key={repo.id} className="space-y-1">
            <p className="font-medium break-words">{repo.full_name}</p>
            {repo.skipped_reason ? <p className="text-xs text-muted-foreground">Skipped: {repo.skipped_reason}</p>
              : <ul className="space-y-0.5 text-xs text-muted-foreground">{repo.changes.map((change) => <li key={change.field} className="break-words">
                {fieldLabels[change.field] ?? change.field}: {display(change.field, change.before)} → <span className="text-foreground">{display(change.field, change.after)}</span>
              </li>)}</ul>}
          </li>)}
        </ul>}
        <ErrorNotice error={apply.error} />
        <DialogFooter>
          <DialogClose asChild><Button type="button" variant="outline" disabled={apply.isPending}>Cancel</Button></DialogClose>
          {changed.length > 0 && <Button type="button" disabled={apply.isPending} onClick={async () => {
            try {
              await apply.mutateAsync({ dry_run: false, expected_updated_at: preview!.fence, repository_ids: changed.map((repo) => repo.id) });
              setPreview(null);
              await cache.invalidateQueries({ queryKey: ["/repositories"], exact: true });
              toast.success(changed.length === 1 ? "Settings applied to 1 repository." : `Settings applied to ${changed.length} repositories.`);
            } catch { /* The dialog shows the error. */ }
          }}>{apply.isPending ? "Applying…" : changed.length === 1 ? "Apply to 1 repository" : `Apply to ${changed.length} repositories`}</Button>}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  </div>;
}
