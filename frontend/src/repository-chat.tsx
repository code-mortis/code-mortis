import { useInfiniteQuery, useMutation, useQueries, useQuery, useQueryClient } from "@tanstack/react-query";
import { ArrowRight, ArrowUp, Braces, Check, ChevronDown, Copy, CopyPlus, Download, FileText, Files, GitCommitHorizontal, Info, Link2, LoaderCircle, MessageSquareOff, Network, PanelRightOpen, Pencil, RotateCcw, Settings2, ShieldCheck, Square, SquarePen, TriangleAlert, X } from "lucide-react";
import { lazy, Suspense, useCallback, useEffect, useId, useLayoutEffect, useRef, useState, type FormEvent, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { Link, useLocation, useParams, useSearchParams } from "react-router-dom";
import { api, type ApiError, type Schema } from "./api";
import { toast } from "sonner";
import { active, date, Empty, ErrorNotice, FeatureOff, ListDate, Markdown } from "./components/common";
import { breadcrumbActionsId } from "./components/app-breadcrumb";
import { ChatArtifact, chatArtifactName } from "./components/repository-chat-artifact";
import { ChatQuestions } from "./components/repository-chat-questions";
import { Button } from "./components/ui/button";
import { Combobox, ComboboxCollection, ComboboxContent, ComboboxEmpty, ComboboxGroup, ComboboxInput, ComboboxItem, ComboboxLabel, ComboboxList, ComboboxTrigger } from "./components/ui/combobox";
import { DropdownMenu, DropdownMenuContent, DropdownMenuLabel, DropdownMenuRadioGroup, DropdownMenuRadioItem, DropdownMenuTrigger } from "./components/ui/dropdown-menu";
import { Popover, PopoverContent, PopoverTrigger } from "./components/ui/popover";
import { Sheet, SheetContent, SheetDescription, SheetHeader, SheetTitle } from "./components/ui/sheet";
import { Skeleton } from "./components/ui/skeleton";
import { Textarea } from "./components/ui/textarea";
import { chatPhases, useRepositoryChatProgress } from "./hooks/use-repository-chat-progress";
import { useWorkspaceNavigation } from "./hooks/use-workspace-navigation";
import { ReviewFindingSheet } from "./reviews";
import { findingFromQuery, findingKey, githubFindingBlob, matchFindingMetadata, type ChatFindingRef } from "./lib/repository-chat-finding";

type ChatTurn = Schema["ChatTurnOut"];
type ChatSource = Schema["ChatSource"];
type Artifact = Schema["ChatAnswer"]["artifacts"][number];
type Output = NonNullable<Schema["ChatInput"]["output"]>;
type ModelChoice = { connection_id: string; model: string };
type Effort = Schema["ChatInput"]["effort"];
type Draft = { question: string; output: Output; requestId?: string; requestModel?: string; newChatId?: string; finding?: ChatFindingRef | null };
type SendInput = { chatId: string; body: Schema["ChatInput"] };
type CancelInput = { chatId: string; turnId: string };
type ArtifactEntry = { id: string; artifact: Artifact };

const pageSize = 25;

const outputModes: { value: Output; label: string }[] = [
  { value: "auto", label: "Ask" },
  { value: "plan", label: "Plan" },
  { value: "chart", label: "Chart" },
  { value: "diagram", label: "Diagram" },
  { value: "file", label: "Text file" },
];
const prompts = [
  { label: "Explain the architecture", question: "Explain this repository's architecture and main entry points.", output: "auto", icon: Braces },
  { label: "Summarize recent findings", question: "Summarize recent review and scan findings. Explain their current status and the scope of the results.", output: "auto", icon: ShieldCheck },
  { label: "Map a feature flow", question: "Draw a flow diagram for the main workflow in this repository. Use evidence from the code.", output: "diagram", icon: Network },
  { label: "Plan a feature", question: "Help me plan this feature: ", output: "plan", icon: FileText },
] satisfies { label: string; question: string; output: Output; icon: typeof Network }[];
const capabilities = [
  { label: "Ask about the code with cited sources", icon: Braces },
  { label: "Discuss review and scan findings", icon: ShieldCheck },
  { label: "Create plans, diagrams, and charts", icon: Network },
];

const authError = (error?: ApiError | null) => [401, 403, 404, 409].includes(error?.status ?? 0);
const pendingLabel = (status: string, phase?: keyof typeof chatPhases) => phase
  ? chatPhases[phase] : status === "queued" ? chatPhases.queued : "Thinking…";
const artifactId = (turnId: string, index: number) => turnId + "-" + index;
const artifactType = { plan: "Plan", file: "File", chart: "Chart", diagram: "Diagram" } as const;

function OutputPicker({ value, disabled, onChange }: { value: Output; disabled: boolean; onChange: (value: Output) => void }) {
  const selected = outputModes.find((mode) => mode.value === value) ?? outputModes[0];
  return <Combobox items={outputModes} value={selected} itemToStringLabel={(mode) => mode.label} autoHighlight
    disabled={disabled} onValueChange={(mode) => { if (mode) onChange(mode.value); }}>
    <ComboboxTrigger render={<Button type="button" variant="outline" size="sm" />}
      aria-label={`Create: ${selected.label}`}
      className="h-8 gap-2 rounded-full bg-muted/35 text-xs hover:bg-muted aria-expanded:bg-muted pointer-coarse:h-11">
      {selected.label}
    </ComboboxTrigger>
    <ComboboxContent side="top" aria-label="Create" className="w-40 min-w-0">
      <ComboboxInput aria-label="Find a mode" placeholder="Find a mode…" showTrigger={false} />
      <ComboboxEmpty>No modes found.</ComboboxEmpty>
      <ComboboxList>
        {(mode: (typeof outputModes)[number]) => <ComboboxItem key={mode.value} value={mode} className="min-h-8 pointer-coarse:min-h-11">
          {mode.label}
        </ComboboxItem>}
      </ComboboxList>
    </ComboboxContent>
  </Combobox>;
}

const efforts: { value: Effort; label: string }[] = [
  { value: "low", label: "Low" }, { value: "medium", label: "Medium" }, { value: "high", label: "High" },
];

function EffortPicker({ value, disabled, onChange }: { value: Effort; disabled: boolean; onChange: (value: Effort) => void }) {
  const label = efforts.find((effort) => effort.value === value)?.label ?? "Medium";
  return <DropdownMenu>
    <DropdownMenuTrigger asChild disabled={disabled}>
      <Button type="button" variant="ghost" size="sm" aria-label={`Effort: ${label}`}
        className="h-8 rounded-full text-xs text-muted-foreground hover:bg-muted aria-expanded:bg-muted pointer-coarse:h-11">{label}</Button>
    </DropdownMenuTrigger>
    <DropdownMenuContent side="top" align="start" className="w-36">
      <DropdownMenuLabel>Effort</DropdownMenuLabel>
      <DropdownMenuRadioGroup value={value} onValueChange={(next) => onChange(next as Effort)}>
        {efforts.map((effort) => <DropdownMenuRadioItem key={effort.value} value={effort.value} className="pointer-coarse:min-h-11">
          {effort.label}
        </DropdownMenuRadioItem>)}
      </DropdownMenuRadioGroup>
    </DropdownMenuContent>
  </DropdownMenu>;
}

type ModelItem = { key: string; choice: ModelChoice | null; label: string };

function ModelPicker({ repositoryId, value, disabled, onChange }: {
  repositoryId: string; value: ModelChoice | null; disabled: boolean; onChange: (value: ModelChoice | null) => void;
}) {
  const { repository } = useWorkspaceNavigation();
  const [opened, setOpened] = useState(false);
  const connectionsPath = "/connections?repository_id=" + repositoryId;
  const connections = useQuery({ queryKey: [connectionsPath], queryFn: () => api<Schema["ConnectionOut"][]>(connectionsPath), retry: false });
  const shared = connections.data?.filter((connection) => connection.kind === "api") ?? [];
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
      className="h-8 max-w-48 gap-1.5 rounded-full text-xs text-muted-foreground hover:bg-muted aria-expanded:bg-muted pointer-coarse:h-11">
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

function chatUuid(value: string | null) {
  return value && /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i.test(value) ? value.toLowerCase() : null;
}

function sourcePath(repositoryId: string, repositoryName: string | undefined, source: ChatSource) {
  const repository = "/repositories/" + repositoryId;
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

function AnswerText({ repositoryId, repositoryName, turn }: { repositoryId: string; repositoryName?: string; turn: ChatTurn }) {
  if (!turn.answer) return null;
  const cited = new Set(turn.answer.citations);
  const sources = turn.sources.filter((source) => cited.has(source.id)).map((source) => ({
    ...source, pathToEvidence: sourcePath(repositoryId, repositoryName, source),
  }));
  const links = new Map<string, string>();
  const references = sources.flatMap(({ id, pathToEvidence }, index) => {
    if (!pathToEvidence || !/^source-[0-9]+$/.test(id)) return [];
    const marker = "#chat-citation-" + index;
    links.set(marker, pathToEvidence);
    return ["[" + id + "]: " + marker];
  });
  const content = [turn.answer.message, references.join("\n")].join("\n\n");
  const sourceTypes = { code: "Code", graph: "Code graph", scan: "Security scan", review: "Review", context: "Repository context" };
  return <>
    <Markdown gfm links={false} citations={links} className="wrap-anywhere text-[0.9375rem] leading-[1.7] [&_p]:max-w-[72ch] [&_h1]:text-xl [&_h2]:text-lg [&_h3]:text-base">{content}</Markdown>
    {sources.length > 0 && <details className="group">
      <summary className="flex w-fit min-h-9 cursor-pointer list-none items-center gap-2 rounded-sm text-xs font-medium text-muted-foreground hover:text-foreground focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring pointer-coarse:min-h-11 [&::-webkit-details-marker]:hidden">
        <ChevronDown className="size-3.5 transition-transform group-open:rotate-180" aria-hidden="true" />Sources ({sources.length})
      </summary>
      <ul aria-label="Sources" className="divide-y border-y">
        {sources.map(({ id, label, revision, branch, kind, line, pathToEvidence }) => {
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
              : <Link to={pathToEvidence} className={rowStyle + " hover:text-primary focus-visible:outline-2 focus-visible:outline-ring"}>{row}</Link>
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
    aria-label={copied ? "Copied" : "Copy " + label} title={"Copy " + label} onClick={async () => {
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
  return <Button type="button" variant="ghost" size="icon-xs" className={actionStyle} aria-label={label} title={label}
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
      <Button type="button" variant="ghost" size="icon-xs" className={actionStyle} aria-label="Run details" title="Run details">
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
    {entries.map(({ id, artifact }) => <li key={id}>
      <Button type="button" variant="ghost" className="h-auto min-h-10 w-full justify-start gap-2 whitespace-normal px-2 text-left pointer-coarse:min-h-11"
        onClick={() => open(id)}>
        <FileText className="size-4 shrink-0 text-muted-foreground" aria-hidden="true" />
        <span className="min-w-0 grow wrap-anywhere">{chatArtifactName(artifact)}</span>
        <span className="shrink-0 text-xs text-muted-foreground">{artifactType[artifact.kind]}</span>
        <ArrowRight className="size-3.5 text-muted-foreground" aria-hidden="true" />
      </Button>
    </li>)}
  </ul>;
}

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
      aria-label="Remove finding context" onClick={remove}><X aria-hidden="true" /></Button>}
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

function download(filename: string, text: string) {
  const url = URL.createObjectURL(new Blob([text], { type: "text/markdown" }));
  const link = Object.assign(document.createElement("a"), { href: url, download: filename });
  link.click();
  URL.revokeObjectURL(url);
}

function Turn({ repositoryId, repositoryName, locationState, turn, progress, interactive, busy, questionLimit, openArtifact, openFinding, reply, retry, resend, retryable }: {
  repositoryId: string;
  repositoryName?: string;
  locationState: unknown;
  turn: ChatTurn;
  progress?: { phase: keyof typeof chatPhases; text: string };
  interactive: boolean;
  busy: boolean;
  questionLimit?: number;
  openArtifact: (id: string) => void;
  openFinding: (finding: OpenedFinding) => void;
  reply: (message: string, output: Output) => void;
  retry: () => void;
  resend: () => void;
  retryable: boolean;
}) {
  const questions = turn.answer?.questions ?? [];
  const entries = turn.answer?.artifacts.map((artifact, index) => ({
    id: artifactId(turn.id, index), artifact,
  })) ?? [];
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
        <AnswerText repositoryId={repositoryId} repositoryName={repositoryName} turn={turn} />
        <MessageActions time={turn.finished_at ?? turn.created_at} pinned className="-mt-2">
          <CopyAction text={() => turn.answer?.message ?? ""} label="answer" />
          <CopyAction text={() => answerWithSources(repositoryId, repositoryName, turn)} label="answer with sources" icon={CopyPlus} />
          <Action label="Download answer" icon={Download}
            onClick={() => download("chat-answer-" + turn.id.slice(0, 8) + ".md", answerWithSources(repositoryId, repositoryName, turn))} />
          <Action label="Retry" icon={RotateCcw} disabled={busy || !retryable} onClick={resend} />
          <RunDetails turn={turn} />
        </MessageActions>
        {questions.length > 0 && <ChatQuestions questions={questions} interactive={interactive} busy={busy} limit={questionLimit}
          submit={(message) => reply(message, turn.output)} />}
        {entries.length > 0 && <div className="rounded-lg border px-1.5"><ChatArtifactList entries={entries} open={openArtifact} /></div>}
      </> : active(turn.status) ? <div className="space-y-3">
        <p className="flex items-center gap-2 text-sm text-muted-foreground">
          <LoaderCircle aria-hidden="true" className="size-4 shrink-0 text-primary motion-safe:animate-spin" />
          {pendingLabel(turn.status, progress?.phase)}
        </p>
        {progress?.text && <div role="region" aria-label="Live answer" className="min-w-0">
          <Markdown gfm links={false} className="wrap-anywhere text-[0.9375rem] leading-[1.7]">{progress.text}</Markdown>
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

function ChatDisabled({ repositoryId, admin }: { repositoryId: string; admin: boolean }) {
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
  const invalidFinding = !linkedFinding
    && ["finding_type", "finding_id", "record_id"].some((key) => params.has(key));
  const cache = useQueryClient();
  const scope = useId();
  const threadLog = useRef<HTMLDivElement>(null);
  const messageInput = useRef<HTMLTextAreaElement>(null);
  const artifactsButton = useRef<HTMLButtonElement>(null);
  const artifactTrigger = useRef<HTMLElement | null>(null);
  const focusComposerOnClose = useRef(false);
  const follow = useRef(true);
  const [historyOpen, setHistoryOpen] = useState(false);
  const [artifactsOpen, setArtifactsOpen] = useState(false);
  const [openedArtifact, setOpenedArtifact] = useState<string | null>(null);
  const [openedFinding, setOpenedFinding] = useState<OpenedFinding | null>(null);
  const [drafts, setDrafts] = useState<Record<string, Draft>>({});
  const [toolbarSlot, setToolbarSlot] = useState<HTMLElement | null>(null);
  const path = "/repositories/" + repositoryId + "/chats";
  const historyKey = ["repository-chat", scope, path, "history"] as const;
  const detailKey = (id: string | null) => ["repository-chat", scope, path, id] as const;

  const history = useInfiniteQuery({
    queryKey: historyKey,
    queryFn: ({ pageParam, signal }) => api<Schema["ChatSummary"][]>(path + (pageParam ? "?offset=" + pageParam : ""), "GET", undefined, undefined, signal),
    enabled: historyOpen,
    initialPageParam: 0,
    getNextPageParam: (page, _pages, offset) => page.length === pageSize ? offset + pageSize : undefined,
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
  const send = useMutation({
    mutationFn: ({ chatId, body }: SendInput) => api<ChatTurn>(path + "/" + chatId + "/turns", "POST", body),
    gcTime: 0,
  });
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
  const entries = [...(chat?.turns ?? [])].reverse().flatMap(({ id, answer }) => (answer?.artifacts ?? []).map((artifact, index) => ({
    id: artifactId(id, index), artifact,
  })));
  const artifact = entries.find(({ id }) => id === openedArtifact)?.artifact;
  const [model, setModel] = useState<ModelChoice | null>(null);
  const [effort, setEffort] = useState<Effort>("medium");
  const modelKey = (model ? model.connection_id + "\u0000" + model.model : "") + "\u0000" + effort;
  const draftKey = selected ?? "new:" + findingKey(linkedFinding);
  const draft = drafts[draftKey] ?? {
    question: linkedFinding ? "Explain this finding and where it was detected." : "",
    output: lastTurn?.output ?? "auto",
    finding: linkedFinding,
  };
  const attachedFinding = draft.finding;
  const findingMetadata = repository ? matchFindingMetadata(location.state, repositoryId, attachedFinding) : undefined;
  const needsConnection = repository && !repository.chat_settings?.connection_id && (!repository.connection_id || repository.connection_requires_setup);
  const selectedUnavailable = selected !== null && !chat;
  const cannotEdit = Boolean(invalidChat || invalidFinding || selectedUnavailable || needsConnection || send.isPending);
  const detailDenied = authError(detail.error) || live?.blocked;
  const savedChats = history.error || detailDenied ? [] : history.data?.pages.flat() ?? [];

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

  function selectChat(id: string | null) {
    setParams(id ? { chat: id } : {}, { state: location.state });
    setHistoryOpen(false);
    setArtifactsOpen(false);
    setOpenedArtifact(null);
    send.reset();
    cancel.reset();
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
    send.mutate({ chatId, body: { request_id: requestId, question, output, ...(finding ? { finding } : {}), connection_id: model?.connection_id ?? null, model: model?.model ?? "", effort } }, {
      onSuccess: (turn) => {
        if (!reply) setDrafts((previous) => {
          const next = { ...previous };
          delete next[draftKey];
          return next;
        });
        follow.current = true;
        if (selected) updateTurn(chatId, turn);
        else {
          void cache.invalidateQueries({ queryKey: historyKey });
          selectChat(chatId);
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
    : activeTurn ? pendingLabel(activeTurn.status, live?.progress?.phase)
      : lastTurn?.status === "done" ? "Answer ready." : lastTurn?.status === "cancelled" ? "Answer cancelled." : "";

  const empty = !invalidChat && !invalidFinding && !detail.error && !selectedUnavailable && !chat?.turns.length;
  const toolbar = <>
    {admin && <Button asChild variant="ghost" size="icon" className="pointer-coarse:size-11">
      <Link to={`/repositories/${repositoryId}/settings?tab=chat`} aria-label="Chat settings" title="Chat settings"><Settings2 aria-hidden="true" /></Link>
    </Button>}
    {entries.length > 0 && <Popover open={artifactsOpen} onOpenChange={setArtifactsOpen}>
      <PopoverTrigger asChild>
        <Button ref={artifactsButton} type="button" size="icon" variant="ghost" aria-label={"Artifacts (" + entries.length + ")"} title="Saved artifacts"
          className="pointer-coarse:size-11"><Files aria-hidden="true" /></Button>
      </PopoverTrigger>
      <PopoverContent aria-label="Saved artifacts" align="end" className="max-w-[calc(100vw-2rem)] p-2"
        onCloseAutoFocus={(event) => { if (openedArtifact) event.preventDefault(); }}>
        <h2 className="px-2 py-1.5 text-xs font-semibold">Saved artifacts</h2>
        <div className="max-h-80 overflow-auto"><ChatArtifactList entries={entries} open={openArtifact} /></div>
      </PopoverContent>
    </Popover>}
    <Button type="button" size="icon" variant="ghost" aria-label="New chat" title="New chat" className="pointer-coarse:size-11"
      disabled={send.isPending} onClick={() => {
        selectChat(null);
        requestAnimationFrame(() => messageInput.current?.focus());
      }}><SquarePen aria-hidden="true" /></Button>
    <Button type="button" size="icon" variant="ghost" aria-label="Previous chats" title="Previous chats" aria-expanded={historyOpen}
      className="pointer-coarse:size-11" onClick={() => setHistoryOpen(true)}><PanelRightOpen aria-hidden="true" /></Button>
  </>;

  const composerForm = <form className="grid w-full gap-2" onSubmit={submit}>
    {needsConnection && <div className="flex gap-2.5 rounded-xl bg-warning/8 px-3.5 py-3 text-sm text-warning">
      <TriangleAlert aria-hidden="true" className="mt-0.5 size-4 shrink-0" />
      <p>Select a shared AI connection for this repository to send a message.
        {admin && <> <Link className="font-medium underline underline-offset-4" to={"/repositories/" + repositoryId + "/settings?tab=chat"}>Chat settings</Link></>}</p>
    </div>}
    <ErrorNotice error={send.error} title="Could not send message" />
    <ErrorNotice error={cancel.error} title="Could not cancel the answer" />
    <div className="rounded-3xl bg-muted/70 p-2.5 transition-shadow focus-within:ring-2 focus-within:ring-ring/30 dark:bg-muted/50">
      {attachedFinding && <div className="px-1.5 pt-0.5">
        <FindingContext finding={attachedFinding} {...findingMetadata} open={setOpenedFinding}
          remove={send.isPending ? undefined : () => {
            if (!linkedFinding) editDraft(draft.question, draft.output, null);
            else selectChat(null);
          }} />
      </div>}
      <label className="sr-only" htmlFor={scope + "-message"}>Message</label>
      <Textarea id={scope + "-message"} ref={messageInput} className="min-h-11 max-h-48 resize-none border-0 bg-transparent px-2.5 py-2 text-[0.9375rem] leading-relaxed shadow-none focus-visible:ring-0 dark:bg-transparent [field-sizing:content]"
        rows={1} placeholder="Ask about this repository…" value={draft.question} maxLength={questionLimit} disabled={cannotEdit}
        onChange={(event) => editDraft(event.currentTarget.value, draft.output)}
        onKeyDown={(event) => {
          if (event.key !== "Enter" || event.nativeEvent.isComposing || event.altKey || event.shiftKey) return;
          event.preventDefault();
          // Browsers insert nothing for ⌘/Ctrl + Enter; insertText keeps the controlled value and undo history.
          if (event.metaKey || event.ctrlKey) document.execCommand("insertText", false, "\n");
          else sendMessage(draft.question, draft.output);
        }} />
      <div className="flex min-h-9 items-center justify-between gap-2 px-1">
        <OutputPicker value={draft.output} disabled={cannotEdit} onChange={(output) => editDraft(draft.question, output)} />
        <ModelPicker repositoryId={repositoryId} value={model} disabled={cannotEdit} onChange={setModel} />
        <EffortPicker value={effort} disabled={cannotEdit} onChange={setEffort} />
        <div className="ml-auto flex items-center gap-2">
          {activeTurn && <Button type="button" size="icon" variant="outline" className="rounded-full pointer-coarse:size-11"
            aria-label="Cancel answer" title="Cancel answer" disabled={cancel.isPending} onClick={cancelTurn}>
            <Square aria-hidden="true" className="size-3 fill-current" />
          </Button>}
          <Button type="submit" size="icon" aria-label="Send" title="Send (Enter)" className="rounded-full pointer-coarse:size-11"
            disabled={cannotEdit || !draft.question.trim() || Boolean(activeTurn)}>
            <ArrowUp aria-hidden="true" />
          </Button>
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
            {lastTurn?.finding ? "Repository context" : "Revision"} <code>{chat.commit_sha.slice(0, 7)}</code>
          </p>
          {chat.turns.map((turn) => <Turn key={turn.id} repositoryId={repositoryId} repositoryName={repository?.full_name}
            locationState={repository ? location.state : undefined} turn={turn}
            progress={turn.id === streamingId ? live?.progress : undefined}
            interactive={turn.id === lastTurn?.id && !activeTurn} retryable={!activeTurn} busy={cannotEdit} questionLimit={questionLimit}
            openArtifact={openArtifact} openFinding={setOpenedFinding} reply={(message, output) => sendMessage(message, output, null, true)}
            retry={() => reuseQuestion(turn.question, turn.output, turn.finding ?? null)}
            resend={() => sendMessage(turn.question, turn.output, turn.finding ?? null, true)} />)}
        </div> : <div className="mx-auto flex w-full max-w-[46rem] flex-1 flex-col justify-center pb-[12vh]">
          <div className="text-center">
            <h2 className="text-2xl font-semibold tracking-tight sm:text-3xl">{linkedFinding ? "Ask about this finding" : "Explore this repository"}</h2>
            <p className="mt-2 text-sm leading-relaxed text-muted-foreground">{linkedFinding
              ? "Ask about the saved evidence at the commit where the finding was recorded."
              : "Ask about the code, review and scan findings, or a feature you want to build."}</p>
          </div>
          <div className="mt-7">{composerForm}</div>
          {!linkedFinding && <div className="mt-4 flex flex-wrap justify-center gap-2">
            {prompts.map(({ label, question, output, icon: Icon }) => <button key={label} type="button"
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
          {history.isPending && <p className="px-3 py-2 text-sm text-muted-foreground">Loading chats…</p>}
          {history.error && <div className="space-y-2 px-1">
            <ErrorNotice error={history.error} title="Could not load chats" />
            <Button type="button" size="sm" variant="outline" onClick={() => void history.refetch()}>Retry history</Button>
          </div>}
          {!history.isPending && !history.error && savedChats.length === 0 && !detailDenied &&
            <p className="px-3 py-2 text-sm text-muted-foreground">Saved chats will appear here.</p>}
          {savedChats.length > 0 && <ul className="min-h-0 flex-1 space-y-0.5 overflow-auto">
            {savedChats.map((saved) => <li key={saved.id}>
              <Link to={{ pathname: location.pathname, search: "?" + new URLSearchParams({ chat: saved.id }) }}
                state={location.state} aria-current={selected === saved.id ? "page" : undefined}
                aria-disabled={send.isPending || undefined}
                className="flex min-h-10 items-center justify-between gap-3 rounded-lg px-3 py-2 text-sm transition-colors hover:bg-muted focus-visible:outline-2 focus-visible:outline-ring aria-[current=page]:bg-accent aria-[current=page]:text-accent-foreground pointer-coarse:min-h-11"
                onClick={(event) => {
                  if (send.isPending) { event.preventDefault(); return; }
                  setHistoryOpen(false);
                  setOpenedArtifact(null);
                  send.reset();
                  cancel.reset();
                }}>
                <span className="min-w-0 truncate" title={saved.title}>{saved.title}</span>
                <span className="shrink-0 whitespace-nowrap"><ListDate value={saved.created_at} /></span>
              </Link>
            </li>)}
          </ul>}
          {history.hasNextPage && !detailDenied && <Button type="button" size="sm" variant="ghost" className="justify-start"
            disabled={history.isFetchingNextPage} onClick={() => void history.fetchNextPage()}>Load more chats</Button>}
        </nav>
      </SheetContent>
    </Sheet>
    <ReviewFindingSheet id={openedFinding?.kind === "review" ? openedFinding.finding_id : null}
      repositoryId={Number(repositoryId)} onClose={() => setOpenedFinding(null)} />
    {openedFinding?.kind === "scan" && <Suspense fallback={null}>
      <SecurityFindingSheet id={openedFinding.finding_id} onClose={() => setOpenedFinding(null)}
        scanId={openedFinding.record_id ?? undefined} headSha={openedFinding.revision ?? undefined}
        branch={openedFinding.branch ?? undefined} />
    </Suspense>}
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
            <ChatArtifact artifact={artifact} revise={artifact.kind === "plan" && !cannotEdit
              ? () => revisePlan(artifact.filename) : undefined} />
          </div>
        </div>}
      </SheetContent>
    </Sheet>
  </section>;
}
