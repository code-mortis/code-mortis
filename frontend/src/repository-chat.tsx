import { useInfiniteQuery, useMutation, useQueries, useQuery, useQueryClient } from "@tanstack/react-query";
import { ArrowRight, ArrowUp, Braces, Check, ChevronDown, Copy, CopyPlus, Download, FileText, Files, Gauge, GitBranch, GitCommitHorizontal, GitPullRequest, Info, Link2, LoaderCircle, LockKeyhole, Maximize2, MessageSquareOff, MoreHorizontal, Network, PanelRightOpen, Pencil, RotateCcw, Search, Settings2, ShieldCheck, Square, SquarePen, Trash2, TriangleAlert, X } from "lucide-react";
import { lazy, Suspense, useCallback, useEffect, useId, useLayoutEffect, useRef, useState, type FormEvent, type MouseEvent as ReactMouseEvent, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { Link, useLocation, useParams, useSearchParams } from "react-router-dom";
import { api, type ApiError, type Schema } from "./api";
import { toast } from "sonner";
import { active, date, Empty, ErrorNotice, FeatureOff, ListDate, Loading, Markdown } from "./components/common";
import { breadcrumbActionsId } from "./components/app-breadcrumb";
import { artifactText, ChartPreview, ChatArtifact, chatArtifactIcon, chatArtifactName, DiagramPreview, type Artifact } from "./components/repository-chat-artifact";
import { ChatActionCard, type ChatAction } from "./components/repository-chat-action";
import { ChatQuestions } from "./components/repository-chat-questions";
import { useChatMentions } from "./components/chat-mentions";
import { Button } from "./components/ui/button";
import { Combobox, ComboboxCollection, ComboboxContent, ComboboxEmpty, ComboboxGroup, ComboboxInput, ComboboxItem, ComboboxLabel, ComboboxList, ComboboxTrigger } from "./components/ui/combobox";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "./components/ui/dialog";
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger } from "./components/ui/dropdown-menu";
import { Input } from "./components/ui/input";
import { Popover, PopoverContent, PopoverTrigger } from "./components/ui/popover";
import { Sheet, SheetContent, SheetDescription, SheetHeader, SheetTitle } from "./components/ui/sheet";
import { Skeleton } from "./components/ui/skeleton";
import { Textarea } from "./components/ui/textarea";
import { chatPhases, useRepositoryChatProgress, type ChatProgress } from "./hooks/use-repository-chat-progress";
import { useWorkspaceNavigation } from "./hooks/use-workspace-navigation";
import { ReviewFindingSheet } from "./reviews";
import { findingFromQuery, findingKey, githubFindingBlob, matchFindingMetadata, type ChatFindingRef } from "./lib/repository-chat-finding";
import { downloadTextFile } from "./lib/text-download";

type ChatTurn = Schema["ChatTurnOut"];
type ChatSource = Schema["ChatSource"];
type Output = NonNullable<Schema["ChatInput"]["output"]>;
type ModelChoice = { connection_id: string; model: string };
type Effort = Schema["ChatInput"]["effort"];
type Draft = { question: string; output: Output; requestId?: string; requestModel?: string; newChatId?: string; finding?: ChatFindingRef | null };
type SendInput = { chatId: string; body: Schema["ChatInput"] };
type CancelInput = { chatId: string; turnId: string };
type ArtifactEntry = { id: string; artifact: Artifact };
type ChatSummary = Schema["ChatSummary"];
type ManageInput = { chatId: string; title?: string };

const pageSize = 25;

const prompts = [
  { label: "Explain the architecture", question: "Explain this repository's architecture and main entry points.", output: "auto", icon: Braces },
  { label: "Summarize recent findings", question: "Summarize recent review and scan findings. Explain their current status and the scope of the results.", output: "auto", icon: ShieldCheck },
  { label: "Map a feature flow", question: "Draw a flow diagram for the main workflow in this repository. Use evidence from the code.", output: "diagram", icon: Network },
  { label: "Plan a feature", question: "Help me plan this feature: ", output: "plan", icon: FileText },
] satisfies Prompt[];
type Prompt = { label: string; question: string; output: Output; icon: typeof Network };

// At most two prompts from data the workspace already loaded; no extra request.
function dataPrompts(repository?: Schema["RepositoryOut"]): Prompt[] {
  const result: Prompt[] = [];
  const counts = repository?.security?.counts ?? {};
  const severe = (counts.critical ?? 0) + (counts.high ?? 0);
  if (severe > 0) result.push({
    label: `Explain ${severe} high-severity security finding${severe === 1 ? "" : "s"}`, output: "auto", icon: ShieldCheck,
    question: `Explain the ${severe} critical and high security finding${severe === 1 ? "" : "s"} that are still unresolved. Say where each one is and how to fix it.`,
  });
  const review = repository?.latest_completed_review;
  if (review) result.push({
    label: `Explain the review of PR #${review.number}`, output: "auto", icon: FileText,
    question: `Explain the findings from the latest review of PR #${review.number}. Say which ones matter most.`,
  });
  return result;
}
function scopePrompts(kind: "pr" | "branch"): Prompt[] {
  return [
    { label: "Summarize these changes", question: "Summarize these changes and explain why each part matters.", output: "auto", icon: FileText },
    { label: "What are the risks?", question: "What are the risks in these changes? Say what could break and how to check it.", output: "auto", icon: TriangleAlert },
    ...(kind === "pr" ? [{ label: "Explain the review findings", question: "Explain the review findings for this pull request and which ones matter most.", output: "auto" as Output, icon: ShieldCheck }] : []),
  ];
}
const capabilities = [
  { label: "Ask about the code with cited sources", icon: Braces },
  { label: "Discuss review and scan findings", icon: ShieldCheck },
  { label: "Create plans, diagrams, and charts", icon: Network },
];

const authError = (error?: ApiError | null) => [401, 403, 404, 409].includes(error?.status ?? 0);
const pendingLabel = (status: string, progress?: ChatProgress) => progress?.retryAt
  ? `The AI provider is limiting requests. Trying again at ${new Date(progress.retryAt * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" })}…`
  : progress ? chatPhases[progress.phase] : status === "queued" ? chatPhases.queued : "Thinking…";
const artifactId = (turnId: string, index: number) => turnId + "-" + index;
// Keep each artifact's saved index so its ID stays stable when actions are left out.
const savedArtifacts = (turnId: string, answer?: ChatTurn["answer"]): ArtifactEntry[] => (answer?.artifacts ?? []).flatMap(
  (artifact, index) => artifact.kind === "action" ? [] : [{ id: artifactId(turnId, index), artifact }]);
const artifactType = { plan: "Plan", file: "File", chart: "Chart", diagram: "Diagram", rules: "Rules" } as const;
const ruleSuggestionQuestion = "Propose review rules for this repository.";

const efforts: { value: Effort; label: string }[] = [
  { value: "low", label: "Low" }, { value: "medium", label: "Medium" }, { value: "high", label: "High" },
];

const effortKey = "repository-chat-effort";

function savedEffort(): Effort {
  try {
    return efforts.find((item) => item.value === localStorage.getItem(effortKey))?.value ?? "medium";
  } catch { return "medium"; }
}

function saveEffort(value: Effort) {
  try { localStorage.setItem(effortKey, value); } catch { /* The choice still applies to this page. */ }
}

const modelStorageKey = "repository-chat-model";

function savedModel(): ModelChoice | null {
  try {
    const value: unknown = JSON.parse(localStorage.getItem(modelStorageKey) ?? "null");
    if (value && typeof value === "object" && "connection_id" in value && "model" in value
      && typeof value.connection_id === "string" && typeof value.model === "string" && value.model) {
      return { connection_id: value.connection_id, model: value.model };
    }
  } catch { /* Unreadable storage falls back to the default model. */ }
  return null;
}

function saveModel(value: ModelChoice | null) {
  try {
    if (value) localStorage.setItem(modelStorageKey, JSON.stringify(value));
    else localStorage.removeItem(modelStorageKey);
  } catch { /* The choice still applies to this page. */ }
}

function EffortPicker({ value, disabled, onChange }: { value: Effort; disabled: boolean; onChange: (value: Effort) => void }) {
  const selected = efforts.find((effort) => effort.value === value) ?? efforts[1];
  return <Combobox items={efforts} value={selected} itemToStringLabel={(item: (typeof efforts)[number]) => item.label}
    isItemEqualToValue={(item, current) => item.value === current.value} disabled={disabled}
    onValueChange={(item: (typeof efforts)[number] | null) => { if (item) onChange(item.value); }}>
    <ComboboxTrigger render={<Button type="button" variant="ghost" size="sm" />} aria-label={`Effort: ${selected.label}`}
      className="h-8 gap-1 px-2.5 rounded-full text-xs text-muted-foreground hover:bg-muted aria-expanded:bg-muted pointer-coarse:h-11">
      <Gauge aria-hidden="true" className="size-3.5" />{selected.label}
    </ComboboxTrigger>
    <ComboboxContent side="top" aria-label="Effort" className="w-36 min-w-0">
      <ComboboxList>
        <ComboboxGroup items={efforts}>
          <ComboboxLabel>Effort</ComboboxLabel>
          <ComboboxCollection>
            {(item: (typeof efforts)[number]) => <ComboboxItem key={item.value} value={item} className="min-h-8 pointer-coarse:min-h-11">
              {item.label}
            </ComboboxItem>}
          </ComboboxCollection>
        </ComboboxGroup>
      </ComboboxList>
    </ComboboxContent>
  </Combobox>;
}

type ChatScope = { pr?: string; branch?: string };
type ScopeItem = { key: string; scope: ChatScope; label: string };

function scopeParams(scope: ChatScope): Record<string, string> {
  return scope.pr ? { pr: scope.pr } : scope.branch ? { branch: scope.branch } : {};
}

function ScopePicker({ repositoryId, value, label, disabled, onChange }: {
  repositoryId: string; value: ChatScope; label: string; disabled: boolean; onChange: (value: ChatScope) => void;
}) {
  const [opened, setOpened] = useState(false);
  const [typed, setTyped] = useState("");
  const [search, setSearch] = useState("");
  useEffect(() => {
    const timer = setTimeout(() => setSearch(typed.trim()), 250);
    return () => clearTimeout(timer);
  }, [typed]);
  // The pull request list is paginated, so the typed text searches on the server.
  const pullsPath = "/pulls?" + new URLSearchParams({ repo: repositoryId, state: "open", ...(search ? { q: search } : {}) });
  // Lists load only after the person opens the picker.
  const pulls = useQuery({ queryKey: [pullsPath], queryFn: () => api<Schema["InboxOut"]>(pullsPath), enabled: opened, retry: false, staleTime: 60_000 });
  const branchesPath = "/repositories/" + repositoryId + "/chat-branches";
  const branches = useQuery({ queryKey: [branchesPath], queryFn: () => api<string[]>(branchesPath), enabled: opened, retry: false, staleTime: 60_000 });
  const fallback: ScopeItem = { key: "", scope: {}, label: "Default branch" };
  const groups = [
    { value: "Repository", items: [fallback] },
    { value: "Open pull requests", items: (pulls.data?.groups.flatMap((group) => group.items) ?? [])
      .map((pull): ScopeItem => ({ key: "pr:" + pull.id, scope: { pr: pull.id }, label: "#" + pull.number + " " + pull.title })) },
    { value: (branches.data?.length ?? 0) >= 100 ? "Branches (first 100)" : "Branches", items: (branches.data ?? []).map((name): ScopeItem => ({ key: "branch:" + name, scope: { branch: name }, label: name })) },
  ].filter((group) => group.items.length);
  const key = value.pr ? "pr:" + value.pr : value.branch ? "branch:" + value.branch : "";
  const selected = groups.flatMap((group) => group.items).find((item) => item.key === key) ?? { key, scope: value, label };
  const Icon = value.pr ? GitPullRequest : GitBranch;
  return <Combobox items={groups} value={selected} itemToStringLabel={(item: ScopeItem) => item.label}
    isItemEqualToValue={(item: ScopeItem, current: ScopeItem) => item.key === current.key} autoHighlight disabled={disabled}
    onOpenChange={(open) => { if (open) setOpened(true); }} onValueChange={(item: ScopeItem | null) => { if (item) onChange(item.scope); }}
    onInputValueChange={(value) => setTyped(value)}>
    <ComboboxTrigger render={<Button type="button" variant="ghost" size="sm" />} aria-label={`Scope: ${label}`}
      className="h-8 max-w-48 gap-1 px-2.5 rounded-full text-xs text-muted-foreground hover:bg-muted aria-expanded:bg-muted pointer-coarse:h-11">
      <Icon aria-hidden="true" className="size-3.5 shrink-0" /><span className="truncate">{label}</span>
    </ComboboxTrigger>
    <ComboboxContent side="top" aria-label="Scope" className="w-80 min-w-0">
      <ComboboxInput aria-label="Find a pull request or branch" placeholder="Find a pull request or branch…" showTrigger={false} />
      <ComboboxEmpty>{pulls.isFetching || branches.isFetching ? "Loading…" : "No pull requests or branches found."}</ComboboxEmpty>
      <ComboboxList>
        {(group: (typeof groups)[number]) => <ComboboxGroup key={group.value} items={group.items}>
          <ComboboxLabel>{group.value}</ComboboxLabel>
          <ComboboxCollection>
            {(item: ScopeItem) => <ComboboxItem key={item.key} value={item} className="min-h-8 pointer-coarse:min-h-11">
              <span className="truncate">{item.label}</span>
            </ComboboxItem>}
          </ComboboxCollection>
        </ComboboxGroup>}
      </ComboboxList>
    </ComboboxContent>
  </Combobox>;
}

type ModelItem = { key: string; choice: ModelChoice | null; label: string };

function ModelPicker({ repositoryId, value, disabled, onChange, onUnavailable }: {
  repositoryId: string; value: ModelChoice | null; disabled: boolean; onChange: (value: ModelChoice | null) => void;
  onUnavailable: () => void;
}) {
  const { repository } = useWorkspaceNavigation();
  const [opened, setOpened] = useState(false);
  const connectionsPath = "/connections?repository_id=" + repositoryId;
  const connections = useQuery({ queryKey: [connectionsPath], queryFn: () => api<Schema["ConnectionOut"][]>(connectionsPath), retry: false });
  const shared = connections.data?.filter((connection) => connection.kind === "api") ?? [];
  // A remembered model whose connection this repository does not offer falls back to the default here only.
  const unavailable = !!value && !!connections.data && !shared.some((connection) => connection.id === value.connection_id);
  useEffect(() => { if (unavailable) onUnavailable(); }, [unavailable, onUnavailable]);
  // Catalogs call each provider, so load them only after the person opens the picker.
  const catalogs = useQueries({ queries: shared.map((connection) => {
    const path = "/connections/" + connection.id + "/models?repository_id=" + repositoryId;
    return { queryKey: [path], queryFn: () => api<Schema["ModelCatalog"]>(path), enabled: opened, retry: false, staleTime: 300_000 };
  }) });
  const chat = repository?.chat_settings;
  const defaultId = chat?.connection_id || repository?.connection_id;
  const defaultModel = chat?.model || (!chat?.connection_id && repository?.settings.model) || shared.find((c) => c.id === defaultId)?.model || "";
  const fallback: ModelItem = { key: "", choice: null, label: defaultModel ? "Default · " + defaultModel : "Default model" };
  const groups = [{ value: "Default", items: [fallback] }, ...shared.map((connection, index) => {
    const models = catalogs[index]?.data?.models?.map((model) => model.id) ?? [];
    const ids = models.length ? models : connection.model ? [connection.model] : [];
    return { value: connection.name, items: ids.map((model): ModelItem =>
      ({ key: connection.id + "\u0000" + model, choice: { connection_id: connection.id, model }, label: model })) };
  }).filter((group) => group.items.length)];
  const selected = value
    ? groups.flatMap((group) => group.items).find((item) => item.choice?.connection_id === value.connection_id && item.choice?.model === value.model)
      ?? { key: value.connection_id + "\u0000" + value.model, choice: value, label: value.model }
    : fallback;
  const label = value ? value.model : defaultModel || "Default model";
  const loading = catalogs.some((catalog) => catalog.isFetching);
  return <Combobox items={groups} value={selected} itemToStringLabel={(item: ModelItem) => item.label}
    isItemEqualToValue={(item: ModelItem, current: ModelItem) => item.key === current.key} autoHighlight disabled={disabled}
    onOpenChange={(open) => { if (open) setOpened(true); }} onValueChange={(item: ModelItem | null) => { if (item) onChange(item.choice); }}>
    <ComboboxTrigger render={<Button type="button" variant="ghost" size="sm" />} aria-label={`Model: ${label}`}
      className="h-8 max-w-48 gap-1 px-2.5 rounded-full text-xs text-muted-foreground hover:bg-muted aria-expanded:bg-muted pointer-coarse:h-11">
      <span className="truncate">{label}</span>
    </ComboboxTrigger>
    <ComboboxContent side="top" aria-label="Model" className="w-72 min-w-0">
      <ComboboxInput aria-label="Find a model" placeholder="Find a model…" showTrigger={false} />
      <ComboboxEmpty>{loading ? "Loading models…" : "No models found."}</ComboboxEmpty>
      <ComboboxList>
        {(group: (typeof groups)[number]) => <ComboboxGroup key={group.value} items={group.items}>
          <ComboboxLabel>{group.value}</ComboboxLabel>
          <ComboboxCollection>
            {(item: ModelItem) => <ComboboxItem key={item.key} value={item} className="min-h-8 pointer-coarse:min-h-11">
              <span className="truncate">{item.label}</span>
            </ComboboxItem>}
          </ComboboxCollection>
        </ComboboxGroup>}
      </ComboboxList>
      {loading && <p role="status" className="px-3 py-2 text-xs text-muted-foreground">Loading models…</p>}
    </ComboboxContent>
  </Combobox>;
}

// Matches the backend pull_request_id pattern, so the id stays one safe path segment.
function pullId(value: string | null) {
  return value !== null && /^[A-Za-z0-9_-]{1,36}$/.test(value);
}

function chatUuid(value: string | null) {
  return value && /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i.test(value) ? value.toLowerCase() : null;
}

function sourcePath(repositoryId: string, repositoryName: string | undefined, source: ChatSource) {
  const repository = "/repositories/" + repositoryId;
  if (source.kind === "rule") return repository + "/custom-rules";
  if ((source.kind === "code" || source.kind === "graph") && source.revision && source.path) {
    if (source.origin === "github") return githubFindingBlob(repositoryName, source.revision, source.path, source.line);
    const params = new URLSearchParams({ path: source.path, commit_sha: source.revision });
    if (source.start_byte != null) params.set("start_byte", String(source.start_byte));
    return repository + "/code/file?" + params;
  }
  if (source.kind === "graph" && source.revision) {
    return repository + "/code-graph?" + new URLSearchParams({ commit_sha: source.revision });
  }
  const finding = source.finding_id ? "?" + new URLSearchParams({ finding: source.finding_id }) : "";
  if (source.kind === "review" && source.record_id) return "/runs/" + encodeURIComponent(source.record_id) + finding;
  if (source.kind === "scan" && source.record_id) return "/security/scans/" + encodeURIComponent(source.record_id) + finding;
  return null;
}

type OpenedFile = { path: string; revision: string; startByte: number };

// Findings and indexed files open in a sheet; other sources navigate.
function sourceAction(source: ChatSource, openFinding: (finding: OpenedFinding) => void, openFile: (file: OpenedFile) => void) {
  const { kind, finding_id, path, revision } = source;
  if ((kind === "review" || kind === "scan") && finding_id) {
    return () => openFinding({ kind, finding_id, record_id: source.record_id, revision, branch: source.branch });
  }
  if ((kind === "code" || kind === "graph") && source.origin !== "github" && path && revision) {
    return () => openFile({ path, revision, startByte: source.start_byte ?? 0 });
  }
}

// A plain click opens the sheet; modified clicks keep the link behavior (new tab, new window).
function openInPlace(event: ReactMouseEvent, open?: () => void) {
  if (!open || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  event.preventDefault();
  open();
}

function AnswerText({ repositoryId, repositoryName, turn, openFinding, openFile }: {
  repositoryId: string; repositoryName?: string; turn: ChatTurn;
  openFinding: (finding: OpenedFinding) => void; openFile: (file: OpenedFile) => void;
}) {
  if (!turn.answer) return null;
  const cited = new Set(turn.answer.citations);
  const sources = turn.sources.filter((source) => cited.has(source.id)).map((source) => ({
    ...source, pathToEvidence: sourcePath(repositoryId, repositoryName, source), open: sourceAction(source, openFinding, openFile),
  }));
  const links = new Map<string, string>();
  const actions = new Map<string, () => void>();
  const references = sources.flatMap(({ id, pathToEvidence, open }, index) => {
    if (!/^source-[0-9]+$/.test(id)) return [];
    const marker = "#chat-citation-" + index;
    // A source without its own page, such as repository context, still renders as a citation pill.
    links.set(marker, pathToEvidence ?? "");
    if (open) actions.set(marker, open);
    return ["[" + id + "]: " + marker];
  });
  // Models sometimes format a citation as code; show it as the citation it is.
  const message = turn.answer.message.replace(/`\[?(source-[0-9]+)\]?`/g, (text, id: string) => cited.has(id) ? "[" + id + "]" : text);
  const content = [message, references.join("\n")].join("\n\n");
  const sourceTypes = { code: "Code", graph: "Code graph", scan: "Security scan", review: "Review", context: "Repository context", diff: "Change", rule: "Custom rule" };
  return <>
    <Markdown gfm links={false} citations={links} onCitationClick={(marker, event) => openInPlace(event, actions.get(marker))} className="wrap-anywhere text-[0.9375rem] leading-[1.7] [&_p]:max-w-[72ch] [&_h1]:text-xl [&_h2]:text-lg [&_h3]:text-base">{content}</Markdown>
    {sources.length > 0 && <details className="group">
      <summary className="flex w-fit min-h-9 cursor-pointer list-none items-center gap-2 rounded-sm text-xs font-medium text-muted-foreground hover:text-foreground focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring pointer-coarse:min-h-11 [&::-webkit-details-marker]:hidden">
        <ChevronDown className="size-3.5 transition-transform group-open:rotate-180" aria-hidden="true" />Sources ({sources.length})
      </summary>
      <ul aria-label="Sources" className="divide-y border-y">
        {sources.map(({ id, label, revision, branch, kind, line, pathToEvidence, open }) => {
          const row = <>
            <span className="min-w-0 grow wrap-anywhere font-medium">{label}{line != null && " (line " + line + ")"}</span>
            <span className="min-w-0 wrap-anywhere text-xs text-muted-foreground" title={revision ?? undefined}>
              {[sourceTypes[kind], branch, revision?.slice(0, 7)].filter(Boolean).join(" · ")}
            </span>
          </>;
          const rowStyle = "flex min-h-10 flex-wrap items-center justify-between gap-x-3 gap-y-0.5 rounded-sm py-1.5 text-sm";
          return <li key={id}>
            {pathToEvidence ? pathToEvidence.startsWith("https://github.com/")
              ? <a href={pathToEvidence} target="_blank" rel="noreferrer" className={rowStyle + " hover:text-primary focus-visible:outline-2 focus-visible:outline-ring"}>{row}</a>
              : <Link to={pathToEvidence} onClick={(event) => openInPlace(event, open)} className={rowStyle + " hover:text-primary focus-visible:outline-2 focus-visible:outline-ring"}>{row}</Link>
              : <div className={rowStyle}>{row}</div>}
          </li>;
        })}
      </ul>
    </details>}
  </>;
}

const relative = new Intl.RelativeTimeFormat(undefined, { numeric: "auto" });
// shortcut: the label is computed on render and does not tick; add a timer if stale labels matter.
function ago(value: string) {
  const seconds = (new Date(value).getTime() - Date.now()) / 1000;
  for (const [unit, size] of [["year", 31536000], ["month", 2592000], ["day", 86400], ["hour", 3600], ["minute", 60]] as const) {
    if (Math.abs(seconds) >= size) return relative.format(Math.round(seconds / size), unit);
  }
  return "just now";
}

const actionStyle = "size-6 text-muted-foreground pointer-coarse:size-9";

function CopyAction({ text, label, icon: Icon = Copy }: { text: () => string; label: string; icon?: typeof Copy }) {
  const [copied, setCopied] = useState(false);
  return <Button type="button" variant="ghost" size="icon-xs" className={actionStyle}
    aria-label={copied ? "Copied" : "Copy " + label} tooltip={copied ? "Copied" : "Copy " + label} onClick={async () => {
      try {
        await navigator.clipboard.writeText(text());
        setCopied(true);
        setTimeout(() => setCopied(false), 2000);
      } catch {
        toast.error("Could not copy " + label, { description: "Select the text and copy it manually." });
      }
    }}>{copied ? <Check aria-hidden="true" className="size-3.5" /> : <Icon aria-hidden="true" className="size-3.5" />}</Button>;
}

function Action({ label, icon: Icon, disabled, onClick }: { label: string; icon: typeof Copy; disabled?: boolean; onClick: () => void }) {
  return <Button type="button" variant="ghost" size="icon-xs" className={actionStyle} aria-label={label} tooltip={label}
    disabled={disabled} onClick={onClick}><Icon aria-hidden="true" className="size-3.5" /></Button>;
}

const reveal = "opacity-0 transition-opacity group-hover/message:opacity-100 group-focus-within/message:opacity-100 [@media(hover:none)]:opacity-100";

// pinned keeps the buttons visible and reveals only the time on hover.
function MessageActions({ time, pinned = false, className = "", children }: { time?: string; pinned?: boolean; className?: string; children: ReactNode }) {
  return <div className={"flex items-center gap-0.5 text-xs text-muted-foreground " + (pinned ? "" : reveal + " has-[[data-state=open]]:opacity-100 ") + className}>
    {children}
    {time && <time dateTime={time} title={date(time)} className={"ml-1.5 tabular-nums " + (pinned ? reveal : "")}>{ago(time)}</time>}
  </div>;
}

function RunDetails({ turn }: { turn: ChatTurn }) {
  const seconds = turn.finished_at ? Math.max(0, (new Date(turn.finished_at).getTime() - new Date(turn.created_at).getTime()) / 1000) : null;
  const rows = [
    ["Model", turn.usage?.model || "Unknown"],
    ["Tokens", turn.usage?.tokens != null ? turn.usage.tokens.toLocaleString() : "Unknown"],
    ["Duration", seconds == null ? "Unknown" : seconds < 60 ? seconds.toFixed(1) + " s" : Math.round(seconds / 60) + " min"],
  ];
  return <Popover>
    <PopoverTrigger asChild>
      <Button type="button" variant="ghost" size="icon-xs" className={actionStyle} aria-label="Run details" tooltip="Run details">
        <Info aria-hidden="true" className="size-3.5" />
      </Button>
    </PopoverTrigger>
    <PopoverContent align="start" className="w-56 p-3 text-xs">
      <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1.5">
        {rows.map(([name, value]) => <div key={name} className="contents">
          <dt className="text-muted-foreground">{name}</dt><dd className="wrap-anywhere text-right tabular-nums">{value}</dd>
        </div>)}
      </dl>
    </PopoverContent>
  </Popover>;
}

function ChatArtifactList({ entries, open }: { entries: ArtifactEntry[]; open: (id: string) => void }) {
  return <ul className="divide-y">
    {entries.map(({ id, artifact }) => {
      const Icon = chatArtifactIcon[artifact.kind];
      return <li key={id}>
      <Button type="button" variant="ghost" className="h-auto min-h-10 w-full justify-start gap-2 whitespace-normal px-2 text-left pointer-coarse:min-h-11"
        onClick={() => open(id)}>
        <Icon className="size-4 shrink-0 text-muted-foreground" aria-hidden="true" />
        <span className="min-w-0 grow wrap-anywhere">{chatArtifactName(artifact)}</span>
        <span className="shrink-0 text-xs text-muted-foreground">{artifactType[artifact.kind]}</span>
        <ArrowRight className="size-3.5 text-muted-foreground" aria-hidden="true" />
      </Button>
    </li>;
    })}
  </ul>;
}

const GraphSource = lazy(() => import("./repository-code-graph").then((module) => ({ default: module.RepositoryGraphSource })));
const SecurityFindingSheet = lazy(() => import("./security").then((module) => ({ default: module.FindingSheet })));

type OpenedFinding = ChatFindingRef & { revision?: string | null; branch?: string | null };

function FindingContext({ finding, path, revision, branch, remove, open }: {
  finding: ChatFindingRef; path?: string | null; revision?: string | null; branch?: string | null; remove?: () => void;
  open?: (finding: OpenedFinding) => void;
}) {
  const Icon = finding.kind === "scan" ? ShieldCheck : FileText;
  const label = finding.kind === "scan" ? "Security finding" : "Review finding";
  const body = <>
    <Icon className="mt-0.5 size-4 shrink-0 text-primary" aria-hidden="true" />
    <span className="block min-w-0 space-y-0.5">
      <span className="block font-medium">{label}</span>
      <span className="block wrap-anywhere text-muted-foreground">
        {path || finding.finding_id.slice(0, 8)}
        {branch && <> · {branch}</>}
        {revision && <> · <code title={revision}>{revision.slice(0, 7)}</code></>}
      </span>
    </span>
  </>;
  return <div role="group" aria-label="Finding context"
    className="flex w-fit max-w-full items-start gap-2 rounded-lg border bg-card px-2.5 py-1.5 text-xs has-[button.finding-open:hover]:bg-accent">
    {open ? <button type="button" title="Open finding details"
      className="finding-open flex min-w-0 cursor-pointer items-start gap-2 rounded-sm text-left focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring"
      onClick={() => open({ ...finding, revision, branch })}>{body}</button> : body}
    {remove && <Button type="button" variant="ghost" size="icon-xs" className="-mt-0.5 pointer-coarse:size-9"
      aria-label="Remove finding context" tooltip="Remove finding context" onClick={remove}><X aria-hidden="true" /></Button>}
  </div>;
}

function answerWithSources(repositoryId: string, repositoryName: string | undefined, turn: ChatTurn) {
  const cited = new Set(turn.answer?.citations);
  const lines = turn.sources.filter((source) => cited.has(source.id)).map((source) => {
    const path = sourcePath(repositoryId, repositoryName, source);
    return "- " + source.label + (source.line != null ? " (line " + source.line + ")" : "")
      + (path ? ": " + new URL(path, window.location.origin).href : "");
  });
  return (turn.answer?.message ?? "") + (lines.length ? "\n\n## Sources\n\n" + lines.join("\n") : "") + "\n";
}

function Turn({ repositoryId, repositoryName, locationState, turn, chatBranch, progress, interactive, busy, questionLimit, openArtifact, openFinding, openFile, reply, retry, resend, retryable }: {
  repositoryId: string;
  repositoryName?: string;
  locationState: unknown;
  turn: ChatTurn;
  chatBranch?: string | null;
  progress?: ChatProgress;
  interactive: boolean;
  busy: boolean;
  questionLimit?: number;
  openArtifact: (id: string) => void;
  openFinding: (finding: OpenedFinding) => void;
  openFile: (file: OpenedFile) => void;
  reply: (message: string, output: Output) => void;
  retry: () => void;
  resend: () => void;
  retryable: boolean;
}) {
  const questions = turn.answer?.questions ?? [];
  const entries = savedArtifacts(turn.id, turn.answer);
  const actions = (turn.answer?.artifacts ?? []).filter((artifact): artifact is ChatAction => artifact.kind === "action");
  // A suggestion past the question limit would fail on send.
  const suggestions = (interactive ? turn.answer?.suggestions ?? [] : [])
    .filter((suggestion) => questionLimit === undefined || suggestion.length <= questionLimit);
  const savedFinding = turn.finding;
  const findingSource = savedFinding && turn.sources.find((source) => source.finding_id === savedFinding.finding_id
    && source.kind === savedFinding.kind);
  const locationFinding = matchFindingMetadata(locationState, repositoryId, savedFinding);
  return <article id={"chat-turn-" + turn.id} className="scroll-mt-36 space-y-5 pb-8 last:pb-4 sm:space-y-6 sm:pb-10">
    <div className="group/message space-y-1">
      <div className="ml-auto w-fit max-w-[min(90%,42rem)] rounded-2xl bg-primary px-4 py-2.5 text-primary-foreground">
        <h3 className="sr-only">Your message</h3>
        <p className="whitespace-pre-wrap wrap-anywhere text-sm leading-relaxed">{turn.question}</p>
      </div>
      <MessageActions time={turn.created_at} className="justify-end">
        <CopyAction text={() => turn.question} label="message" />
        <Action label="Edit message" icon={Pencil} onClick={retry} />
        <CopyAction text={() => {
          const url = new URL(window.location.href);
          url.hash = "chat-turn-" + turn.id;
          return url.href;
        }} label="link" icon={Link2} />
      </MessageActions>
    </div>
    <div className="group/message min-w-0 space-y-4">
      <h3 className="sr-only">Answer</h3>
      {savedFinding && <FindingContext finding={savedFinding}
        path={findingSource?.path ?? locationFinding?.path}
        revision={findingSource?.revision ?? locationFinding?.revision}
        branch={findingSource?.branch ?? locationFinding?.branch} open={openFinding} />}
      {turn.answer ? <>
        <AnswerText repositoryId={repositoryId} repositoryName={repositoryName} turn={turn} openFinding={openFinding} openFile={openFile} />
        <MessageActions time={turn.finished_at ?? turn.created_at} pinned className="-mt-2">
          <CopyAction text={() => turn.answer?.message ?? ""} label="answer" />
          <CopyAction text={() => answerWithSources(repositoryId, repositoryName, turn)} label="answer with sources" icon={CopyPlus} />
          <Action label="Download answer" icon={Download}
            onClick={() => downloadTextFile("chat-answer-" + turn.id.slice(0, 8) + ".md", answerWithSources(repositoryId, repositoryName, turn), "text/markdown")} />
          <Action label="Retry" icon={RotateCcw} disabled={busy || !retryable} onClick={resend} />
          <RunDetails turn={turn} />
        </MessageActions>
        {questions.length > 0 && <ChatQuestions questions={questions} interactive={interactive} busy={busy} limit={questionLimit}
          submit={(message) => reply(message, turn.output)} />}
        {entries.map(({ id, artifact }) => (artifact.kind === "diagram" || artifact.kind === "chart") && <section key={id}
          aria-label={chatArtifactName(artifact)} className="min-w-0 overflow-hidden rounded-lg border">
          <div className="flex items-center justify-between gap-2 border-b py-1 pr-1.5 pl-3">
            <h4 className="min-w-0 truncate text-xs font-medium">{chatArtifactName(artifact)}</h4>
            <div className="flex shrink-0 items-center gap-0.5">
              <CopyAction text={() => artifactText(artifact)} label={artifact.kind === "diagram" ? "Mermaid source" : "CSV"} />
              <Action label="Open artifact" icon={Maximize2} onClick={() => openArtifact(id)} />
            </div>
          </div>
          <div className="p-3">{artifact.kind === "diagram" ? <DiagramPreview diagram={artifact} /> : <ChartPreview chart={artifact} />}</div>
        </section>)}
        {entries.some(({ artifact }) => artifact.kind !== "diagram" && artifact.kind !== "chart") && <div className="overflow-hidden rounded-lg border [&_button]:rounded-none [&_button]:px-3">
          <ChatArtifactList entries={entries.filter(({ artifact }) => artifact.kind !== "diagram" && artifact.kind !== "chart")} open={openArtifact} />
        </div>}
        {actions.map((action, index) => <ChatActionCard key={index} action={action} repositoryId={repositoryId} enabled={!busy} chatBranch={chatBranch} />)}
        {suggestions.length > 0 && !busy && <div role="group" aria-label="Suggested follow-up questions" className="flex flex-wrap gap-2">
          {suggestions.map((suggestion, index) => <Button key={index} type="button" size="sm" variant="outline"
            className="h-auto min-h-8 whitespace-normal rounded-full text-left font-normal pointer-coarse:min-h-11"
            onClick={() => reply(suggestion, "auto")}>{suggestion}</Button>)}
        </div>}
      </> : active(turn.status) ? <div className="space-y-3">
        <p className="flex items-center gap-2 text-sm text-muted-foreground">
          <LoaderCircle aria-hidden="true" className="size-4 shrink-0 text-primary motion-safe:animate-spin" />
          {pendingLabel(turn.status, progress)}
        </p>
        {progress?.text && <div role="region" aria-label="Live answer" className="min-w-0">
          {/* Partial Mermaid source changes on every event; draw diagrams only in the saved answer. */}
          <Markdown gfm links={false} diagrams={false} className="wrap-anywhere text-[0.9375rem] leading-[1.7]">{progress.text}</Markdown>
        </div>}
      </div> : turn.status === "cancelled" ? <p className="text-sm text-muted-foreground">Answer cancelled.</p>
        : <>
          <ErrorNotice error={turn.error || "Send a new message to try again."} title="The answer could not be completed" />
          <Button type="button" size="sm" variant="ghost" className="pointer-coarse:min-h-11" onClick={retry}>Use message</Button>
        </>}
    </div>
  </article>;
}

export default function RepositoryChat({ admin }: { admin: boolean }) {
  const { repositoryId } = useParams();
  const { repository } = useWorkspaceNavigation();
  if (!repositoryId || !/^[1-9][0-9]*$/.test(repositoryId)) {
    return <Empty title="Repository unavailable">Choose a repository from the navigation.</Empty>;
  }
  if (repository?.chat_settings?.enabled === false) return <ChatDisabled repositoryId={repositoryId} admin={admin} />;
  return <ChatWorkspace key={repositoryId} repositoryId={repositoryId} admin={admin} />;
}

export function ChatDisabled({ repositoryId, admin }: { repositoryId: string; admin: boolean }) {
  return <>
    <h1 className="sr-only">Repository chat</h1>
    <FeatureOff id="repository-chat-disabled" name="Repository chat" icon={MessageSquareOff} title="Repository chat is disabled" features={capabilities}
      description={admin ? "Turn on chat to ask about this repository."
        : "An administrator has turned off chat for this repository."}
      settings={admin ? { label: "Open chat settings", to: `/repositories/${repositoryId}/settings?tab=chat` } : undefined} />
  </>;
}

function ChatWorkspace({ repositoryId, admin }: { repositoryId: string; admin: boolean }) {
  const { repository } = useWorkspaceNavigation();
  const questionLimit = repository?.chat_settings?.max_question_chars ?? undefined;
  const location = useLocation();
  const [params, setParams] = useSearchParams();
  const requestedChat = params.get("chat");
  const selected = chatUuid(requestedChat);
  const invalidChat = requestedChat !== null && selected === null;
  const linkedFinding = !selected ? findingFromQuery(params) : null;
  // A new chat takes its pull request or branch from the URL; a saved chat keeps its own.
  const requestedScope: ChatScope = selected || linkedFinding ? {}
    : pullId(params.get("pr")) ? { pr: params.get("pr")! } : params.get("branch") ? { branch: params.get("branch")! } : {};
  const invalidFinding = !linkedFinding
    && ["finding_type", "finding_id", "record_id"].some((key) => params.has(key));
  const cache = useQueryClient();
  const scope = useId();
  const threadLog = useRef<HTMLDivElement>(null);
  const messageInput = useRef<HTMLTextAreaElement>(null);
  const toolbarRow = useRef<HTMLDivElement>(null);
  const artifactsButton = useRef<HTMLButtonElement>(null);
  const artifactTrigger = useRef<HTMLElement | null>(null);
  const focusComposerOnClose = useRef(false);
  const follow = useRef(true);
  const [historyOpen, setHistoryOpen] = useState(false);
  const [historySearch, setHistorySearch] = useState("");
  const [historyQuery, setHistoryQuery] = useState("");
  const [renaming, setRenaming] = useState<{ id: string; title: string } | null>(null);
  const [deleting, setDeleting] = useState<ChatSummary | null>(null);
  const [artifactsOpen, setArtifactsOpen] = useState(false);
  const [openedArtifact, setOpenedArtifact] = useState<string | null>(null);
  const [openedFinding, setOpenedFinding] = useState<OpenedFinding | null>(null);
  const [openedFile, setOpenedFile] = useState<OpenedFile | null>(null);
  const [drafts, setDrafts] = useState<Record<string, Draft>>({});
  const focusAfterMove = useRef(false);
  const [toolbarSlot, setToolbarSlot] = useState<HTMLElement | null>(null);
  const path = "/repositories/" + repositoryId + "/chats";
  const historyRoot = ["repository-chat", scope, path, "history"] as const;
  const historyKey = [...historyRoot, historyQuery] as const;
  const detailKey = (id: string | null) => ["repository-chat", scope, path, id] as const;

  const history = useInfiniteQuery({
    queryKey: historyKey,
    queryFn: async ({ pageParam, signal }): Promise<Schema["ChatSummaryPage"]> => {
      const query = new URLSearchParams();
      if (pageParam) query.set("offset", String(pageParam));
      if (!historyQuery) {
        const items = await api<ChatSummary[]>(path + (query.size ? "?" + query : ""), "GET", undefined, undefined, signal);
        return { items, next_offset: items.length === pageSize ? pageParam + pageSize : null };
      }
      // Search skips matches that only exist in masked text, so the server reports where the next page starts.
      query.set("query", historyQuery);
      return api("/repositories/" + repositoryId + "/chat-search?" + query, "GET", undefined, undefined, signal);
    },
    enabled: historyOpen,
    initialPageParam: 0,
    getNextPageParam: (page) => page.next_offset ?? undefined,
    retry: false,
    gcTime: 0,
  });
  const detail = useQuery<Schema["ChatDetail"], ApiError>({
    queryKey: detailKey(selected),
    queryFn: ({ signal }) => api(path + "/" + selected, "GET", undefined, undefined, signal),
    enabled: selected !== null,
    gcTime: 0,
    retry: false,
    refetchInterval: ({ state }) => !authError(state.error) && state.data?.turns.some((turn) => active(turn.status))
      ? 3000 : false,
  });
  const revision = useQuery<Schema["ChatRevision"], ApiError>({
    queryKey: [...detailKey(selected), "revision"],
    queryFn: ({ signal }) => api(path + "/" + selected + "/revision", "GET", undefined, undefined, signal),
    enabled: selected !== null && Boolean(detail.data?.turns.length),
    staleTime: 300_000,
    retry: false,
  });
  const send = useMutation({
    mutationFn: ({ chatId, body }: SendInput) => api<ChatTurn>(path + "/" + chatId + "/turns", "POST", body),
    gcTime: 0,
  });
  const manage = useMutation({
    mutationFn: ({ chatId, title }: ManageInput) => title === undefined
      ? api<null>(path + "/" + chatId, "DELETE") : api<ChatSummary>(path + "/" + chatId, "PATCH", { title }),
    onSuccess: (_result, { chatId, title }) => {
      void cache.invalidateQueries({ queryKey: historyRoot });
      if (title !== undefined) { setRenaming(null); return; }
      setDeleting(null);
      cache.removeQueries({ queryKey: detailKey(chatId), exact: true });
      if (selected === chatId) setParams({}, { state: location.state });
    },
  });
  useEffect(() => {
    const timer = setTimeout(() => setHistoryQuery(historySearch.trim()), 250);
    return () => clearTimeout(timer);
  }, [historySearch]);
  const cancel = useMutation({
    mutationFn: ({ chatId, turnId }: CancelInput) => api<ChatTurn>(path + "/" + chatId + "/turns/" + turnId + "/cancel", "POST"),
    gcTime: 0,
  });

  const authorizedChat = !detail.error && detail.data?.id === selected ? detail.data : undefined;
  const streamingId = authorizedChat?.turns.find((turn) => active(turn.status))?.id;
  const refetchDetail = detail.refetch;
  const refreshStream = useCallback(async () => {
    const result = await refetchDetail({ cancelRefetch: false });
    return !authError(result.error) && Boolean(result.data?.turns.some((turn) => turn.id === streamingId && active(turn.status)));
  }, [refetchDetail, streamingId]);
  const eventPath = selected && streamingId ? "/api/v1" + path + "/" + selected + "/turns/" + streamingId + "/events" : null;
  const live = useRepositoryChatProgress(eventPath, refreshStream);
  const chat = live?.blocked ? undefined : authorizedChat;
  const activeTurn = chat?.turns.find((turn) => active(turn.status));
  const lastTurn = chat?.turns.at(-1);
  const entries = [...(chat?.turns ?? [])].reverse().flatMap(({ id, answer }) => savedArtifacts(id, answer));
  const artifact = entries.find(({ id }) => id === openedArtifact)?.artifact;
  const [model, setModel] = useState<ModelChoice | null>(savedModel);
  const clearModel = useCallback(() => setModel(null), []);
  const [effort, setEffort] = useState<Effort>(savedEffort);
  const modelKey = (model ? model.connection_id + "\u0000" + model.model : "") + "\u0000" + effort;
  const scopeKey = requestedScope.pr ? "pr:" + requestedScope.pr : requestedScope.branch ? "branch:" + requestedScope.branch : "";
  const draftKey = selected ?? "new:" + findingKey(linkedFinding) + ":" + scopeKey;
  // The Rules page opens a new chat with a rules request; the user still reviews and sends it.
  const [ruleSuggestion, setRuleSuggestion] = useState(() => (location.state as { ruleSuggestion?: unknown } | null)?.ruleSuggestion === true);
  useEffect(() => {
    // History state survives reloads and chat links forward it, so drop the request once it is in component state.
    const state = location.state as { ruleSuggestion?: unknown } | null;
    if (state?.ruleSuggestion === undefined) return;
    const { ruleSuggestion: _, ...rest } = state;
    setParams(params, { replace: true, state: rest });
  }, [location.state, params, setParams]);
  const suggestRules = ruleSuggestion && !selected && !linkedFinding;
  const draft = drafts[draftKey] ?? {
    question: linkedFinding ? "Explain this finding and where it was detected." : suggestRules ? ruleSuggestionQuestion : "",
    output: suggestRules ? "rules" : "auto",
    finding: linkedFinding,
  };
  const attachedFinding = draft.finding;
  const findingMetadata = repository ? matchFindingMetadata(location.state, repositoryId, attachedFinding) : undefined;
  const needsConnection = repository && !repository.chat_settings?.connection_id && (!repository.connection_id || repository.connection_requires_setup);
  const selectedUnavailable = selected !== null && !chat;
  const requestedPull = useQuery<Schema["PRDetail"], ApiError>({
    queryKey: ["/pulls/" + requestedScope.pr],
    queryFn: ({ signal }) => api("/pulls/" + requestedScope.pr, "GET", undefined, undefined, signal),
    enabled: Boolean(requestedScope.pr), retry: false, staleTime: 60_000,
  });
  const pullTitle = requestedPull.data?.pull_request.title;
  const scopeLabel = chat ? (chat.pull_number != null ? "PR #" + chat.pull_number : chat.branch ?? null)
    : requestedScope.pr ? (requestedPull.data ? "PR #" + requestedPull.data.pull_request.number : "Pull request")
      : requestedScope.branch ?? null;
  const scopeKind = chat ? (chat.pull_number != null ? "pr" : chat.branch ? "branch" : null)
    : requestedScope.pr ? "pr" : requestedScope.branch ? "branch" : null;
  const cannotEdit = Boolean(invalidChat || invalidFinding || selectedUnavailable || needsConnection || send.isPending);
  // A 404 concerns only the selected chat, such as a locked one; the list has its own access check.
  const listDenied = detail.error?.status !== 404 && (authError(detail.error) || live?.blocked);
  const savedChats = history.error || listDenied ? [] : history.data?.pages.flatMap((page) => page.items) ?? [];

  // A copied message link opens at that message once; later answers scroll as usual.
  const linkedTurn = useRef(location.hash.startsWith("#chat-turn-") ? location.hash.slice(1) : "");
  useLayoutEffect(() => setToolbarSlot(document.getElementById(breadcrumbActionsId)), []);
  useLayoutEffect(() => {
    follow.current = true;
  }, [selected, lastTurn?.id]);
  // The page scrolls, so the scrollbar sits at the window edge.
  useEffect(() => {
    const track = () => {
      follow.current = window.innerHeight + window.scrollY >= document.documentElement.scrollHeight - 72;
    };
    window.addEventListener("scroll", track, { passive: true });
    return () => window.removeEventListener("scroll", track);
  }, []);
  useLayoutEffect(() => {
    const log = threadLog.current;
    if (!log || !lastTurn || !follow.current) return;
    if (active(lastTurn.status)) window.scrollTo(0, document.documentElement.scrollHeight);
    else {
      const linked = linkedTurn.current && document.getElementById(linkedTurn.current);
      if (linked) linkedTurn.current = "";
      const turn = linked || document.getElementById("chat-turn-" + lastTurn.id);
      if (turn && log.contains(turn)) turn.scrollIntoView({ block: "start" });
    }
  }, [selected, lastTurn?.id, lastTurn?.status, live?.progress?.text]);

  function selectChat(id: string | null, scope: Record<string, string> = {}) {
    setParams(id ? { chat: id } : scope, { state: location.state });
    setHistoryOpen(false);
    setArtifactsOpen(false);
    setOpenedArtifact(null);
    send.reset();
    cancel.reset();
  }

  function startOnLatest() {
    const question = lastTurn?.question ?? "";
    const output = lastTurn?.output ?? "auto";
    const next: ChatScope = chat?.pr_id ? { pr: chat.pr_id } : chat?.branch ? { branch: chat.branch } : {};
    // One navigation, so Back returns to the chat this one replaced.
    selectChat(null, scopeParams(next));
    // The new chat pins the latest revision at its first message; old answers stay with their revision.
    const key = "new::" + (next.pr ? "pr:" + next.pr : next.branch ? "branch:" + next.branch : "");
    setDrafts((previous) => ({ ...previous, [key]: { question, output, finding: null } }));
    requestAnimationFrame(() => messageInput.current?.focus());
  }

  function editDraft(question: string, output: Output, finding = draft.finding) {
    send.reset();
    setDrafts((previous) => ({ ...previous, [draftKey]: { question, output, finding, newChatId: previous[draftKey]?.newChatId } }));
  }

  function reuseQuestion(question: string, output: Output, finding = draft.finding) {
    editDraft(question, output, finding);
    messageInput.current?.focus();
  }

  function updateTurn(chatId: string, turn: ChatTurn) {
    cache.setQueryData<Schema["ChatDetail"]>(detailKey(chatId), (previous) => previous && {
      ...previous,
      turns: previous.turns.some(({ id }) => id === turn.id)
        ? previous.turns.map((saved) => saved.id === turn.id ? turn : saved)
        : [...previous.turns, turn],
    });
    void cache.invalidateQueries({ queryKey: detailKey(chatId), exact: true });
  }

  // A reply from a questions form keeps its own answers and leaves the composer draft unchanged.
  function sendMessage(message: string, output: Output, finding = draft.finding, reply = false) {
    const question = message.trim();
    if (!question || cannotEdit || activeTurn) return;
    const requestId = (!reply && draft.question.trim() === question && draft.output === output
      && findingKey(finding) === findingKey(draft.finding) && draft.requestModel === modelKey ? draft.requestId : undefined) ?? crypto.randomUUID();
    const chatId = selected ?? draft.newChatId ?? crypto.randomUUID();
    if (!reply) setDrafts((previous) => ({ ...previous, [draftKey]: { question: message, output, finding, requestId, requestModel: modelKey, newChatId: chatId } }));
    const scopeBody = selected ? {} : requestedScope.pr ? { pull_request_id: requestedScope.pr } : requestedScope.branch ? { branch: requestedScope.branch } : {};
    send.mutate({ chatId, body: { request_id: requestId, question, output, ...(finding ? { finding } : {}), ...scopeBody, connection_id: model?.connection_id ?? null, model: model?.model ?? "", effort } }, {
      onSuccess: (turn) => {
        if (!reply) setDrafts((previous) => {
          const next = { ...previous };
          delete next[draftKey];
          return next;
        });
        if (!reply) setRuleSuggestion(false);
        follow.current = true;
        if (selected) updateTurn(chatId, turn);
        else {
          void cache.invalidateQueries({ queryKey: historyKey });
          selectChat(chatId);
        }
        // The composer remounts when the first message moves it to the bottom, which can happen after this frame.
        if (!reply) {
          focusAfterMove.current = empty;
          requestAnimationFrame(() => messageInput.current?.focus());
        }
      },
    });
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    sendMessage(draft.question, draft.output);
  }

  function cancelTurn() {
    if (!selected || !activeTurn) return;
    cancel.mutate({ chatId: selected, turnId: activeTurn.id }, { onSuccess: (turn) => {
      updateTurn(selected, turn);
      messageInput.current?.focus();
    } });
  }

  function openArtifact(id: string) {
    artifactTrigger.current = artifactsOpen ? artifactsButton.current
      : document.activeElement instanceof HTMLElement ? document.activeElement : null;
    focusComposerOnClose.current = false;
    setOpenedArtifact(id);
    setArtifactsOpen(false);
  }

  function revisePlan(filename: string) {
    editDraft(("Revise " + filename + "\n\n" + draft.question).slice(0, questionLimit), "plan");
    focusComposerOnClose.current = true;
    setOpenedArtifact(null);
  }

  const status = send.isPending ? "Sending message…" : selectedUnavailable && !detail.error ? "Loading chat…"
    : activeTurn ? pendingLabel(activeTurn.status, live?.progress)
      : lastTurn?.status === "done" ? "Answer ready." : lastTurn?.status === "cancelled" ? "Answer cancelled." : "";

  const empty = !invalidChat && !invalidFinding && !detail.error && !selectedUnavailable && !chat?.turns.length;
  // The moved composer stays disabled until the new chat loads; focus it once it can take input.
  const composerDisabled = cannotEdit && !send.isPending;
  useEffect(() => {
    if (empty || composerDisabled || !focusAfterMove.current) return;
    focusAfterMove.current = false;
    messageInput.current?.focus();
  }, [empty, composerDisabled]);
  const toolbar = <>
    {admin && <Button asChild variant="ghost" size="icon" className="pointer-coarse:size-11" tooltip="Chat settings">
      <Link to={`/repositories/${repositoryId}/settings?tab=chat`} aria-label="Chat settings"><Settings2 aria-hidden="true" /></Link>
    </Button>}
    <Popover open={artifactsOpen} onOpenChange={setArtifactsOpen}>
      <PopoverTrigger asChild>
        <Button ref={artifactsButton} type="button" size="icon" variant="ghost" aria-label={entries.length ? "Artifacts (" + entries.length + ")" : "Artifacts"} tooltip="Saved artifacts"
          className="pointer-coarse:size-11"><Files aria-hidden="true" /></Button>
      </PopoverTrigger>
      <PopoverContent aria-label="Saved artifacts" align="end" className="max-w-[calc(100vw-2rem)] p-2"
        onCloseAutoFocus={(event) => { if (openedArtifact) event.preventDefault(); }}>
        <h2 className="px-2 py-1.5 text-xs font-semibold">Saved artifacts</h2>
        {entries.length ? <div className="max-h-80 overflow-auto"><ChatArtifactList entries={entries} open={openArtifact} /></div>
          : <p className="px-2 py-1.5 text-sm text-muted-foreground">This chat has no saved artifacts yet.</p>}
        <Link to={`/repositories/${repositoryId}/chat/artifacts`} className="mt-1 block rounded-md px-2 py-1.5 text-xs font-medium text-primary hover:bg-muted focus-visible:outline-2 focus-visible:outline-ring">View all artifacts</Link>
      </PopoverContent>
    </Popover>
    <Button type="button" size="icon" variant="ghost" aria-label="New chat" tooltip="New chat" className="pointer-coarse:size-11"
      disabled={send.isPending} onClick={() => {
        selectChat(null);
        requestAnimationFrame(() => messageInput.current?.focus());
      }}><SquarePen aria-hidden="true" /></Button>
    <Button type="button" size="icon" variant="ghost" aria-label="Previous chats" tooltip="Previous chats" aria-expanded={historyOpen}
      className="pointer-coarse:size-11" onClick={() => setHistoryOpen(true)}><PanelRightOpen aria-hidden="true" /></Button>
  </>;

  // Show the count only near the limit, so it does not distract during normal use.
  const nearLimit = questionLimit !== undefined && draft.question.length >= questionLimit * 0.8;
  // shortcut: a new branch chat suggests no files, because the branch list has no head SHA; add one to show branch files.
  const mentions = useChatMentions({ repositoryId, commitSha: selected ? chat?.commit_sha ?? null : requestedScope.branch ? null : undefined,
    headSha: requestedScope.pr ? requestedPull.data?.pull_request.head_sha : undefined, value: draft.question,
    limit: questionLimit, input: messageInput });
  const composerForm = <form className="grid w-full gap-2" onSubmit={submit}>
    {needsConnection && <div className="flex gap-2.5 rounded-xl bg-warning/8 px-3.5 py-3 text-sm text-warning">
      <TriangleAlert aria-hidden="true" className="mt-0.5 size-4 shrink-0" />
      <p>Select a shared AI connection for this repository to send a message.
        {admin && <> <Link className="font-medium underline underline-offset-4" to={"/repositories/" + repositoryId + "/settings?tab=chat"}>Chat settings</Link></>}</p>
    </div>}
    <ErrorNotice error={send.error} title="Could not send message" />
    <ErrorNotice error={cancel.error} title="Could not cancel the answer" />
    <div className="relative cursor-text rounded-3xl bg-muted/70 p-2.5 transition-shadow focus-within:ring-2 focus-within:ring-ring/40 dark:bg-muted/50"
      onClick={(event) => { if (event.target === event.currentTarget || event.target === toolbarRow.current) messageInput.current?.focus(); }}>
      {attachedFinding && <div className="px-1.5 pt-0.5">
        <FindingContext finding={attachedFinding} {...findingMetadata} open={setOpenedFinding}
          remove={send.isPending ? undefined : () => {
            if (!linkedFinding) editDraft(draft.question, draft.output, null);
            else selectChat(null);
          }} />
      </div>}
      <label className="sr-only" htmlFor={scope + "-message"}>Message</label>
      {mentions.list}
      <Textarea {...mentions.inputProps} id={scope + "-message"} ref={messageInput} className="min-h-11 max-h-48 resize-none border-0 bg-transparent px-2.5 py-2 text-[0.9375rem] leading-relaxed shadow-none focus-visible:ring-0 dark:bg-transparent [field-sizing:content]"
        rows={1} placeholder="Ask about this repository…" aria-describedby={nearLimit ? scope + "-count" : undefined} value={draft.question} maxLength={questionLimit}
        // Read-only while sending keeps focus in the field; disabled would drop it.
        disabled={cannotEdit && !send.isPending} readOnly={send.isPending}
        // The seeded rules request has no visible output picker, so a different question goes back to automatic output.
        onChange={(event) => editDraft(event.currentTarget.value,
          draft.output === "rules" && event.currentTarget.value !== ruleSuggestionQuestion ? "auto" : draft.output)}
        onKeyDown={(event) => {
          if (mentions.keyDown(event) || event.key !== "Enter" || event.nativeEvent.isComposing || event.altKey || event.shiftKey) return;
          event.preventDefault();
          // Browsers insert nothing for ⌘/Ctrl + Enter; insertText keeps the controlled value and undo history.
          if (event.metaKey || event.ctrlKey) document.execCommand("insertText", false, "\n");
          else sendMessage(draft.question, draft.output);
        }} />
      <div ref={toolbarRow} className="flex min-h-9 items-center gap-1 px-1">
        {/* The pickers wrap on narrow screens so the send button always keeps its place. */}
        <div className="flex min-w-0 flex-1 flex-wrap items-center gap-1">
        {!selected && !linkedFinding && <ScopePicker repositoryId={repositoryId} value={requestedScope} label={scopeLabel ?? "Default branch"}
          disabled={cannotEdit} onChange={(next) => setParams(scopeParams(next), { state: location.state })} />}
        <ModelPicker repositoryId={repositoryId} value={model} disabled={cannotEdit} onUnavailable={clearModel}
          onChange={(value) => { setModel(value); saveModel(value); }} />
        <EffortPicker value={effort} disabled={cannotEdit} onChange={(value) => { setEffort(value); saveEffort(value); }} />
        </div>
        <div className="ml-auto flex shrink-0 items-center gap-2">
          {nearLimit && <span id={scope + "-count"} className={"text-xs tabular-nums " + (draft.question.length >= questionLimit ? "text-destructive" : "text-muted-foreground")}>
            {draft.question.length.toLocaleString()} / {questionLimit.toLocaleString()}
          </span>}
          {activeTurn ? <Button type="button" size="icon" className="rounded-full pointer-coarse:size-11"
            aria-label="Cancel answer" tooltip="Cancel answer" disabled={cancel.isPending} onClick={cancelTurn}>
            {cancel.isPending ? <LoaderCircle aria-hidden="true" className="animate-spin" /> : <Square aria-hidden="true" className="size-3 fill-current" />}
          </Button>
            : <Button type="submit" size="icon" aria-label="Send" tooltip="Send (Enter) · New line (Shift+Enter)" className="rounded-full pointer-coarse:size-11"
              disabled={cannotEdit || !draft.question.trim()}>
              <ArrowUp aria-hidden="true" />
            </Button>}
        </div>
      </div>
    </div>
    <p role="status" aria-live="polite" className="sr-only">{status}</p>
  </form>;

  return <section aria-labelledby={scope + "-heading"}
    className="-mt-2 -mb-6 flex min-h-[calc(100dvh-12rem)] min-w-0 flex-col lg:-mb-8 lg:min-h-[calc(100dvh-10rem)]">
    <h1 id={scope + "-heading"} className="sr-only">Repository chat</h1>
    {toolbarSlot && createPortal(toolbar, toolbarSlot)}

    <div ref={threadLog} aria-label="Chat messages" role="region" className="flex flex-1 flex-col px-1">
      {invalidChat || invalidFinding ? <div className="mx-auto w-full max-w-[46rem] py-16 text-center">
        <h2 className="text-base font-semibold">{invalidFinding ? "Finding link is invalid" : "Chat link is invalid"}</h2>
        <p className="mt-2 text-sm text-muted-foreground">Choose a saved chat or start a new chat.</p>
      </div>
        : detail.error ? <div className="mx-auto w-full max-w-[46rem] space-y-3 py-6">
          <ErrorNotice error={detail.error} title="Could not load this chat" />
          <Button type="button" variant="outline" size="sm" disabled={detail.isFetching} onClick={() => void detail.refetch()}>Retry chat</Button>
        </div> : selectedUnavailable ? <div aria-label="Loading chat" className="mx-auto w-full max-w-[46rem] space-y-3 py-6">
          <Skeleton className="ml-auto h-9 w-5/12 rounded-xl" />
          <Skeleton className="h-3 w-3/4 rounded-sm" />
          <Skeleton className="h-3 w-2/3 rounded-sm" />
        </div> : chat?.turns.length ? <div className="mx-auto w-full max-w-[46rem] pt-2">
          <h2 className="sr-only">Messages</h2>
          <p className="mb-6 flex items-center justify-center gap-1.5 text-xs text-muted-foreground" title={chat.commit_sha}>
            <GitCommitHorizontal className="size-3.5" aria-hidden="true" />
            {lastTurn?.finding ? "Repository context" : scopeLabel ? (scopeKind === "branch" ? "Branch " : "") + scopeLabel + " · head" : "Revision"} <code>{chat.commit_sha.slice(0, 7)}</code>
          </p>
          {!lastTurn?.finding && revision.data?.latest_sha && revision.data.latest_sha !== chat.commit_sha &&
            <div role="status" className="-mt-3 mb-6 flex flex-wrap items-center justify-center gap-x-2 gap-y-1 text-xs text-muted-foreground">
              <span>This chat uses <code>{chat.commit_sha.slice(0, 7)}</code>. The repository is now at <code title={revision.data.latest_sha}>{revision.data.latest_sha.slice(0, 7)}</code>.</span>
              <Button type="button" variant="link" size="sm" className="h-auto p-0 text-xs pointer-coarse:min-h-11" disabled={cannotEdit}
                onClick={startOnLatest}>New chat on latest revision</Button>
            </div>}
          {chat.turns.map((turn) => <Turn key={turn.id} repositoryId={repositoryId} repositoryName={repository?.full_name}
            locationState={repository ? location.state : undefined} turn={turn} chatBranch={chat.branch}
            progress={turn.id === streamingId ? live?.progress : undefined}
            interactive={turn.id === lastTurn?.id && !activeTurn} retryable={!activeTurn} busy={cannotEdit} questionLimit={questionLimit}
            openArtifact={openArtifact} openFinding={setOpenedFinding} openFile={setOpenedFile} reply={(message, output) => sendMessage(message, output, null, true)}
            retry={() => reuseQuestion(turn.question, turn.output, turn.finding ?? null)}
            resend={() => sendMessage(turn.question, turn.output, turn.finding ?? null, true)} />)}
        </div> : <div className="mx-auto flex w-full max-w-[46rem] flex-1 flex-col justify-center pb-[12vh]">
          <div className="text-center">
            <h2 className="text-2xl font-semibold tracking-tight sm:text-3xl">{linkedFinding ? "Ask about this finding"
              : scopeLabel ? "Ask about " + (scopeKind === "branch" ? "branch " : "") + scopeLabel : "Explore this repository"}</h2>
            <p className="mt-2 text-sm leading-relaxed text-muted-foreground">{linkedFinding
              ? "Ask about the saved evidence at the commit where the finding was recorded."
              : scopeKind === "pr" ? (pullTitle ? pullTitle + " · " : "") + "Answers use the changes in this pull request."
                : scopeKind === "branch" ? "Answers use the changes in this branch against the default branch."
                  : "Ask about the code, review and scan findings, or a feature you want to build."}</p>
            <ErrorNotice error={requestedPull.error} title="Could not load the pull request" />
          </div>
          <div className="mt-7">{composerForm}</div>
          {!linkedFinding && <div className="mt-4 flex flex-wrap justify-center gap-2">
            {(scopeKind ? scopePrompts(scopeKind) : [...dataPrompts(repository), ...prompts]).map(({ label, question, output, icon: Icon }) => <button key={label} type="button"
              className="inline-flex min-h-9 items-center gap-2 rounded-full bg-muted/50 px-3.5 text-sm text-muted-foreground transition-colors hover:bg-muted hover:text-foreground focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring disabled:pointer-events-none disabled:opacity-50 pointer-coarse:min-h-11"
              disabled={cannotEdit} onClick={() => reuseQuestion(question, output)}>
              <Icon aria-hidden="true" className="size-4 text-primary" />{label}
            </button>)}
          </div>}
        </div>}
    </div>

    {!empty && <div className="sticky bottom-0 z-10 mx-auto w-full max-w-[46rem] shrink-0 bg-background pt-2 pb-[max(1rem,env(safe-area-inset-bottom))]">{composerForm}</div>}

    <Sheet open={historyOpen} onOpenChange={setHistoryOpen}>
      <SheetContent side="right" className="w-full gap-0 sm:max-w-sm">
        <SheetHeader className="border-b-0 pb-2">
          <SheetTitle>Previous chats</SheetTitle>
          <SheetDescription className="sr-only">Saved chats for this repository</SheetDescription>
        </SheetHeader>
        <nav aria-label="Previous chats" className="flex min-h-0 flex-1 flex-col gap-1 px-2 pb-4">
          <Button type="button" variant="ghost" className="justify-start gap-2 px-3" disabled={send.isPending} onClick={() => {
            selectChat(null);
            requestAnimationFrame(() => messageInput.current?.focus());
          }}><SquarePen aria-hidden="true" />New chat</Button>
          <Button asChild variant="ghost" className="justify-start gap-2 px-3">
            <Link to={`/repositories/${repositoryId}/chat/artifacts`}><Files aria-hidden="true" />All artifacts</Link>
          </Button>
          <label className="relative mx-1 mt-1 mb-1 block">
            <span className="sr-only">Search chats</span>
            <Search aria-hidden="true" className="pointer-events-none absolute top-1/2 left-2.5 size-4 -translate-y-1/2 text-muted-foreground" />
            <Input type="search" value={historySearch} maxLength={100} placeholder="Search chats…" className="pl-8"
              onChange={(event) => setHistorySearch(event.target.value)} />
          </label>
          <ErrorNotice error={manage.error && !deleting ? manage.error : null} title="Could not update the chat" />
          {history.isPending && <p className="px-3 py-2 text-sm text-muted-foreground">Loading chats…</p>}
          {history.error && <div className="space-y-2 px-1">
            <ErrorNotice error={history.error} title="Could not load chats" />
            <Button type="button" size="sm" variant="outline" onClick={() => void history.refetch()}>Retry history</Button>
          </div>}
          {!history.isPending && !history.error && savedChats.length === 0 && !listDenied &&
            <p className="px-3 py-2 text-sm text-muted-foreground">{historyQuery ? "No chats match your search." : "Saved chats will appear here."}</p>}
          {savedChats.length > 0 && <ul className="min-h-0 flex-1 space-y-0.5 overflow-x-hidden overflow-y-auto">
            {savedChats.map((saved) => <li key={saved.id} className={"group/chat flex min-w-0 items-center gap-1 rounded-lg pr-1 transition-colors"
              // The row, not only the link, shows hover and selection, so the actions button sits inside the highlight.
              + (renaming?.id === saved.id || saved.locked ? "" : " hover:bg-muted has-[a[aria-current=page]]:bg-accent has-[a[aria-current=page]]:text-accent-foreground")}>
              {renaming?.id === saved.id ? <form className="flex-1 px-1 py-1" onSubmit={(event) => {
                event.preventDefault();
                if (renaming.title.trim()) manage.mutate({ chatId: saved.id, title: renaming.title.trim() });
              }}>
                <Input autoFocus aria-label="Chat title" value={renaming.title} maxLength={100} disabled={manage.isPending}
                  onChange={(event) => setRenaming({ id: saved.id, title: event.target.value })}
                  onKeyDown={(event) => { if (event.key === "Escape") { event.stopPropagation(); setRenaming(null); manage.reset(); } }}
                  onBlur={() => { if (!manage.isPending) setRenaming(null); }} />
              </form> : saved.locked ? <div className="flex min-h-10 min-w-0 flex-1 items-center justify-between gap-3 px-3 py-2 text-sm text-muted-foreground">
                <div className="min-w-0">
                  <p className="flex min-w-0 items-center gap-1.5">
                    <LockKeyhole aria-hidden="true" className="size-3.5 shrink-0" />
                    <span className="min-w-0 truncate" title={saved.title}>{saved.title}</span>
                  </p>
                  <p className="text-xs">Locked because the file policy changed.</p>
                </div>
                <span className="shrink-0 whitespace-nowrap"><ListDate value={saved.created_at} /></span>
              </div> : <Link to={{ pathname: location.pathname, search: "?" + new URLSearchParams({ chat: saved.id }) }}
                state={location.state} aria-current={selected === saved.id ? "page" : undefined}
                aria-disabled={send.isPending || undefined}
                className="flex min-h-10 min-w-0 flex-1 items-center justify-between gap-3 rounded-lg px-3 py-2 text-sm focus-visible:outline-2 focus-visible:outline-ring pointer-coarse:min-h-11"
                onClick={(event) => {
                  if (send.isPending) { event.preventDefault(); return; }
                  setHistoryOpen(false);
                  setOpenedArtifact(null);
                  send.reset();
                  cancel.reset();
                }}>
                <span className="min-w-0 truncate" title={saved.title}>{saved.title}</span>
                <span className="flex shrink-0 items-center gap-2 whitespace-nowrap">
                  {(saved.pull_number != null || saved.branch) && <span className="max-w-24 truncate rounded bg-muted px-1.5 text-xs text-muted-foreground">
                    {saved.pull_number != null ? "PR #" + saved.pull_number : saved.branch}</span>}
                  <ListDate value={saved.created_at} />
                </span>
              </Link>}
              {renaming?.id !== saved.id && <DropdownMenu>
                <DropdownMenuTrigger asChild>
                  <Button type="button" variant="ghost" size="icon-xs" aria-label={"Actions for " + saved.title} tooltip="Actions"
                    className="shrink-0 pointer-coarse:size-11" disabled={send.isPending || manage.isPending}>
                    <MoreHorizontal aria-hidden="true" />
                  </Button>
                </DropdownMenuTrigger>
                <DropdownMenuContent align="end">
                  {!saved.locked && <DropdownMenuItem onSelect={() => { manage.reset(); setRenaming({ id: saved.id, title: saved.title }); }}>
                    <Pencil aria-hidden="true" />Rename
                  </DropdownMenuItem>}
                  <DropdownMenuItem variant="destructive" onSelect={() => { manage.reset(); setDeleting(saved); }}>
                    <Trash2 aria-hidden="true" />Delete
                  </DropdownMenuItem>
                </DropdownMenuContent>
              </DropdownMenu>}
            </li>)}
          </ul>}
          {history.hasNextPage && !listDenied && <Button type="button" size="sm" variant="ghost" className="justify-start"
            disabled={history.isFetchingNextPage} onClick={() => void history.fetchNextPage()}>Load more chats</Button>}
        </nav>
      </SheetContent>
    </Sheet>
    <Dialog open={!!deleting} onOpenChange={(open) => { if (!open && !manage.isPending) { setDeleting(null); manage.reset(); } }}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>Delete this chat?</DialogTitle>
          <DialogDescription>“{deleting?.title}” and its saved artifacts will be deleted. An answer in progress stops.</DialogDescription>
        </DialogHeader>
        <ErrorNotice error={manage.error} />
        <div className="flex justify-end gap-2">
          <Button variant="outline" disabled={manage.isPending} onClick={() => { setDeleting(null); manage.reset(); }}>Cancel</Button>
          <Button variant="destructive" disabled={manage.isPending}
            onClick={() => { if (deleting) manage.mutate({ chatId: deleting.id }); }}>{manage.isPending ? "Deleting…" : "Delete chat"}</Button>
        </div>
      </DialogContent>
    </Dialog>
    <ReviewFindingSheet id={openedFinding?.kind === "review" ? openedFinding.finding_id : null}
      repositoryId={Number(repositoryId)} onClose={() => setOpenedFinding(null)} />
    {openedFinding?.kind === "scan" && <Suspense fallback={null}>
      <SecurityFindingSheet id={openedFinding.finding_id} onClose={() => setOpenedFinding(null)}
        scanId={openedFinding.record_id ?? undefined} headSha={openedFinding.revision ?? undefined}
        branch={openedFinding.branch ?? undefined} />
    </Suspense>}
    <Sheet open={Boolean(openedFile)} onOpenChange={(open) => { if (!open) setOpenedFile(null); }}>
      <SheetContent className="w-full gap-0 sm:max-w-[53rem]">
        {openedFile && <>
          <SheetHeader className="pr-12">
            <SheetTitle className="wrap-anywhere">{openedFile.path.split("/").pop()}</SheetTitle>
            <SheetDescription className="wrap-anywhere">
              {openedFile.path} · <code title={openedFile.revision}>{openedFile.revision.slice(0, 7)}</code>
            </SheetDescription>
            <Link to={`/repositories/${repositoryId}/code/file?` + new URLSearchParams({ path: openedFile.path, commit_sha: openedFile.revision, start_byte: String(openedFile.startByte) })}
              className="w-fit text-xs font-medium text-primary hover:underline">Open file page</Link>
          </SheetHeader>
          <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain p-4">
            <Suspense fallback={<Loading />}>
              <GraphSource key={JSON.stringify(openedFile)} repositoryId={repositoryId} commit={openedFile.revision} path={openedFile.path} initialStart={openedFile.startByte} />
            </Suspense>
          </div>
        </>}
      </SheetContent>
    </Sheet>
    <Sheet open={Boolean(artifact)} onOpenChange={(open) => { if (!open) setOpenedArtifact(null); }}>
      <SheetContent className="w-full max-w-[min(100%,53rem)] gap-0 sm:max-w-[53rem] [&>button]:z-20" onCloseAutoFocus={(event) => {
        event.preventDefault();
        const target = focusComposerOnClose.current ? messageInput.current : artifactTrigger.current;
        if (target?.isConnected) target.focus();
        else messageInput.current?.focus();
        focusComposerOnClose.current = false;
      }}>
        {artifact && <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain">
          <SheetHeader className="sr-only">
            <SheetTitle>{chatArtifactName(artifact)}</SheetTitle>
            <SheetDescription>Saved repository chat artifact</SheetDescription>
          </SheetHeader>
          <div className="pt-1">
            <ChatArtifact artifact={artifact} repositoryId={Number(repositoryId)} canAddRules={admin} revise={artifact.kind === "plan" && !cannotEdit
              ? () => revisePlan(artifact.filename) : undefined} />
          </div>
        </div>}
      </SheetContent>
    </Sheet>
  </section>;
}
