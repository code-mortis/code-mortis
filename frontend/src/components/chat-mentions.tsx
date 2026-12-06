import { useQuery } from "@tanstack/react-query";
import { FileText, GitPullRequest } from "lucide-react";
import { useEffect, useId, useState, type KeyboardEvent, type RefObject, type SyntheticEvent } from "react";
import { api, type Schema } from "../api";

type Token = { start: number; end: number; query: string };
type Mention = { key: string; kind: "file" | "pull"; label: string; text: string };

const maxItems = 8;
// An @ at the start or after whitespace, then the text up to the caret.
const tokenPattern = /(?:^|\s)@([^\s@`]{1,512})$/;

function findMentionToken(value: string, caret: number): Token | null {
  const match = tokenPattern.exec(value.slice(0, caret));
  return match ? { start: caret - match[1].length - 1, end: caret, query: match[1] } : null;
}

/** Suggests files (commitSha undefined: new chat on the graph default revision; null: revision unknown, no files) and open pull requests after an @ in the chat composer. */
export function useChatMentions({ repositoryId, commitSha, headSha, value, limit, input }: {
  repositoryId: string; commitSha?: string | null; headSha?: string; value: string; limit?: number;
  input: RefObject<HTMLTextAreaElement | null>;
}) {
  const listId = useId();
  const [token, setToken] = useState<Token | null>(null);
  const [active, setActive] = useState(0);
  const [search, setSearch] = useState("");
  // A token is current only while the text still holds it, so a draft switch closes the list.
  const current = token && value.slice(token.start, token.end) === "@" + token.query ? token : null;
  const query = current?.query ?? "";
  useEffect(() => {
    const timer = setTimeout(() => setSearch(query), 200);
    return () => clearTimeout(timer);
  }, [query]);

  // A new pull request chat pins the pull request head; search it first, and the default graph when that head has no index.
  const headPath = commitSha === undefined && headSha && search
    ? "/repositories/" + repositoryId + "/code-graph/files?" + new URLSearchParams({ commit_sha: headSha, query: search }) : "";
  const head = useQuery({
    queryKey: [headPath], queryFn: ({ signal }) => api<Schema["RepositoryGraphFiles"]>(headPath, "GET", undefined, undefined, signal),
    enabled: Boolean(current && headPath), retry: false, staleTime: 60_000,
  });
  const useHead = Boolean(headPath) && !head.isError;
  // Other new chats pin the indexed default revision, so their files come from the current graph.
  const viewPath = "/repositories/" + repositoryId + "/code-graph/view";
  const view = useQuery({
    queryKey: [viewPath], queryFn: ({ signal }) => api<Schema["RepositoryGraphView"]>(viewPath, "GET", undefined, undefined, signal),
    enabled: Boolean(current) && commitSha === undefined && !useHead, retry: false, staleTime: 60_000,
  });
  const graphCommit = view.data && (view.data.status === "ready" || view.data.status === "partial") ? view.data.commit_sha : null;
  // null means a saved chat whose revision is not loaded yet.
  const commit = commitSha === undefined ? (useHead ? null : graphCommit) : commitSha;
  const filesPath = commit && search ? "/repositories/" + repositoryId + "/code-graph/files?" + new URLSearchParams({ commit_sha: commit, query: search }) : "";
  const files = useQuery({
    queryKey: [filesPath], queryFn: ({ signal }) => api<Schema["RepositoryGraphFiles"]>(filesPath, "GET", undefined, undefined, signal),
    enabled: Boolean(current && filesPath), retry: false, staleTime: 60_000,
  });
  // The open pull request list is paginated, so the typed text searches on the server, like the scope picker.
  const pullsPath = "/pulls?" + new URLSearchParams({ repo: repositoryId, state: "open", ...(search ? { q: search } : {}) });
  const pulls = useQuery({
    queryKey: [pullsPath], queryFn: () => api<Schema["InboxOut"]>(pullsPath), enabled: Boolean(current), retry: false, staleTime: 60_000,
  });

  const lower = query.toLowerCase();
  // "@#12" names pull request 12, as the server search already accepts.
  const number = query.replace(/^#/, "");
  // Errors leave a source empty; mentions are optional help, not a required step.
  const fileItems: Mention[] = (search !== query ? [] : useHead ? head.data?.files ?? [] : files.error ? [] : files.data?.files ?? [])
    .filter((file) => file.kind === "file")
    .map((file) => ({ key: "file:" + file.path, kind: "file", label: file.path, text: "`" + file.path + "`" }));
  const pullItems: Mention[] = (pulls.error ? [] : pulls.data?.groups.flatMap((group) => group.items) ?? [])
    .filter((pull) => String(pull.number).startsWith(number) || pull.title.toLowerCase().includes(lower))
    .map((pull) => ({ key: "pull:" + pull.id, kind: "pull", label: "#" + pull.number + " " + pull.title, text: "PR #" + pull.number }));
  const fits = (item: Mention) => !current || limit === undefined || value.length - query.length - 1 + item.text.length + 1 <= limit;
  const items = (/^\d+$/.test(number) ? [...pullItems, ...fileItems] : [...fileItems, ...pullItems]).filter(fits).slice(0, maxItems);
  const open = Boolean(current) && items.length > 0;
  const highlighted = Math.min(active, items.length - 1);

  function track(event: SyntheticEvent<HTMLTextAreaElement>) {
    const field = event.currentTarget;
    const next = field.readOnly || field.selectionStart !== field.selectionEnd ? null : findMentionToken(field.value, field.selectionStart);
    if (next?.start !== token?.start || next?.query !== token?.query) setActive(0);
    setToken(next);
  }

  function choose(item: Mention) {
    const field = input.current;
    if (!current || !field) return;
    // insertText goes through the normal change handler, keeps undo history, and leaves the caret after the mention.
    field.setSelectionRange(current.start, current.end);
    document.execCommand("insertText", false, item.text + (value.startsWith(" ", current.end) ? "" : " "));
    setToken(null);
  }

  /** Returns true when the key belonged to the open list. */
  function keyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (!open || event.nativeEvent.isComposing) return false;
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      setActive((highlighted + (event.key === "ArrowDown" ? 1 : items.length - 1)) % items.length);
    } else if ((event.key === "Enter" || event.key === "Tab") && !event.shiftKey && !event.altKey && !event.metaKey && !event.ctrlKey) {
      choose(items[highlighted]);
    } else if (event.key === "Escape") {
      setToken(null);
      event.stopPropagation();
    } else return false;
    event.preventDefault();
    return true;
  }

  const optionId = (index: number) => listId + "-option-" + index;
  // The field keeps its textbox role so the composer stays the same control for assistive technology and tests.
  const inputProps = {
    "aria-autocomplete": "list" as const, "aria-expanded": open, "aria-controls": open ? listId : undefined,
    "aria-activedescendant": open ? optionId(highlighted) : undefined,
    onSelect: track, onBlur: () => setToken(null),
  };
  // The ui Combobox owns its own input; mentions live inside the composer textarea, so this list keeps the caret there.
  const list = open && <ul id={listId} role="listbox" aria-label="Mention suggestions"
    className="absolute inset-x-0 bottom-full z-50 mb-2 max-h-80 overflow-y-auto rounded-md bg-popover p-1 text-popover-foreground shadow-md ring-1 ring-foreground/10">
    {items.map((item, index) => {
      const Icon = item.kind === "file" ? FileText : GitPullRequest;
      return <li key={item.key} id={optionId(index)} role="option" aria-selected={index === highlighted}
        className={"flex min-h-8 cursor-default items-center gap-2 rounded-sm px-2 py-1.5 text-sm pointer-coarse:min-h-11 "
          + (index === highlighted ? "bg-accent text-accent-foreground" : "")}
        // Keep focus in the composer while a pointer chooses an option.
        onMouseDown={(event) => event.preventDefault()} onMouseEnter={() => setActive(index)} onClick={() => choose(item)}>
        <Icon aria-hidden="true" className="size-4 shrink-0 text-muted-foreground" />
        <span className={"truncate " + (item.kind === "file" ? "font-mono text-xs" : "")}>{item.label}</span>
      </li>;
    })}
  </ul>;
  return { inputProps, keyDown, list };
}
