import { useCallback, useEffect, useId, useRef, useState, type ReactNode } from "react";
import { useMutation, useQuery, useQueryClient, type QueryClient } from "@tanstack/react-query";
import { ListChecks, MoreHorizontal, Plus, Sparkles, X } from "lucide-react";
import { Link, useLocation, useSearchParams } from "react-router-dom";
import { toast } from "sonner";
import { api, type Repository, type Schema } from "../api";
import { INBOX_QUERY_MAX_LENGTH, INBOX_SEARCH_DEBOUNCE_MS } from "../lib/inbox-filters";
import { normalizeOrdering } from "../lib/ordering";
import { Empty, ErrorNotice, Field, ListDate, PageTitle } from "./common";
import { FilterBar } from "./filter-bar";
import { Badge } from "./ui/badge";
import { Button } from "./ui/button";
import { Combobox, ComboboxInput, ComboboxItem, ComboboxList } from "./ui/combobox";
import { Dialog, DialogClose, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "./ui/dialog";
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuSeparator, DropdownMenuTrigger } from "./ui/dropdown-menu";
import { Input } from "./ui/input";
import { Popover, PopoverAnchor, PopoverContent } from "./ui/popover";
import { Switch } from "./ui/switch";
import { Textarea } from "./ui/textarea";
import { listPanel } from "./page-header";

type RuleDraft = Schema["ReviewRule"] & { glob: string; active: boolean };
type Rule = Schema["StoredReviewRule"] & RuleDraft;
const ruleOrderings = { created_at: "Created", updated_at: "Updated", name: "Name" };
const targetLimit = 20;
const noRules: Schema["StoredReviewRule"][] = [];

function normalizeRules(rules: Schema["StoredReviewRule"][] = []): Rule[] {
  return rules.map(({ glob = "", active = true, ...rule }) => ({ ...rule, glob, active }));
}

function editableRule({ rule_id: _ruleId, created_at: _created, updated_at: _updated, ...rule }: Rule): RuleDraft {
  return rule;
}

function ruleGlobs(rule: RuleDraft) {
  return rule.glob ? [rule.glob, ...(rule.globs ?? [])] : rule.globs ?? [];
}

function TargetList({ values, kind, disabled, onRemove }: {
  values: string[]; kind: "file" | "glob"; disabled: boolean; onRemove: (index: number) => void;
}) {
  if (!values.length) return null;
  return <ul aria-label={kind === "file" ? "Selected files" : "Selected globs"} className="flex flex-wrap gap-2">
    {values.map((value, i) => <li key={`${i}:${value}`} className="min-w-0 max-w-full">
      <Badge variant="secondary" className="h-auto max-w-full gap-1 whitespace-normal py-0.5 pr-0.5">
        <code className="min-w-0 break-all">{value}</code>
        <Button type="button" variant="ghost" size="icon-xs" disabled={disabled} aria-label={`Remove ${kind} ${value}`} tooltip="Remove"
          onClick={() => onRemove(i)}><X aria-hidden="true" /></Button>
      </Badge>
    </li>)}
  </ul>;
}

function RuleFileInput({ id, repository, value, selected, disabled, onChange, onAdd }: {
  id: string; repository: Repository; value: string; selected: string[]; disabled: boolean;
  onChange: (value: string) => void; onAdd: (path: string) => void;
}) {
  const input = useRef<HTMLInputElement>(null);
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const typedPath = value.trim();
  const canSuggest = !!repository.code_graph_enabled && open && !disabled;
  const term = value ? query : "";
  useEffect(() => {
    if (!canSuggest || !value) return;
    const timer = setTimeout(() => setQuery(value), INBOX_SEARCH_DEBOUNCE_MS);
    return () => clearTimeout(timer);
  }, [canSuggest, value]);
  const suggestions = useQuery({
    queryKey: ["review-rule-file-paths", repository.id, repository.settings.exclusions, repository.code_graph_limits, term],
    queryFn: ({ signal }) => api<string[]>(`/repositories/${repository.id}/review-rules/files?q=${encodeURIComponent(term)}`,
      "GET", undefined, undefined, signal),
    enabled: canSuggest && term === value,
    staleTime: 0,
    retry: false,
  });
  const paths = canSuggest && term === value && !suggestions.error && !suggestions.isFetching
    ? (suggestions.data ?? []).filter((path) => !selected.includes(path)) : [];
  function add(path: string) {
    onAdd(path);
    input.current?.focus();
    setOpen(false);
  }
  return <Combobox inline items={paths} filter={null} inputValue={value} value={null} disabled={disabled}
    open={open && !disabled} onOpenChange={setOpen} onInputValueChange={(next, event) => {
      if (event.reason === "input-change") {
        onChange(next);
        setOpen(true);
      }
    }} onValueChange={(path) => { if (path) add(path); }}>
    <Popover open={paths.length > 0} onOpenChange={setOpen}>
      <div className="flex items-start gap-2">
        <PopoverAnchor asChild>
          <div className="min-w-0 flex-1">
            <ComboboxInput ref={input} id={id} placeholder="src/auth/session.py" showTrigger={false} disabled={disabled}
              aria-expanded={paths.length > 0} maxLength={2000} className="w-full"
              onFocus={() => setOpen(true)} onClick={() => setOpen(true)} onBlur={() => { if (!paths.length) setOpen(false); }}
              onKeyDown={(event) => {
                if (event.key === "Enter" && value && !event.currentTarget.getAttribute("aria-activedescendant")) {
                  event.preventDefault();
                  if (typedPath) add(typedPath);
                }
              }} />
          </div>
        </PopoverAnchor>
        <Button type="button" variant="outline" disabled={disabled || !typedPath} onClick={() => add(typedPath)}>Add file</Button>
      </div>
      <PopoverContent role="presentation" align="start" sideOffset={6} collisionPadding={16}
        className="w-(--radix-popover-trigger-width) max-w-[calc(100vw-2rem)] p-0"
        onOpenAutoFocus={(event) => event.preventDefault()}
        onCloseAutoFocus={(event) => event.preventDefault()}
        onInteractOutside={(event) => { if (event.target === input.current) event.preventDefault(); }}>
        <ComboboxList className="max-h-36" aria-label="Indexed files">
          {(path: string) => <ComboboxItem key={path} value={path} className="min-h-9 break-all"><code>{path}</code></ComboboxItem>}
        </ComboboxList>
      </PopoverContent>
    </Popover>
  </Combobox>;
}

export async function storeRepositoryRules(cache: QueryClient, repositoryId: number, next: Schema["StoredReviewRule"][]) {
  await cache.cancelQueries({ queryKey: ["/repositories"], exact: true });
  cache.setQueryData<Repository[]>(["/repositories"], (repositories) => repositories?.map((row) =>
    row.id === repositoryId ? { ...row, review_rules: next } : row));
}

export const ruleSuggestionState = { ruleSuggestion: true } as const;

export function RepositoryReviewRules({ repository }: { repository: Repository }) {
  const cache = useQueryClient();
  const owner = repository.full_name.split("/")[0];
  const count = repository.organization_rule_count ?? 0;
  return <ReviewRulesEditor scope="repository" repository={repository} rules={repository.review_rules ?? noRules}
    endpoint={`/repositories/${repository.id}/review-rules`}
    onSaved={(next) => storeRepositoryRules(cache, repository.id, next)}
    actions={repository.chat_settings?.enabled !== false && <Button asChild variant="outline">
      <Link to={`/repositories/${repository.id}/chat`} state={ruleSuggestionState}><Sparkles aria-hidden="true" /> Suggest rules</Link>
    </Button>}
    notice={count > 0 && <p className="mt-4 text-xs leading-relaxed text-muted-foreground">
      {count === 1 ? "1 active organization rule also applies" : `${count} active organization rules also apply`} before these rules.{" "}
      <Link className="underline underline-offset-2 hover:text-foreground" to={`/organizations/${encodeURIComponent(owner)}/custom-rules`}>Manage organization rules</Link>
    </p>} />;
}

export function ReviewRulesEditor({ scope, rules: savedRules, endpoint, repository, onSaved, notice, actions }: {
  scope: "repository" | "organization"; rules: Schema["StoredReviewRule"][]; endpoint: string;
  repository?: Repository; onSaved: (rules: Rule[]) => Promise<void> | void; notice?: ReactNode; actions?: ReactNode;
}) {
  const id = useId();
  const { state } = useLocation();
  const [params, setParams] = useSearchParams();
  const searchInput = useRef<HTMLInputElement>(null);
  const [searchResetKey, setSearchResetKey] = useState(0);
  const save = useMutation({
    mutationFn: async (body: Schema["ReviewRulesUpdate"]) => normalizeRules(await api<Schema["StoredReviewRule"][]>(endpoint, "PUT", body)),
    onSuccess: onSaved,
  });
  const [rules, setRules] = useState(() => normalizeRules(savedRules));
  const [editor, setEditor] = useState<{ index: number | null; draft: RuleDraft } | null>(null);
  const [fileInput, setFileInput] = useState("");
  const [globInput, setGlobInput] = useState("");
  const [deleting, setDeleting] = useState<number | null>(null);
  const [saveError, setSaveError] = useState<unknown>();
  const addButton = useRef<HTMLButtonElement>(null);
  const returnFocus = useRef<HTMLButtonElement>(null);
  const editing = editor?.index != null;
  const canSubmit = editor && (editing || rules.length < 50) && editor.draft.name.trim() && editor.draft.instructions.trim();
  const files = editor?.draft.files ?? [];
  const globs = editor ? ruleGlobs(editor.draft) : [];
  const query = (params.get("q") ?? "").trim().slice(0, INBOX_QUERY_MAX_LENGTH);
  const needle = query.toLowerCase();
  const statuses = [...new Set(params.getAll("status").filter((value) => value === "active" || value === "inactive"))];
  const requestedOrdering = params.get("ordering");
  const ordering = normalizeOrdering(requestedOrdering === "-position" ? "-created_at" : requestedOrdering, ruleOrderings, "created_at");
  const matches = rules.map((rule, index) => ({ rule, index })).filter(({ rule }) =>
    [rule.name, rule.instructions, ...(rule.files ?? []), ...ruleGlobs(rule)].some((value) => value.toLowerCase().includes(needle)));
  const activeCount = matches.filter(({ rule }) => rule.active).length;
  const rows = matches.filter(({ rule }) => !statuses.length || statuses.includes(rule.active ? "active" : "inactive"));
  if (ordering === "name" || ordering === "-name") {
    const direction = ordering === "name" ? 1 : -1;
    rows.sort((a, b) => direction * a.rule.name.localeCompare(b.rule.name, undefined, { sensitivity: "base" }));
  } else if (ordering === "updated_at" || ordering === "-updated_at") {
    const direction = ordering === "updated_at" ? 1 : -1;
    rows.sort((a, b) => {
      // Server dates use UTC. Compare full precision, including updates within one millisecond.
      const left = a.rule.updated_at?.replace(/Z$/, "");
      const right = b.rule.updated_at?.replace(/Z$/, "");
      if (!left || !right) return Number(!left) - Number(!right);
      return left === right ? 0 : direction * (left < right ? -1 : 1);
    });
  } else if (ordering === "-created_at") rows.reverse();

  useEffect(() => {
    if (save.isPending || editing || deleting !== null) return;
    setRules(normalizeRules(savedRules));
  }, [deleting, editing, savedRules, save.isPending]);

  const search = useCallback((value: string) => {
    const next = new URLSearchParams(params);
    if (value.trim()) next.set("q", value.trim()); else next.delete("q");
    setParams(next, { replace: true, state });
  }, [params, setParams, state]);

  function clearFilters() {
    const next = new URLSearchParams(params);
    next.delete("q");
    next.delete("status");
    setParams(next, { state });
    setSearchResetKey((current) => current + 1);
    searchInput.current?.focus();
  }

  async function persistRules(change: Schema["ReviewRulesUpdate"]["change"], message: string, onSaved?: () => void) {
    setSaveError(undefined);
    try {
      setRules(await save.mutateAsync({ change, expected_rules: rules }));
      onSaved?.();
      toast.success(message);
    } catch (error) {
      setSaveError(error);
    }
  }

  function openEditor(index: number | null) {
    setSaveError(undefined);
    setFileInput("");
    setGlobInput("");
    setEditor({ index, draft: index === null ? { name: "", instructions: "", glob: "", active: true } : editableRule(rules[index]) });
  }

  function changeDraft(changes: Partial<RuleDraft>) {
    setEditor((current) => current && { ...current, draft: { ...current.draft, ...changes } });
    setSaveError(undefined);
  }

  function addFile(path: string) {
    if (path && !files.includes(path) && files.length < targetLimit) changeDraft({ files: [...files, path] });
    setFileInput("");
  }

  function addGlob() {
    const pattern = globInput.trim();
    if (pattern && !globs.includes(pattern) && globs.length < targetLimit) {
      changeDraft({ globs: [...(editor?.draft.globs ?? []), pattern] });
    }
    setGlobInput("");
  }

  function saveRule() {
    if (!editor || !canSubmit || save.isPending) return;
    const { index, draft } = editor;
    const change = index === null ? { operation: "add", rule: draft } as const : { operation: "edit", index, rule: draft } as const;
    void persistRules(change, index === null ? "Rule added." : "Rule saved.", () => setEditor(null));
  }

  function deleteRule(index: number) {
    void persistRules({ operation: "delete", index }, "Rule deleted.", () => {
      returnFocus.current = null;
      setDeleting(null);
    });
  }

  function restoreFocus(event: Event) {
    event.preventDefault();
    const trigger = returnFocus.current;
    if (trigger?.isConnected && !trigger.disabled) trigger.focus();
    else addButton.current?.focus();
  }

  return <section aria-labelledby={`${id}-heading`} className="min-w-0">
    <PageTitle title="Custom rules" headingProps={{ id: `${id}-heading` }} actions={<>
      {actions}
      <Button ref={addButton} type="button" aria-haspopup="dialog" disabled={save.isPending || rules.length >= 50}
        onClick={(event) => {
          returnFocus.current = event.currentTarget;
          openEditor(null);
        }}>
        <Plus aria-hidden="true" /> Add rule
      </Button>
    </>}>
      {scope === "organization"
        ? "Give Mortis instructions for matching files in every repository of this organization. Repository rules apply after these."
        : "Give Mortis instructions for matching files in pull request reviews."}
    </PageTitle>
    <Dialog open={editor !== null} onOpenChange={(open) => {
      if (!open && !save.isPending) {
        setSaveError(undefined);
        setEditor(null);
      }
    }}>
      <DialogContent className="max-h-[90dvh] overflow-y-auto" showCloseButton={!save.isPending} onCloseAutoFocus={restoreFocus}>
        <DialogHeader>
          <DialogTitle>{editing ? "Edit rule" : "Add rule"}</DialogTitle>
          <DialogDescription>{repository
            ? "The rule applies when any file or glob matches. Leave both lists empty to apply it to all files."
            : "The rule applies when any glob matches. Leave the list empty to apply it to all files."}</DialogDescription>
        </DialogHeader>
        {editor && <form className="space-y-4" onSubmit={(event) => {
          event.preventDefault();
          saveRule();
        }}>
          <Field label="Name">{(id) => <Input id={id} required maxLength={150} value={editor.draft.name}
            disabled={save.isPending} onChange={(event) => changeDraft({ name: event.target.value })} />}</Field>
          <Field label="Instructions">{(id) => <Textarea id={id} required rows={4} maxLength={4000} value={editor.draft.instructions}
            disabled={save.isPending} onChange={(event) => changeDraft({ instructions: event.target.value })} />}</Field>
          {repository && <Field label="Files" hint={files.length >= targetLimit ? "You can add up to 20 files."
            : repository.code_graph_enabled ? "Exact paths. Suggestions come from the last indexed default branch." : "Enter an exact path relative to the repository root."}>
            {(id) => <>
              <RuleFileInput id={id} repository={repository} value={fileInput} selected={files}
                disabled={save.isPending || files.length >= targetLimit} onChange={setFileInput} onAdd={addFile} />
              <TargetList values={files} kind="file" disabled={save.isPending}
                onRemove={(index) => changeDraft({ files: files.filter((_, i) => i !== index) })} />
            </>}
          </Field>}
          <Field label="Glob patterns" hint={globs.length >= targetLimit ? "You can add up to 20 glob patterns."
            : "Match groups of files with wildcards such as ** and *."}>
            {(id) => <>
              <div className="flex items-start gap-2">
                <Input id={id} maxLength={500} placeholder="tests/auth/**/*.py" value={globInput}
                  disabled={save.isPending || globs.length >= targetLimit} onChange={(event) => setGlobInput(event.target.value)}
                  onKeyDown={(event) => {
                    if (event.key === "Enter" && globInput.trim()) {
                      event.preventDefault();
                      addGlob();
                    }
                  }} />
                <Button type="button" variant="outline" disabled={save.isPending || globs.length >= targetLimit || !globInput.trim()}
                  onClick={addGlob}>Add glob</Button>
              </div>
              <TargetList values={globs} kind="glob" disabled={save.isPending} onRemove={(index) => {
                if (editor.draft.glob && index === 0) changeDraft({ glob: "" });
                else changeDraft({ globs: editor.draft.globs?.filter((_, i) => i !== index - Number(!!editor.draft.glob)) });
              }} />
            </>}
          </Field>
          <ErrorNotice error={saveError} />
          <DialogFooter className="border-t pt-4">
            <DialogClose asChild><Button type="button" variant="outline" disabled={save.isPending}>Cancel</Button></DialogClose>
            <Button type="submit" disabled={save.isPending || !canSubmit}>
              {save.isPending ? "Saving…" : editing ? "Save" : "Add rule"}
            </Button>
          </DialogFooter>
        </form>}
      </DialogContent>
    </Dialog>

    <div className="mb-6">
      <FilterBar query={query} searchResetKey={searchResetKey} searchInputRef={searchInput}
        searchLabel="Search custom rules" searchPlaceholder="Search rules…" onSearch={search}
        filters={[{ key: "status", label: "Status", values: statuses, choices: [
          { value: "active", name: "Active", count: activeCount },
          { value: "inactive", name: "Inactive", count: matches.length - activeCount },
        ] }]}
        onChange={(_, values) => {
          const next = new URLSearchParams(params);
          next.delete("status");
          values.forEach((value) => next.append("status", value));
          setParams(next, { state });
        }}
        ordering={{ value: ordering, defaultValue: "created_at", options: ruleOrderings, onChange: (value) => {
          const next = new URLSearchParams(params);
          if (value === "created_at") next.delete("ordering"); else next.set("ordering", value);
          setParams(next, { state });
        } }}>
        <span role="status" className="sr-only">{rows.length} of {rules.length} rules</span>
      </FilterBar>
    </div>
    {!!saveError && !editor && deleting === null && <div className="mb-4"><ErrorNotice error={saveError} /></div>}
    {rows.length > 0 ? <div className={`${listPanel} settings-container`}>
      <div aria-hidden="true" className="settings-record settings-rule-row settings-list-heading border-b bg-muted/30 px-4 py-3 text-xs font-medium text-muted-foreground md:px-5">
        <span>Rule</span><span>Targets</span><span>Created</span><span>Updated</span><span>Status</span><span />
      </div>
      <ul aria-label={scope === "organization" ? "Organization review rules" : "Repository review rules"} className="divide-y">
        {rows.map(({ rule, index }) => {
          const name = rule.name.trim() || "Untitled rule";
          const targets = [rule.files?.length && "Files", ruleGlobs(rule).length && "Globs"].filter(Boolean).join(" · ");
          return <li key={index} className="settings-record settings-rule-row cursor-pointer px-4 py-4 text-sm transition-colors hover:bg-muted/50 md:px-5 md:py-3"
            onClick={(event) => {
              // The switch and the menu keep their own action; a click anywhere else in the row edits the rule.
              if (save.isPending || (event.target as Element).closest("button, a, input, [role=menu]")) return;
              returnFocus.current = event.currentTarget.querySelector("h2 button");
              openEditor(index);
            }}>
            <div className="settings-identity flex min-w-0 items-center gap-3">
              <ListChecks aria-hidden="true" className="size-4 shrink-0 text-primary" />
              <div className="min-w-0 flex-1">
                <h2 className="truncate font-medium" title={name}>
                  <button type="button" className="inline rounded-sm text-left disabled:cursor-default" disabled={save.isPending}
                    onClick={(event) => { returnFocus.current = event.currentTarget; openEditor(index); }}>{name}</button>
                </h2>
                <p className="mt-2 truncate text-xs text-muted-foreground">{rule.instructions}</p>
              </div>
            </div>
            <div className="text-xs text-muted-foreground">
              <span className="settings-cell-label mb-1">Targets</span>
              <span>{targets || "All files"}</span>
            </div>
            {([["Created", rule.created_at], ["Updated", rule.updated_at]] as const).map(([label, timestamp]) => (
              <div key={label} className="text-xs text-muted-foreground">
                <span className="settings-cell-label mb-1">{label}</span>
                {timestamp ? <ListDate value={timestamp} /> : <>
                  <span aria-hidden="true">—</span><span className="sr-only">No date recorded</span>
                </>}
              </div>
            ))}
            <div className="text-xs text-muted-foreground">
              <span className="settings-cell-label mb-1">Status</span>
              <Switch aria-label={`Active rule ${name}`} checked={rule.active} disabled={save.isPending}
                onCheckedChange={(active) => void persistRules(
                  { operation: "edit", index, rule: { ...editableRule(rule), active } },
                  active ? "Rule activated." : "Rule deactivated.",
                )} />
            </div>
            <div className="settings-actions flex items-center justify-end">
              <DropdownMenu>
                <DropdownMenuTrigger asChild>
                  <Button type="button" variant="ghost" size="icon" className="size-11 text-muted-foreground sm:size-8"
                    disabled={save.isPending} aria-label={`Actions for ${name}`} tooltip="Actions"
                    onPointerDown={(event) => { returnFocus.current = event.currentTarget; }}
                    onFocus={(event) => { returnFocus.current = event.currentTarget; }}>
                    <MoreHorizontal aria-hidden="true" className="size-4" />
                  </Button>
                </DropdownMenuTrigger>
                <DropdownMenuContent align="end" className="[&_[role=menuitem]]:min-h-11 sm:[&_[role=menuitem]]:min-h-8"
                  onCloseAutoFocus={(event) => { if (editor || deleting !== null) event.preventDefault(); }}>
                  <DropdownMenuItem onSelect={() => openEditor(index)}>Edit</DropdownMenuItem>
                  <DropdownMenuSeparator />
                  <DropdownMenuItem variant="destructive" onSelect={() => {
                    setSaveError(undefined);
                    setDeleting(index);
                  }}>Delete</DropdownMenuItem>
                </DropdownMenuContent>
              </DropdownMenu>
            </div>
          </li>;
        })}
      </ul>
    </div> : rules.length > 0 ? <Empty title="No matching rules">
      Try a different search or status filter.
      <div><Button variant="outline" className="mt-4" onClick={clearFilters}>Clear filters</Button></div>
    </Empty> : <Empty title="No custom rules yet">Add a rule to apply review instructions to all files or paths.</Empty>}

    {notice}
    {repository?.settings.rules && Object.keys(repository.settings.rules).length > 0 &&
      <p className="mt-4 text-xs leading-relaxed text-muted-foreground">Legacy repository rules still apply.</p>}

    <Dialog open={deleting !== null} onOpenChange={(open) => {
      if (!open && !save.isPending) {
        setSaveError(undefined);
        setDeleting(null);
      }
    }}>
      <DialogContent showCloseButton={!save.isPending} onCloseAutoFocus={restoreFocus}>
        <DialogHeader>
          <DialogTitle>Delete rule?</DialogTitle>
          <DialogDescription className="break-words">
            Delete {deleting !== null ? rules[deleting]?.name.trim() || "this rule" : "this rule"} from this {scope}?
          </DialogDescription>
        </DialogHeader>
        <ErrorNotice error={saveError} />
        <DialogFooter>
          <DialogClose asChild><Button type="button" variant="outline" disabled={save.isPending}>Cancel</Button></DialogClose>
          <Button type="button" variant="destructive" disabled={save.isPending} onClick={() => {
            if (deleting !== null) deleteRule(deleting);
          }}>{save.isPending ? "Deleting…" : "Delete rule"}</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>

  </section>;
}
