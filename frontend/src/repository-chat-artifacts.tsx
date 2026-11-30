import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { ArrowRight, ChartNoAxesColumn, FileText, Workflow } from "lucide-react";
import { useState } from "react";
import { Link, useParams } from "react-router-dom";
import { api, type ApiError, type Schema } from "./api";
import { Empty, ErrorNotice, ListDate } from "./components/common";
import { ChatArtifact } from "./components/repository-chat-artifact";
import { Button } from "./components/ui/button";
import { Combobox, ComboboxCollection, ComboboxContent, ComboboxGroup, ComboboxItem, ComboboxList, ComboboxTrigger } from "./components/ui/combobox";
import { Sheet, SheetContent, SheetDescription, SheetHeader, SheetTitle } from "./components/ui/sheet";
import { Skeleton } from "./components/ui/skeleton";
import { useWorkspaceNavigation } from "./hooks/use-workspace-navigation";
import { ChatDisabled } from "./repository-chat";

type Item = Schema["ChatArtifactSummary"];
type Kind = Item["kind"];

const kinds: { value: Kind | ""; label: string }[] = [
  { value: "", label: "All kinds" }, { value: "plan", label: "Plans" }, { value: "file", label: "Files" },
  { value: "chart", label: "Charts" }, { value: "diagram", label: "Diagrams" },
];
const kindLabel = { plan: "Plan", file: "File", chart: "Chart", diagram: "Diagram" } as const;
const kindIcon = { plan: FileText, file: FileText, chart: ChartNoAxesColumn, diagram: Workflow } as const;

export default function RepositoryChatArtifacts({ admin }: { admin: boolean }) {
  const { repositoryId } = useParams();
  const { repository } = useWorkspaceNavigation();
  if (!repositoryId || !/^[1-9][0-9]*$/.test(repositoryId)) {
    return <Empty title="Repository unavailable">Choose a repository from the navigation.</Empty>;
  }
  if (repository?.chat_settings?.enabled === false) return <ChatDisabled repositoryId={repositoryId} admin={admin} />;
  return <ArtifactList key={repositoryId} repositoryId={repositoryId} />;
}

function ArtifactList({ repositoryId }: { repositoryId: string }) {
  const [kind, setKind] = useState<Kind | "">("");
  const [opened, setOpened] = useState<Item | null>(null);
  const base = "/repositories/" + repositoryId;
  const list = useInfiniteQuery<Schema["ChatArtifactPage"], ApiError>({
    queryKey: ["repository-chat-artifacts", repositoryId, kind],
    queryFn: ({ pageParam, signal }) => {
      const query = new URLSearchParams();
      if (pageParam) query.set("offset", String(pageParam));
      if (kind) query.set("kind", kind);
      return api(base + "/chat-artifacts" + (query.size ? "?" + query : ""), "GET", undefined, undefined, signal);
    },
    initialPageParam: 0,
    getNextPageParam: (page) => page.next_offset ?? undefined,
    retry: false,
    gcTime: 0,
  });
  const detail = useQuery<Schema["ChatDetail"], ApiError>({
    queryKey: ["repository-chat-artifact", repositoryId, opened?.chat_id],
    queryFn: ({ signal }) => api(base + "/chats/" + opened!.chat_id, "GET", undefined, undefined, signal),
    enabled: Boolean(opened),
    retry: false,
    gcTime: 0,
  });
  const items = list.data?.pages.flatMap((page) => page.items) ?? [];
  const artifact = opened && detail.data?.turns.find((turn) => turn.id === opened.turn_id)?.answer?.artifacts[opened.index];

  return <section className="mx-auto w-full max-w-[52rem]">
    <div className="mb-4 flex flex-wrap items-end justify-between gap-3">
      <div>
        <h1 className="text-xl font-semibold tracking-tight">Chat artifacts</h1>
        <p className="mt-1 text-sm text-muted-foreground">Plans, files, charts, and diagrams saved in your chats for this repository.</p>
      </div>
      <KindPicker value={kind} onChange={setKind} />
    </div>
    <ErrorNotice error={list.error} title="Could not load artifacts" />
    {list.isPending ? <div aria-label="Loading artifacts" className="space-y-2">
      {[0, 1, 2].map((row) => <Skeleton key={row} className="h-14 rounded-lg" />)}
    </div> : !list.error && items.length === 0 && !list.hasNextPage ? <Empty title="No artifacts yet">
      Ask the chat for a plan, file, chart, or diagram. <Link className="underline" to={base + "/chat"}>Open repository chat</Link>
    </Empty> : <ul aria-label="Artifacts" className="divide-y rounded-lg border">
      {items.map((item) => {
        const Icon = kindIcon[item.kind];
        return <li key={item.turn_id + "-" + item.index} className="flex flex-wrap items-center gap-x-3 gap-y-1 px-3 py-2.5">
          <Icon aria-hidden="true" className="size-4 shrink-0 text-primary" />
          <div className="min-w-0 flex-1">
            <p className="wrap-anywhere text-sm font-medium">{item.name}</p>
            <p className="wrap-anywhere text-xs text-muted-foreground">
              {kindLabel[item.kind]} · {item.chat_title}{item.pull_number != null ? " · PR #" + item.pull_number : item.branch ? " · " + item.branch : ""} · <code title={item.commit_sha}>{item.commit_sha.slice(0, 7)}</code> · <ListDate value={item.created_at} />
            </p>
          </div>
          <div className="flex shrink-0 gap-1">
            <Button type="button" variant="outline" size="sm" className="pointer-coarse:min-h-11" aria-label={"Open " + item.name}
              onClick={() => setOpened(item)}>Open</Button>
            <Button asChild variant="ghost" size="sm" className="pointer-coarse:min-h-11">
              <Link to={{ pathname: base + "/chat", search: "?" + new URLSearchParams({ chat: item.chat_id }), hash: "chat-turn-" + item.turn_id }}
                aria-label={"Go to chat for " + item.name}>Go to chat<ArrowRight aria-hidden="true" /></Link>
            </Button>
          </div>
        </li>;
      })}
    </ul>}
    {list.hasNextPage && <Button type="button" variant="ghost" size="sm" className="mt-2" disabled={list.isFetchingNextPage}
      onClick={() => void list.fetchNextPage()}>Load more artifacts</Button>}
    <Sheet open={Boolean(opened)} onOpenChange={(open) => { if (!open) setOpened(null); }}>
      <SheetContent className="w-full max-w-[min(100%,53rem)] gap-0 sm:max-w-[53rem] [&>button]:z-20">
        <SheetHeader className="sr-only">
          <SheetTitle>{opened?.name ?? "Artifact"}</SheetTitle>
          <SheetDescription>Saved repository chat artifact</SheetDescription>
        </SheetHeader>
        <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain">
          {detail.isPending ? <div aria-label="Loading artifact" className="space-y-3 p-6"><Skeleton className="h-6 w-1/2" /><Skeleton className="h-40" /></div>
            : artifact ? <div className="pt-1"><ChatArtifact artifact={artifact} /></div>
              : <div className="p-6"><ErrorNotice error={detail.error ?? "This artifact is no longer available."} title="Could not open the artifact" /></div>}
        </div>
      </SheetContent>
    </Sheet>
  </section>;
}

function KindPicker({ value, onChange }: { value: Kind | ""; onChange: (value: Kind | "") => void }) {
  const selected = kinds.find((item) => item.value === value) ?? kinds[0];
  return <Combobox items={kinds} value={selected} itemToStringLabel={(item: (typeof kinds)[number]) => item.label}
    isItemEqualToValue={(item, current) => item.value === current.value}
    onValueChange={(item: (typeof kinds)[number] | null) => { if (item) onChange(item.value); }}>
    <ComboboxTrigger render={<Button type="button" variant="outline" size="sm" />} aria-label={`Kind: ${selected.label}`}
      className="h-9 gap-1.5 px-3 pointer-coarse:h-11">
      {selected.label}
    </ComboboxTrigger>
    <ComboboxContent align="end" aria-label="Kind" className="w-40 min-w-0">
      <ComboboxList>
        <ComboboxGroup items={kinds}>
          <ComboboxCollection>
            {(item: (typeof kinds)[number]) => <ComboboxItem key={item.value} value={item} className="min-h-8 pointer-coarse:min-h-11">
              {item.label}
            </ComboboxItem>}
          </ComboboxCollection>
        </ComboboxGroup>
      </ComboboxList>
    </ComboboxContent>
  </Combobox>;
}
