import { nativeSelect } from "./lib/utils";
import { useEffect, useId, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { useQuery } from "@tanstack/react-query";
import { Link, useParams, useSearchParams } from "react-router-dom";
import { ArrowLeft, ArrowUpRight, FileCode2, Folder, GitBranch, Network, Search, Settings2, SlidersHorizontal, Sparkles, Unplug } from "lucide-react";
import { api, type ApiError, type Schema } from "./api";
import { Code, Empty, ErrorNotice, FeatureOff, Loading, PageTitle } from "./components/common";
import { RepositoryGraphCanvas, type GraphDirection, type GraphNode, type GraphView } from "./components/repository-graph-canvas";
import { breadcrumbActionsId } from "./components/app-breadcrumb";
import { SearchSelect } from "./components/search-select";
import { Button } from "./components/ui/button";
import { Combobox, ComboboxContent, ComboboxEmpty, ComboboxInput, ComboboxItem, ComboboxList } from "./components/ui/combobox";
import { InputGroupAddon } from "./components/ui/input-group";
import { Popover, PopoverContent, PopoverTrigger } from "./components/ui/popover";

type Filters = { folder: string; language: string; direction: GraphDirection; hideUnlinked: boolean };
type FilterOption = { value: string; label: string };
type FilterOptions = { folders: FilterOption[]; languages: FilterOption[] };
const defaultFilters: Filters = { folder: "", language: "", direction: "both", hideUnlinked: false };
const languageLabels: Record<string, string> = {
  bash: "Bash", c: "C", cpp: "C++", c_sharp: "C#", go: "Go", java: "Java", javascript: "JavaScript",
  php: "PHP", python: "Python", ruby: "Ruby", rust: "Rust", tsx: "TSX", typescript: "TypeScript",
};

function useGraphRead<T>(scope: string, path: string | null) {
  return useQuery<T, ApiError>({
    queryKey: ["repository-code-graph", scope, path],
    queryFn: ({ signal }) => api<T>(path!, "GET", undefined, undefined, signal),
    enabled: path !== null,
    gcTime: 0,
    staleTime: 0,
    retry: false,
  });
}

const needsRefresh = (error: ApiError | null) => !!error && [401, 403, 404, 409].includes(error.status);
const filename = (path: string) => path.split("/").at(-1) || path;

const graphFeatures = [
  { label: "Map imports across the repository", icon: Network },
  { label: "Trace the dependencies of a file", icon: FileCode2 },
  { label: "Give chat code structure for answers", icon: Sparkles },
];

function CodeGraphHeader({ actions }: { actions: ReactNode }) {
  const [slot, setSlot] = useState<HTMLElement | null>(null);
  useLayoutEffect(() => setSlot(document.getElementById(breadcrumbActionsId)), []);
  return <>
    <h1 id="repository-code-graph-title" className="sr-only">Code graph</h1>
    {slot && createPortal(actions, slot)}
  </>;
}

export default function RepositoryCodeGraph({ admin }: { admin: boolean }) {
  const { repositoryId } = useParams<{ repositoryId: string }>();
  const [params] = useSearchParams();
  const revision = params.get("commit_sha");
  const validRevision = revision === null || /^[a-f0-9]{40}$/.test(revision);
  const base = `/repositories/${repositoryId}/code-graph`;
  const scope = useId();
  const overview = useGraphRead<GraphView>(scope, !validRevision ? null
    : revision ? `${base}/view?${new URLSearchParams({ commit_sha: revision })}` : `${base}/view`);
  const [attempt, setAttempt] = useState(0);
  const snapshot = !overview.error && (!revision || overview.data?.commit_sha === revision) ? overview.data : undefined;
  const settings = admin && repositoryId ? <Button asChild variant="ghost" size="icon" className="pointer-coarse:size-11" tooltip="Code graph settings">
    <Link to={`/repositories/${repositoryId}/settings?tab=code-graph`} aria-label="Code graph settings"><Settings2 aria-hidden="true" /></Link>
  </Button> : null;
  function refresh() {
    setAttempt((previous) => previous + 1);
    void overview.refetch();
  }
  return <section aria-labelledby="repository-code-graph-title">
    {snapshot?.commit_sha && snapshot.snapshot_id && (snapshot.status === "ready" || snapshot.status === "partial")
      ? <GraphWorkspace key={`${repositoryId}:${snapshot.snapshot_id}:${attempt}`} base={base} scope={scope} snapshot={snapshot} commit={snapshot.commit_sha} refresh={refresh} settings={settings} />
      : snapshot?.status === "disabled" ? <>
        <h1 id="repository-code-graph-title" className="sr-only">Code graph</h1>
        <FeatureOff id="repository-code-graph-off" name="Code graph" icon={Unplug} title="Code graph is off" features={graphFeatures}
          description={admin ? "Turn on code graph to index this repository and explore its imports."
            : "An administrator has turned off code graph for this repository."}
          settings={admin ? { label: "Open code graph settings", to: `/repositories/${repositoryId}/settings?tab=code-graph` } : undefined} />
      </>
      : <>
        {/* No actions while loading: the graph may be off or add Filters, so the icons would change after the load. */}
        <CodeGraphHeader actions={overview.isPending ? null : settings} />
        {!validRevision ? <Empty title="Graph link has an invalid revision">
          <Button asChild variant="outline"><Link to={base}>Open current graph</Link></Button>
        </Empty> : overview.error ? <div className="space-y-3"><ErrorNotice error={overview.error} /><Button onClick={refresh} variant="outline">Refresh graph</Button></div>
          : overview.isPending ? <Loading />
            : <div><Empty title="Code graph index unavailable">
              <p>{revision ? "The selected revision is unavailable in the code graph." : "Wait for a usable default branch index, then refresh."}</p>
              <Button variant="outline" className="mt-3" onClick={refresh} disabled={overview.isFetching}>Refresh graph</Button>
            </Empty></div>}
      </>}
  </section>;
}

export function RepositoryGraphFile() {
  const { repositoryId } = useParams<{ repositoryId: string }>();
  const [params] = useSearchParams();
  const path = params.get("path");
  const commit = params.get("commit_sha");
  const offset = params.get("start_byte") ?? "0";
  const startByte = Number(offset);
  const validRepository = !!repositoryId && /^[1-9][0-9]*$/.test(repositoryId);
  const validOffset = /^[0-9]{1,7}$/.test(offset) && startByte <= 4 * 1024 * 1024;
  const valid = !!(validRepository && path && commit && /^[a-f0-9]{40}$/.test(commit) && validOffset);
  return <>
    <PageTitle title={valid ? filename(path) : "Indexed file"}
      titleMeta={valid && <code className="text-xs text-muted-foreground" title={commit}>{commit.slice(0, 7)}</code>}
      actions={<Button asChild variant="outline" size="sm">
        <Link to={validRepository ? "/repositories/" + repositoryId + "/code-graph" : "/repositories"}>
          <ArrowLeft aria-hidden="true" />{validRepository ? "Repository graph" : "Repositories"}
        </Link>
      </Button>}>
      {valid && <p className="wrap-anywhere">{path}</p>}
    </PageTitle>
    {valid
      ? <RepositoryGraphSource key={JSON.stringify([repositoryId, commit, path, startByte])} repositoryId={repositoryId} commit={commit} path={path} initialStart={startByte} />
      : <Empty title={validOffset ? "File link is incomplete" : "File link has an invalid offset"}>Choose an indexed file from the repository graph.</Empty>}
  </>;
}

export function RepositoryGraphSource({ repositoryId, commit, path, initialStart }: {
  repositoryId: string;
  commit: string;
  path: string;
  initialStart: number;
}) {
  const scope = useId();
  const [page, setPage] = useState({ starts: [initialStart], index: 0 });
  const start = page.starts[page.index];
  const params = new URLSearchParams({ commit_sha: commit, path, start_byte: String(start) });
  const query = useGraphRead<Schema["GraphRead"]>(scope, "/repositories/" + repositoryId + "/code-graph/source?" + params);
  const data = query.data;
  const source = data && String(data.repository_id) === repositoryId && data.commit_sha === commit && data.snapshot_id
    && (data.status === "ready" || data.status === "partial") && (data.source_state === "available" || data.source_state === "partial")
    ? data.items.find((item) => item.kind === "source" && item.path === path && item.start_byte === start) : undefined;
  const loading = query.isFetching || query.isPending;
  const retryable = query.error && [0, 408, 429, 500, 502, 503, 504].includes(query.error.status);
  const cursor = data?.next_cursor;
  const next = !loading && !query.error && source?.kind === "source" && cursor?.offset === 0
    && cursor.start_byte === source.end_byte && source.end_byte > start ? cursor.start_byte : null;

  return <>
    {loading ? <p role="status" className="text-sm text-muted-foreground">Loading source…</p>
      : query.error ? <div className="space-y-3">
        <ErrorNotice error={query.error} />
        {retryable && <Button size="sm" variant="outline" onClick={() => void query.refetch()}>Retry source</Button>}
      </div>
        : source?.kind !== "source" ? <Empty title="Source unavailable">This file could not be read from the requested index.</Empty>
          : source.text ? <Code path={path} startLine={source.start_line} label="Indexed source">{source.text}</Code>
            : <Empty title="Empty file">This file has no content.</Empty>}
    {(page.starts[0] !== 0 || page.starts.length > 1 || next !== null) && <nav aria-label="Source pages" className="mt-4 flex flex-wrap gap-2">
      {page.starts[0] !== 0 && <Button size="sm" variant="outline"
        onClick={() => setPage({ starts: [0], index: 0 })}>First page</Button>}
      <Button size="sm" variant="outline" aria-disabled={page.index === 0} className="aria-disabled:opacity-50"
        onClick={() => { if (page.index > 0) setPage({ ...page, index: page.index - 1 }); }}>Previous page</Button>
      <Button size="sm" variant="outline" aria-disabled={next === null} className="aria-disabled:opacity-50"
        onClick={() => { if (next !== null) setPage({ starts: [...page.starts.slice(0, page.index + 1), next], index: page.index + 1 }); }}>Next page</Button>
    </nav>}
  </>;
}

function GraphWorkspace({ base, scope, snapshot, commit, refresh, settings }: {
  base: string; scope: string; snapshot: GraphView; commit: string; refresh: () => void; settings: ReactNode;
}) {
  const [locationParams, setLocationParams] = useSearchParams();
  const focusPath = locationParams.get("focus") || null;
  const depth = locationParams.get("depth") === "2" ? 2 : 1;
  const direction = locationParams.get("direction");
  const filters: Filters = {
    folder: locationParams.get("folder") ?? "",
    language: locationParams.get("language") ?? "",
    direction: direction === "incoming" || direction === "outgoing" ? direction : "both",
    hideUnlinked: locationParams.get("hide_unlinked") === "true",
  };
  const [search, setSearch] = useState("");
  const [query, setQuery] = useState("");
  const [zoomControls, setZoomControls] = useState<HTMLDivElement | null>(null);
  const searchInput = useRef<HTMLInputElement>(null);
  const dock = useRef<HTMLDivElement>(null);
  const canvasView = useRef<{ graph: GraphView; key: string; focus: string | null }>(null);
  const filterOptions = useMemo<FilterOptions>(() => {
    const folders = new Set<string>();
    const languages = new Set<string>();
    for (const { path, kind, language } of snapshot.nodes) {
      if (language) languages.add(language);
      if (kind === "folder") folders.add(path);
      for (let slash = path.indexOf("/"); slash !== -1; slash = path.indexOf("/", slash + 1)) {
        folders.add(path.slice(0, slash));
      }
    }
    return {
      folders: [{ value: "", label: "All folders" }, ...Array.from(folders).sort().map((path) => ({ value: path, label: path }))],
      languages: Array.from(languages, (value) => ({ value, label: languageLabels[value] ?? value }))
        .sort((a, b) => a.label.localeCompare(b.label)),
    };
  }, [snapshot.nodes]);
  useEffect(() => {
    const timeout = setTimeout(() => setQuery(search.trim()), 200);
    return () => clearTimeout(timeout);
  }, [search]);

  const hasFilters = !!(filters.folder || filters.language || filters.hideUnlinked);
  const params = new URLSearchParams({ commit_sha: commit });
  if (filters.folder) params.set("folder", filters.folder);
  if (filters.language) params.set("language", filters.language);
  if (filters.direction !== "both" && focusPath) params.set("direction", filters.direction);
  if (filters.hideUnlinked) params.set("hide_unlinked", "true");
  if (focusPath) {
    params.set("focus", focusPath);
    params.set("depth", String(depth));
  }
  const scopedView = hasFilters || !!focusPath;
  const view = useGraphRead<GraphView>(scope, scopedView ? `${base}/view?${params}` : null);
  const searchMatches = useGraphRead<Schema["RepositoryGraphFiles"]>(scope, query && query === search.trim()
    ? `${base}/files?${new URLSearchParams({ commit_sha: commit, query })}`
    : null);
  const accessError = [view.error, searchMatches.error].find(needsRefresh);
  const graph = scopedView ? view.error ? undefined : view.data : snapshot;
  const focus = focusPath ? (graph ?? snapshot).nodes.find((node) => node.kind === "file" && node.path === focusPath) : undefined;
  const revisionChanged = graph && (graph.commit_sha !== commit || graph.snapshot_id !== snapshot.snapshot_id);
  const found = searchMatches.error ? [] : searchMatches.data?.files ?? [];
  const filesByPath = new Map(found.map((node) => [node.path, node]));
  const graphVisible = !!graph?.nodes.length && !view.error && !(view.isFetching && scopedView);
  if (graphVisible && graph) canvasView.current = {
    graph, key: focusPath ? `file:${focusPath}:${depth}` : `folder:${filters.folder}`, focus: focusPath,
  };

  function changeView(values: Record<string, string | null>) {
    const next = new URLSearchParams(locationParams);
    for (const [key, value] of Object.entries(values)) {
      if (value) next.set(key, value); else next.delete(key);
    }
    if (next.toString() !== locationParams.toString()) setLocationParams(next);
  }

  function setFilters(next: Filters) {
    changeView({ folder: next.folder, language: next.language,
      direction: next.direction === "both" ? null : next.direction, hide_unlinked: next.hideUnlinked ? "true" : null });
  }

  function selectNode(node: GraphNode) {
    if (node.kind === "folder") changeView({ folder: node.path, focus: null, depth: null });
    else changeView({ focus: node.path, depth: null });
    setSearch("");
    setQuery("");
  }

  function leaveFocus() {
    if (focusPath) changeView({ focus: null, depth: null });
    else changeView({ folder: null });
    searchInput.current?.focus();
  }

  if (accessError || revisionChanged) return <>
    <CodeGraphHeader actions={settings} />
    <div className="space-y-3">
      {accessError ? <ErrorNotice error={accessError} /> : <Empty title="Indexed revision changed">Refresh to open the current index.</Empty>}
      <Button variant="outline" onClick={refresh}>Refresh graph</Button>
    </div>
  </>;

  const notice = [
    snapshot.status === "partial" && "Some imports could not be resolved.",
    snapshot.observed_sha && snapshot.observed_sha !== commit && "The default branch has changed since this index was created.",
    graph?.mode === "folders" && "Folders summarize the index. Select a folder or search for a file.",
    graph?.truncated && "This view is limited. Narrow the graph or search for a file.",
  ].filter(Boolean).join(" ");
  const focusBar = (focusPath || filters.folder) ? <div data-replaces-breadcrumb className="mr-1 flex min-w-0 items-center gap-1 border-r pr-1 sm:pr-2">
    <Button type="button" variant="ghost" size="icon" aria-label="Repository graph" tooltip="Repository graph" className="pointer-coarse:size-11" onClick={leaveFocus}>
      <ArrowLeft aria-hidden="true" />
    </Button>
    {focus ? <Link relative="path" to={"../code/file?" + new URLSearchParams({ path: focus.path, commit_sha: commit })}
      className="group flex h-9 min-w-0 items-center gap-2 rounded-md px-2 text-xs max-sm:size-9 max-sm:justify-center max-sm:px-0 pointer-coarse:max-sm:size-11 text-muted-foreground transition-colors hover:bg-muted focus-visible:outline-2 focus-visible:outline-ring"
      aria-label={"Open " + focus.path} title={focus.path}>
      <FileCode2 aria-hidden="true" className="size-4 shrink-0 text-primary" />
      <span className="truncate text-sm font-medium text-foreground max-sm:sr-only sm:max-w-48">{filename(focus.path)}</span>
      <span className="hidden shrink-0 md:inline">{focus.outgoing} imports · {focus.incoming} imported by</span>
      <ArrowUpRight aria-hidden="true" className="hidden size-3.5 shrink-0 opacity-0 transition-opacity group-hover:opacity-100 group-focus-visible:opacity-100 sm:block" />
    </Link> : <span className="flex h-9 min-w-0 items-center gap-2 px-2">
      <Folder aria-hidden="true" className="size-4 shrink-0 text-primary" />
      <span className="max-w-28 truncate text-sm font-medium sm:max-w-48">{filters.folder}</span>
    </span>}
    {focusPath && <div role="group" aria-label="Connection depth" className="flex shrink-0 items-center gap-0.5 rounded-full bg-muted p-0.5">
      {([1, 2] as const).map((value) => <button key={value} type="button" aria-pressed={depth === value}
        className="inline-flex h-7 items-center rounded-full px-2.5 text-xs whitespace-nowrap text-muted-foreground transition-colors hover:text-foreground focus-visible:outline-2 focus-visible:outline-ring aria-pressed:bg-background aria-pressed:font-medium aria-pressed:text-foreground aria-pressed:shadow-xs pointer-coarse:h-10"
        aria-label={`${value} ${value === 1 ? "hop" : "hops"}`}
        onClick={() => changeView({ depth: value === 2 ? "2" : null })}>{value}<span className="max-sm:hidden">&nbsp;{value === 1 ? "hop" : "hops"}</span></button>)}
    </div>}
  </div> : null;
  // Chips follow the repository chat composer pickers.
  const chip = "inline-flex h-8 shrink-0 items-center gap-1.5 rounded-full px-2.5 text-xs text-muted-foreground pointer-coarse:h-11";
  return <>
    <CodeGraphHeader actions={<>{focusBar}{settings}<GraphFilters filters={filters} options={filterOptions} focused={!!focusPath} onChange={setFilters} /></>} />
    <div data-slot="code-graph-surface" className="relative isolate -mt-2 -mb-6 ml-[calc((100%-100cqw)/2)] w-[100cqw] h-[max(26rem,calc(100dvh-12.25rem))] min-w-0 lg:-mb-8 lg:h-[max(26rem,calc(100dvh-7.75rem))]">
      {canvasView.current && <div className={`absolute inset-0 ${graphVisible ? "" : "invisible pointer-events-none"}`}>
        <RepositoryGraphCanvas
          graph={canvasView.current.graph} viewKey={canvasView.current.key}
          focus={canvasView.current.focus} direction={canvasView.current.focus ? "both" : filters.direction}
          controls={graphVisible ? zoomControls : null} onSelect={selectNode}
        />
      </div>}
      {!graphVisible && <div className="absolute inset-x-0 top-0 bottom-36 flex items-center justify-center p-6 [&>*]:max-w-md [&>*]:border-0 [&>*]:bg-transparent">
        {view.error ? <ErrorNotice error={view.error} />
          : graph?.status === "unavailable" || graph?.status === "disabled" ? <Empty title="Graph unavailable"><Button variant="outline" onClick={refresh}>Refresh graph</Button></Empty>
            : !graph || view.isFetching && scopedView ? <p role="status" className="text-sm text-muted-foreground">Loading graph…</p>
              : focusPath ? <Empty title="File not in the index">This file is unavailable in the current index.</Empty>
                : <Empty title="No matching files"><Button variant="outline" onClick={() => setFilters(defaultFilters)}>Clear filters</Button></Empty>}
      </div>}
      {notice && <p className="pointer-events-none absolute top-0 left-0 z-10 max-w-sm text-xs text-pretty text-muted-foreground">{notice}</p>}
      <footer className="pointer-events-none absolute inset-x-0 bottom-0 z-10 pb-[max(1rem,env(safe-area-inset-bottom))]">
        <div className="pointer-events-auto mx-auto grid w-full max-w-[46rem] gap-2">
          {/* Opaque mix of the chat composer tone, so graph lines never show through. */}
          <div ref={dock} className="relative rounded-3xl bg-[color-mix(in_oklab,var(--muted)_70%,var(--background))] p-2.5 transition-shadow focus-within:ring-2 focus-within:ring-primary/35 dark:bg-[color-mix(in_oklab,var(--muted)_50%,var(--background))]">
            <Combobox items={found.map((node) => node.path)} value={null} inputValue={search} filter={null} autoHighlight
              onInputValueChange={(value, event) => { if (event.reason === "input-change") setSearch(value); }}
              onValueChange={(path) => { const node = path ? filesByPath.get(path) : undefined; if (node) selectNode(node); }}>
              <ComboboxInput ref={searchInput} aria-label="Find a file" placeholder="Find a file…" maxLength={512}
                className="h-11 w-full border-0 bg-transparent text-[0.9375rem] max-sm:pr-40 shadow-none has-[[data-slot=input-group-control]:focus-visible]:ring-0 dark:bg-transparent" showTrigger={false}>
                <InputGroupAddon align="inline-start"><Search aria-hidden="true" className="text-primary" /></InputGroupAddon>
              </ComboboxInput>
              {/* Opens above the whole dock at its width, like a command palette. */}
              <ComboboxContent anchor={dock} side="top" sideOffset={8} className="rounded-2xl p-1.5">
                <ComboboxEmpty className="px-3 py-2 text-sm text-muted-foreground">
                  {searchMatches.error ? "Search unavailable. Try a new search." : searchMatches.isFetching || search.trim() !== query ? "Searching files…" : search ? "No matching indexed files." : "Search by filename or path."}
                </ComboboxEmpty>
                <ComboboxList>
                  {(path: string) => <ComboboxItem key={path} value={path} className="group/file min-h-11 gap-2.5 rounded-xl px-2.5 wrap-anywhere data-highlighted:bg-primary/10 data-highlighted:text-foreground">
                    <FileCode2 aria-hidden="true" className="text-muted-foreground group-data-highlighted/file:text-primary" />
                    <span className="min-w-0"><span className="block font-medium">{filename(path)}</span><span className="block text-xs text-muted-foreground">{path}</span></span>
                  </ComboboxItem>}
                </ComboboxList>
                {searchMatches.data?.truncated && <p className="px-3 py-2 text-xs text-muted-foreground">Refine your search to see more matches.</p>}
              </ComboboxContent>
            </Combobox>
            <div className="flex min-h-9 flex-wrap items-center gap-1 px-1">
              <span className={chip} title={commit}>
                <GitBranch className="size-3.5 shrink-0 text-primary" aria-hidden="true" />
                {snapshot.branch && <span className="max-w-24 truncate sm:max-w-40">{snapshot.branch}</span>}
                <code>{commit.slice(0, 7)}</code>
              </span>
              {/* On phones the counts sit at the end of the search row so the controls keep one line. */}
              <span className="ml-auto px-1.5 text-xs tabular-nums text-muted-foreground max-sm:pointer-events-none max-sm:absolute max-sm:top-2.5 max-sm:right-4 max-sm:flex max-sm:h-11 max-sm:items-center" aria-live="polite">
                {graph ? `${graph.total_files} files · ${graph.total_links} resolved imports` : "Loading graph…"}
              </span>
              {/* Fit sits where the chat composer keeps Send, as the one primary action. */}
              <div ref={setZoomControls} className="max-sm:ml-auto [&>div]:bg-transparent [&>div]:px-0 [&_button]:rounded-full [&_button:last-child]:ml-1 [&_button:last-child]:bg-primary [&_button:last-child]:text-primary-foreground [&_button:last-child:hover]:bg-primary/90" />
            </div>
          </div>
        </div>
      </footer>
    </div>
  </>;
}

type GraphFilterProps = {
  filters: Filters; options: FilterOptions; focused: boolean; onChange: (filters: Filters) => void;
};

function GraphFilters(props: GraphFilterProps) {
  return <Popover>
    <PopoverTrigger asChild><Button type="button" variant="ghost" size="icon" aria-label="Filters" tooltip="Filters" className="pointer-coarse:size-11"><SlidersHorizontal aria-hidden="true" /></Button></PopoverTrigger>
    <PopoverContent aria-label="Filters" align="end" collisionPadding={16} className="grid w-80 max-w-[calc(100vw-2rem)] gap-3">
      <h2 className="text-sm font-semibold">Filters</h2>
      <GraphFilterForm key={JSON.stringify(props.filters)} {...props} />
    </PopoverContent>
  </Popover>;
}

function GraphFilterForm({ filters, options, focused, onChange }: GraphFilterProps) {
  const folderId = useId();
  const directionId = useId();
  const directionHintId = directionId + "-hint";
  const [folderDraft, setFolderDraft] = useState<string | null>(null);
  return <form className="grid gap-3 text-sm" onSubmit={(event) => {
    event.preventDefault();
    const data = new FormData(event.currentTarget);
    onChange({
      folder: folderDraft ?? filters.folder,
      language: String(data.get("language") ?? filters.language),
      direction: (data.get("direction") as GraphDirection | null) ?? filters.direction,
      hideUnlinked: data.get("hideUnlinked") === "on",
    });
    setFolderDraft(null);
  }}>
    <div className="grid gap-1">
      <label htmlFor={folderId}>Folder</label>
      <SearchSelect id={folderId} options={options.folders} value={folderDraft ?? filters.folder} onChange={setFolderDraft} placeholder="All folders" />
    </div>
    <label className="grid gap-1">Language
      <select name="language" className={`${nativeSelect} px-2.5`} defaultValue={filters.language}>
        <option value="">All languages</option>
        {options.languages.map(({ value, label }) => <option key={value} value={value}>{label}</option>)}
      </select>
    </label>
    <div className="grid gap-1">
      <label htmlFor={directionId}>Import direction</label>
      <select id={directionId} name="direction" className={`${nativeSelect} px-2.5`} defaultValue={filters.direction}
        aria-describedby={focused ? undefined : directionHintId}>
        <option value="both">Both</option><option value="incoming">Incoming</option><option value="outgoing">Outgoing</option>
      </select>
      {!focused && <span id={directionHintId} className="text-xs text-muted-foreground">Applies when you highlight a file.</span>}
    </div>
    <label className="flex items-center gap-2"><input name="hideUnlinked" type="checkbox" className="size-4 accent-primary" defaultChecked={filters.hideUnlinked} />Hide unlinked files</label>
    <div className="flex flex-wrap gap-2"><Button size="sm" type="submit">Apply</Button><Button size="sm" type="button" variant="ghost"
      onClick={(event) => { event.currentTarget.closest("form")?.reset(); setFolderDraft(null); onChange(defaultFilters); }}>Clear filters</Button></div>
  </form>;
}
