import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ArrowRight, ArrowUp, Braces, ChevronDown, FileText, Files, GitCommitHorizontal, History, LoaderCircle, Network, Plus, ShieldCheck, Square, X } from "lucide-react";
import { useCallback, useId, useLayoutEffect, useRef, useState, type FormEvent } from "react";
import { Link, useLocation, useParams, useSearchParams } from "react-router-dom";
import { api, type ApiError, type Schema } from "./api";
import { active, Empty, ErrorNotice, ListDate, Markdown } from "./components/common";
import { ChatArtifact, chatArtifactName } from "./components/repository-chat-artifact";
import { RepositorySettingsShortcut } from "./components/repository-header";
import { ChatQuestions } from "./components/repository-chat-questions";
import { Button } from "./components/ui/button";
import { Combobox, ComboboxContent, ComboboxEmpty, ComboboxInput, ComboboxItem, ComboboxList, ComboboxTrigger } from "./components/ui/combobox";
import { Popover, PopoverContent, PopoverTrigger } from "./components/ui/popover";
import { Sheet, SheetContent, SheetDescription, SheetHeader, SheetTitle } from "./components/ui/sheet";
import { Skeleton } from "./components/ui/skeleton";
import { Textarea } from "./components/ui/textarea";
import { chatPhases, useRepositoryChatProgress } from "./hooks/use-repository-chat-progress";
import { useWorkspaceNavigation } from "./hooks/use-workspace-navigation";
import { findingFromQuery, findingKey, githubFindingBlob, matchFindingMetadata, type ChatFindingRef } from "./lib/repository-chat-finding";

type ChatTurn = Schema["ChatTurnOut"];
type ChatSource = Schema["ChatSource"];
type Artifact = Schema["ChatAnswer"]["artifacts"][number];
type Output = NonNullable<Schema["ChatInput"]["output"]>;
type Draft = { question: string; output: Output; requestId?: string; newChatId?: string; finding?: ChatFindingRef | null };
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

function FindingContext({ finding, path, revision, branch, remove }: {
  finding: ChatFindingRef; path?: string | null; revision?: string | null; branch?: string | null; remove?: () => void;
}) {
  const Icon = finding.kind === "scan" ? ShieldCheck : FileText;
  const label = finding.kind === "scan" ? "Security finding" : "Review finding";
  return <div role="group" aria-label="Finding context"
    className="flex w-fit max-w-full items-start gap-2 rounded-lg border bg-card px-2.5 py-1.5 text-xs">
    <Icon className="mt-0.5 size-4 shrink-0 text-primary" aria-hidden="true" />
    <div className="min-w-0 space-y-0.5">
      <p className="font-medium">{label}</p>
      <p className="wrap-anywhere text-muted-foreground">
        {path || finding.finding_id.slice(0, 8)}
        {branch && <> · {branch}</>}
        {revision && <> · <code title={revision}>{revision.slice(0, 7)}</code></>}
      </p>
    </div>
    {remove && <Button type="button" variant="ghost" size="icon-xs" className="-mt-0.5 pointer-coarse:size-9"
      aria-label="Remove finding context" onClick={remove}><X aria-hidden="true" /></Button>}
  </div>;
}

function Turn({ repositoryId, repositoryName, locationState, turn, progress, interactive, busy, questionLimit, openArtifact, reply, retry }: {
  repositoryId: string;
  repositoryName?: string;
  locationState: unknown;
  turn: ChatTurn;
  progress?: { phase: keyof typeof chatPhases; text: string };
  interactive: boolean;
  busy: boolean;
  questionLimit?: number;
  openArtifact: (id: string) => void;
  reply: (message: string, output: Output) => void;
  retry: () => void;
}) {
  const questions = turn.answer?.questions ?? [];
  const entries = turn.answer?.artifacts.map((artifact, index) => ({
    id: artifactId(turn.id, index), artifact,
  })) ?? [];
  const savedFinding = turn.finding;
  const findingSource = savedFinding && turn.sources.find((source) => source.finding_id === savedFinding.finding_id
    && source.kind === savedFinding.kind);
  const locationFinding = matchFindingMetadata(locationState, repositoryId, savedFinding);
  return <article id={"chat-turn-" + turn.id} className="space-y-5 pb-8 last:pb-4 sm:space-y-6 sm:pb-10">
    <div className="ml-auto w-fit max-w-[min(90%,42rem)] rounded-2xl bg-muted/65 px-4 py-2.5">
      <h3 className="sr-only">Your message</h3>
      <p className="whitespace-pre-wrap wrap-anywhere text-sm leading-relaxed">{turn.question}</p>
    </div>
    <div className="min-w-0 space-y-4">
      <h3 className="sr-only">Answer</h3>
      {savedFinding && <FindingContext finding={savedFinding}
        path={findingSource?.path ?? locationFinding?.path}
        revision={findingSource?.revision ?? locationFinding?.revision}
        branch={findingSource?.branch ?? locationFinding?.branch} />}
      {turn.answer ? <>
        <AnswerText repositoryId={repositoryId} repositoryName={repositoryName} turn={turn} />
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
  if (repository?.chat_settings?.enabled === false) {
    return <Empty title="Repository chat is disabled">{admin
      ? <Link className="underline" to={`/repositories/${repositoryId}/settings?tab=chat`}>Chat settings</Link>
      : "An administrator has turned off chat for this repository."}</Empty>;
  }
  return <ChatWorkspace key={repositoryId} repositoryId={repositoryId} admin={admin} />;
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
  const [drafts, setDrafts] = useState<Record<string, Draft>>({});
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

  useLayoutEffect(() => {
    follow.current = true;
  }, [selected, lastTurn?.id]);
  useLayoutEffect(() => {
    const log = threadLog.current;
    if (!log || !lastTurn || !follow.current) return;
    if (active(lastTurn.status)) log.scrollTop = log.scrollHeight;
    else {
      const turn = document.getElementById("chat-turn-" + lastTurn.id);
      if (turn && log.contains(turn)) log.scrollTop += turn.getBoundingClientRect().top - log.getBoundingClientRect().top - 20;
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
      && findingKey(finding) === findingKey(draft.finding) ? draft.requestId : undefined) ?? crypto.randomUUID();
    const chatId = selected ?? draft.newChatId ?? crypto.randomUUID();
    if (!reply) setDrafts((previous) => ({ ...previous, [draftKey]: { question: message, output, finding, requestId, newChatId: chatId } }));
    send.mutate({ chatId, body: { request_id: requestId, question, output, ...(finding ? { finding } : {}) } }, {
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

  return <section aria-labelledby={scope + "-heading"}
    className="mx-auto flex h-[max(28rem,calc(100dvh-13rem))] max-w-4xl min-w-0 flex-col lg:h-[max(32rem,calc(100dvh-9.5rem))]">
    <header className="flex shrink-0 flex-wrap items-center justify-between gap-x-4 gap-y-2 border-b pb-3 sm:pb-4">
      <div className="min-w-0">
        <h1 id={scope + "-heading"} className="text-xl font-semibold tracking-tight sm:text-2xl">Repository chat</h1>
        {chat && <p className="mt-1 flex items-center gap-1.5 text-xs text-muted-foreground" title={chat.commit_sha}>
          <GitCommitHorizontal className="size-3.5" aria-hidden="true" />
          {lastTurn?.finding ? "Repository context" : "Revision"} <code>{chat.commit_sha.slice(0, 7)}</code>
        </p>}
      </div>
      <div className="flex shrink-0 items-center gap-1.5">
        {admin && <RepositorySettingsShortcut repositoryId={repositoryId} section="chat" />}
        <Popover open={historyOpen} onOpenChange={setHistoryOpen}>
          <PopoverTrigger asChild>
            <Button type="button" size="icon" variant="ghost" aria-label="Previous chats" title="Previous chats" className="pointer-coarse:size-11">
              <History aria-hidden="true" />
            </Button>
          </PopoverTrigger>
          <PopoverContent align="end" className="max-w-[calc(100vw-2rem)] p-2" aria-label="Previous chats">
            <nav aria-label="Previous chats" className="space-y-1">
              <h2 className="px-2 py-1.5 text-xs font-semibold">Previous chats</h2>
              {history.isPending && <p className="px-2 text-sm text-muted-foreground">Loading chats…</p>}
              {history.error && <div className="space-y-2">
                <ErrorNotice error={history.error} title="Could not load chats" />
                <Button type="button" size="sm" variant="outline" onClick={() => void history.refetch()}>Retry history</Button>
              </div>}
              {!history.isPending && !history.error && savedChats.length === 0 && !detailDenied &&
                <p className="px-2 pb-1.5 text-xs text-muted-foreground">Saved chats will appear here.</p>}
              {savedChats.length > 0 && <ul className="max-h-80 space-y-0.5 overflow-auto">
                {savedChats.map((saved) => <li key={saved.id}>
                  <Link to={{ pathname: location.pathname, search: "?" + new URLSearchParams({ chat: saved.id }) }}
                    state={location.state} aria-current={selected === saved.id ? "page" : undefined}
                    aria-disabled={send.isPending || undefined}
                    className="grid min-h-11 gap-1 rounded-md px-2 py-1.5 text-sm hover:bg-muted focus-visible:outline-2 focus-visible:outline-ring aria-[current=page]:bg-accent"
                    onClick={(event) => {
                      if (send.isPending) { event.preventDefault(); return; }
                      setHistoryOpen(false);
                      setOpenedArtifact(null);
                      send.reset();
                      cancel.reset();
                    }}>
                    <span className="truncate font-medium" title={saved.title}>{saved.title}</span>
                    <ListDate value={saved.created_at} />
                  </Link>
                </li>)}
              </ul>}
              {history.hasNextPage && !detailDenied && <Button type="button" size="sm" variant="ghost"
                disabled={history.isFetchingNextPage} onClick={() => void history.fetchNextPage()}>Load more chats</Button>}
            </nav>
          </PopoverContent>
        </Popover>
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
        <Button type="button" variant="outline" size="sm" aria-label="New chat" title="New chat"
          className="max-sm:px-3 pointer-coarse:min-h-11" disabled={send.isPending} onClick={() => {
          selectChat(null);
          requestAnimationFrame(() => messageInput.current?.focus());
        }}><Plus aria-hidden="true" /><span className="hidden sm:inline">New chat</span></Button>
      </div>
    </header>

    <div ref={threadLog} aria-label="Chat messages" role="region" tabIndex={chat?.turns.length ? 0 : undefined}
      className="min-h-0 flex-1 overflow-y-auto overscroll-contain px-1 py-5 focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-ring sm:px-2"
      onScroll={() => {
        const log = threadLog.current;
        if (log) follow.current = log.scrollHeight - log.scrollTop - log.clientHeight < 72;
      }}>
      {invalidChat || invalidFinding ? <Empty title={invalidFinding ? "Finding link is invalid" : "Chat link is invalid"}>Choose a saved chat or start a new chat.</Empty>
        : detail.error ? <div className="space-y-3">
          <ErrorNotice error={detail.error} title="Could not load this chat" />
          <Button type="button" variant="outline" size="sm" disabled={detail.isFetching} onClick={() => void detail.refetch()}>Retry chat</Button>
        </div> : selectedUnavailable ? <div aria-label="Loading chat" className="mx-auto max-w-[46rem] space-y-3 py-2">
          <Skeleton className="ml-auto h-9 w-5/12 rounded-xl" />
          <Skeleton className="h-3 w-3/4 rounded-sm" />
          <Skeleton className="h-3 w-2/3 rounded-sm" />
        </div> : chat?.turns.length ? <div className="mx-auto max-w-[46rem]">
          <h2 className="sr-only">Messages</h2>
          {chat.turns.map((turn) => <Turn key={turn.id} repositoryId={repositoryId} repositoryName={repository?.full_name}
            locationState={repository ? location.state : undefined} turn={turn}
            progress={turn.id === streamingId ? live?.progress : undefined}
            interactive={turn.id === lastTurn?.id && !activeTurn} busy={cannotEdit} questionLimit={questionLimit}
            openArtifact={openArtifact} reply={(message, output) => sendMessage(message, output, null, true)}
            retry={() => reuseQuestion(turn.question, turn.output, turn.finding ?? null)} />)}
        </div> : <div className="mx-auto flex min-h-full max-w-[36rem] flex-col justify-center py-1 sm:py-4">
          <h2 className="text-2xl font-semibold tracking-tight sm:text-3xl">{linkedFinding ? "Ask about this finding" : "Explore this repository"}</h2>
          <p className="mt-2 text-sm leading-relaxed text-muted-foreground">{linkedFinding
            ? "Ask about the saved evidence at the commit where the finding was recorded."
            : "Ask about the code, review and scan findings, or a feature you want to build."}</p>
          {!linkedFinding && <div className="mt-4 grid gap-x-5 sm:mt-5 sm:grid-cols-2">
            {prompts.map(({ label, question, output, icon: Icon }) => <Button key={label} type="button" variant="ghost"
              className="min-h-10 justify-start gap-2 rounded-none border-b px-0 text-left text-sm hover:bg-transparent hover:text-primary pointer-coarse:min-h-11"
              disabled={cannotEdit} onClick={() => reuseQuestion(question, output)}>
              <Icon aria-hidden="true" className="text-muted-foreground" />{label}
            </Button>)}
          </div>}
        </div>}
    </div>

    <form className="mx-auto grid w-full max-w-[46rem] shrink-0 gap-2 bg-background pt-1 pb-[env(safe-area-inset-bottom)]" onSubmit={submit}>
      {needsConnection && <p className="text-sm text-muted-foreground">
        Select a shared AI connection for this repository to send a message.
        {admin && <> <Link className="font-medium underline underline-offset-4" to={"/repositories/" + repositoryId + "/settings?tab=chat"}>Chat settings</Link></>}
      </p>}
      <ErrorNotice error={send.error} title="Could not send message" />
      <ErrorNotice error={cancel.error} title="Could not cancel the answer" />
      <div className="rounded-xl border bg-card p-2 shadow-xs focus-within:border-ring sm:rounded-2xl sm:p-2.5">
        {attachedFinding && <div className="px-1.5 pt-0.5">
          <FindingContext finding={attachedFinding} {...findingMetadata}
            remove={send.isPending ? undefined : () => {
              if (!linkedFinding) editDraft(draft.question, draft.output, null);
              else selectChat(null);
            }} />
        </div>}
        <label className="sr-only" htmlFor={scope + "-message"}>Message</label>
        <Textarea id={scope + "-message"} ref={messageInput} className="min-h-11 max-h-32 resize-none border-0 bg-transparent px-2 py-2 leading-relaxed shadow-none focus-visible:ring-0 dark:bg-transparent [field-sizing:content]"
          rows={1} placeholder="Ask about this repository…" value={draft.question} maxLength={questionLimit} disabled={cannotEdit}
          onChange={(event) => editDraft(event.currentTarget.value, draft.output)}
          onKeyDown={(event) => {
            if (event.key === "Enter" && (event.metaKey || event.ctrlKey) && !event.nativeEvent.isComposing) {
              event.preventDefault();
              sendMessage(draft.question, draft.output);
            }
          }} />
        <div className="flex min-h-9 items-center justify-between gap-2 px-1">
          <OutputPicker value={draft.output} disabled={cannotEdit} onChange={(output) => editDraft(draft.question, output)} />
          <div className="ml-auto flex items-center gap-2">
            {activeTurn && <Button type="button" size="icon" variant="outline" className="rounded-full pointer-coarse:size-11"
              aria-label="Cancel answer" title="Cancel answer" disabled={cancel.isPending} onClick={cancelTurn}>
              <Square aria-hidden="true" className="size-3 fill-current" />
            </Button>}
            <Button type="submit" size="icon" aria-label="Send" title="Send" className="rounded-full pointer-coarse:size-11"
              disabled={cannotEdit || !draft.question.trim() || Boolean(activeTurn)}>
              <ArrowUp aria-hidden="true" />
            </Button>
          </div>
        </div>
      </div>
      <p role="status" aria-live="polite" className="sr-only">{status}</p>
    </form>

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
