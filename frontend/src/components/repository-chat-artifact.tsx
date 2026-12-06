import { useEffect, useId, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Code, fileLanguage } from "./code";
import { Check, ChartNoAxesColumn, Download, FileText, ListChecks, Pencil, Plus, Workflow } from "lucide-react";
import { toast } from "sonner";
import { api, ApiError, type Schema } from "../api";
import { useWorkspaceNavigation } from "../hooks/use-workspace-navigation";
import { layoutPullDiagram } from "../lib/pr-diagram-layout";
import { csvCell, downloadTextFile } from "../lib/text-download";
import { ErrorNotice, Markdown } from "./common";
import { storeRepositoryRules } from "./repository-review-rules";
import { Button } from "./ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "./ui/dialog";

// Proposed actions render as cards in the answer, never as saved artifacts.
export type Artifact = Exclude<Schema["ChatAnswer"]["artifacts"][number], { kind: "action" }>;

function slug(title: string, fallback: string) {
  return title.toLowerCase().replace(/[^a-z0-9]+/g, "-").slice(0, 72).replace(/^-|-$/g, "") || fallback;
}

function mermaidSource(artifact: Schema["ChatDiagram"]) {
  const nodes = artifact.nodes.map((label, index) => {
    const text = label.replace(/\s+/gu, " ").replace(/[^-\p{L}\p{N} ._:/]/gu, (char) => "#" + char.codePointAt(0) + ";");
    return '  n' + index + '["' + text + '"]';
  });
  const edges = new Set(artifact.edges.map(({ source, target }) => "  n" + source + " --> n" + target));
  return ["flowchart TD", ...nodes, ...edges, ""].join("\n");
}

/** The artifact as text: Mermaid for diagrams, CSV for charts and JSON for rules. */
export function artifactText(artifact: Artifact) {
  if (artifact.kind === "diagram") return mermaidSource(artifact);
  if (artifact.kind === "rules") {
    return JSON.stringify(artifact.changes?.length ? { rules: artifact.rules, changes: artifact.changes } : artifact.rules, null, 2) + "\n";
  }
  if (artifact.kind === "chart") {
    const rows = artifact.points.map(({ label, value }) => [label, value, artifact.unit].map(csvCell).join(","));
    return ["label,value,unit", ...rows, ""].join("\r\n");
  }
  return artifact.content;
}

function downloadArtifact(artifact: Artifact) {
  if (artifact.kind === "diagram") downloadTextFile(slug(artifact.title, "flowchart") + ".mmd", artifactText(artifact));
  else if (artifact.kind === "rules") downloadTextFile(slug(artifact.title, "review-rules") + ".json", artifactText(artifact));
  else if (artifact.kind === "chart") downloadTextFile(slug(artifact.title, "chart") + ".csv", "\uFEFF" + artifactText(artifact), "text/csv");
  else downloadTextFile(documentFilename(artifact.filename), artifact.content);
}

function documentFilename(filename: string) {
  // Keep generated markup, spreadsheets and executables inert when opened from the download folder.
  return /\.(?:md|txt|json|jsonl|ya?ml|toml|diff|patch)$/i.test(filename) ? filename : filename + ".txt";
}

export function ChartPreview({ chart }: { chart: Schema["ChatChart"] }) {
  const magnitude = Math.max(...chart.points.map(({ value }) => Math.abs(value))) || 1;
  const scaled = chart.points.map(({ value }) => value / magnitude);
  const min = Math.min(0, ...scaled), max = Math.max(0, ...scaled);
  const range = max - min || 1;
  const zero = -min / range * 100;
  return <table aria-label={chart.title + " bar chart"} className="w-full table-fixed text-sm">
    <colgroup><col className="w-[40%]" /><col className="w-[36%]" /><col className="w-[24%]" /></colgroup>
    <thead className="sr-only">
      <tr><th scope="col">Label</th><th scope="col">Bar</th><th scope="col">Value</th></tr>
    </thead>
    <tbody className="divide-y divide-border/60">
      {chart.points.map(({ label, value }, index) => {
        const end = (scaled[index] - min) / range * 100;
        return <tr key={index}>
          <th scope="row" className="wrap-anywhere py-2 pr-3 text-left font-medium">{label}</th>
          <td className="py-2">
            <div aria-hidden="true" className="relative h-4 rounded-sm bg-muted">
              <div className="absolute inset-y-0 rounded-sm bg-primary" style={{ left: Math.min(zero, end) + "%", width: Math.abs(end - zero) + "%" }} />
              {zero > 0 && zero < 100 && <span className="absolute inset-y-0 w-px bg-foreground/50" style={{ left: zero + "%" }} />}
            </div>
          </td>
          <td className="wrap-anywhere py-2 pl-2 text-right font-mono text-xs tabular-nums">{String(value)}</td>
        </tr>;
      })}
    </tbody>
  </table>;
}

function DiagramDescription({ diagram, hidden }: { diagram: Schema["ChatDiagram"]; hidden: boolean }) {
  const connected = new Set(diagram.edges.flatMap(({ source, target }) => [source, target]));
  return <ul aria-label="Flow steps" className={hidden ? "sr-only" : "list-disc space-y-1.5 pl-5 text-sm"}>
    {diagram.edges.map(({ source, target }, index) => <li key={index}>{diagram.nodes[source]} leads to {diagram.nodes[target]}</li>)}
    {diagram.nodes.map((label, index) => !connected.has(index) && <li key={"node-" + index}>{label}</li>)}
  </ul>;
}

export function DiagramPreview({ diagram }: { diagram: Schema["ChatDiagram"] }) {
  const arrow = "repository-chat-arrow-" + useId().replace(/[^a-zA-Z0-9_-]/g, "");
  const [layout, setLayout] = useState<Awaited<ReturnType<typeof layoutPullDiagram>>>();
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    let cancelled = false;
    setLayout(undefined);
    setFailed(false);
    void layoutPullDiagram({
      nodes: diagram.nodes.map((label, index) => ({ id: String(index), label, paths: [] })),
      edges: diagram.edges.map(({ source, target }) => ({ source: String(source), target: String(target) })),
    }).then((result) => { if (!cancelled) setLayout(result); }, () => { if (!cancelled) setFailed(true); });
    return () => { cancelled = true; };
  }, [diagram]);
  if (failed) return <div className="space-y-2">
    <p className="text-xs text-muted-foreground">The diagram preview is unavailable. You can still download the Mermaid file.</p>
    <DiagramDescription diagram={diagram} hidden={false} />
  </div>;
  if (!layout) return <p className="text-xs text-muted-foreground">Drawing flowchart…</p>;
  return <>
    <div aria-label={diagram.title + " diagram"} role="region" tabIndex={0}
      className="overflow-x-auto focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-ring">
      <div aria-hidden="true" className="relative mx-auto" style={{ width: layout.width, height: layout.height }}>
        <svg className="pointer-events-none absolute inset-0 size-full text-muted-foreground" viewBox={layout.viewBox}>
          <defs>
            <marker id={arrow} markerWidth={8} markerHeight={8} refX={6} refY={4} orient="auto">
              <path d="M0,0 L8,4 L0,8 Z" fill="currentColor" />
            </marker>
          </defs>
          {layout.edges.map((path, index) => <path key={index} d={path} fill="none" stroke="currentColor" strokeWidth={1.5} markerEnd={"url(#" + arrow + ")"} />)}
        </svg>
        {diagram.nodes.map((label, index) => {
          const box = layout.positions.get(String(index))!;
          return <div key={index} className="absolute grid place-items-center rounded-md border bg-card px-2 py-1 text-center text-xs font-medium"
            style={{ left: box.x, top: box.y, width: box.width, minHeight: box.height }}><span className="max-w-full wrap-anywhere">{label}</span></div>;
        })}
      </div>
    </div>
    <DiagramDescription diagram={diagram} hidden />
  </>;
}

export const chatArtifactIcon = { plan: FileText, file: FileText, chart: ChartNoAxesColumn, diagram: Workflow, rules: ListChecks } as const;

export function chatArtifactName(artifact: Artifact) {
  return "filename" in artifact ? artifact.filename : artifact.title;
}

type ProposedRule = Schema["ProposedRule"];

type RuleChange = Schema["ProposedRuleChange"];
type SavedRule = Schema["StoredReviewRule"];
type RuleInput = Schema["ReviewRule"];
type Planned = { key: string; label: string; change: Schema["ReviewRulesBatch"]["changes"][number] };

const ruleGlobList = (rule: { glob?: string; globs?: string[] }) => [...(rule.glob ? [rule.glob] : []), ...(rule.globs ?? [])];
const sameList = (left: string[], right: string[]) => left.length === right.length && left.every((value, i) => value === right[i]);

type RuleText = { name: string; instructions: string; glob?: string; globs?: string[]; files?: string[] };
const sameRule = (left: RuleText, right: RuleText) => left.name === right.name && left.instructions === right.instructions
  && sameList(ruleGlobList(left), ruleGlobList(right)) && sameList(left.files ?? [], right.files ?? []);

// A change applies only to its target rule while that rule still equals the server's copy from the chat turn.
function savedIndex(saved: SavedRule[], change: RuleChange) {
  const copy = change.saved;
  if (!copy) return -1;
  if (copy.rule_id) {
    const at = saved.findIndex((rule) => rule.rule_id === copy.rule_id);
    return at >= 0 && sameRule(saved[at], copy) ? at : -1;
  }
  // Answers saved before rule IDs match by content, and only when that content is unique.
  const matches = saved.flatMap((rule, index) => sameRule(rule, copy) ? [index] : []);
  return matches.length === 1 ? matches[0] : -1;
}

// A reopened answer: the target is gone after a delete, or equals the new rule after an edit.
function appliedEarlier(saved: SavedRule[], change: RuleChange) {
  const id = change.saved?.rule_id;
  if (!id) return false;
  const rule = saved.find((item) => item.rule_id === id);
  return change.operation === "delete" ? !rule : !!rule && !!change.rule && sameRule(rule, ruleInput(change.rule));
}

// The model often repeats its first pattern in the legacy glob field; save every pattern once, in globs.
function ruleInput(rule: RuleInput, active = true): RuleInput {
  return { name: rule.name, instructions: rule.instructions, glob: "", files: [...new Set(rule.files ?? [])],
    globs: [...new Set(ruleGlobList(rule))], active };
}

function Targets({ rule }: { rule: { glob?: string; globs?: string[]; files?: string[] } }) {
  const targets = [...ruleGlobList(rule), ...(rule.files ?? [])];
  return <p className="text-xs text-muted-foreground wrap-anywhere">
    {targets.length ? targets.map((target, i) => <code key={i} className="mr-2">{target}</code>) : "All reviewed files"}
  </p>;
}

function RuleSetPreview({ artifact, repositoryId, canAdd }: { artifact: Schema["ChatRuleSet"]; repositoryId?: number; canAdd: boolean }) {
  const cache = useQueryClient();
  const { repository } = useWorkspaceNavigation();
  const saved = repository?.id === repositoryId ? repository?.review_rules ?? [] : null;
  const changes = artifact.changes ?? [];
  const [done, setDone] = useState<Set<string>>(() => new Set());
  const [confirming, setConfirming] = useState<{ planned: Planned[]; expected: SavedRule[] } | null>(null);
  const apply = useMutation({
    // Indexes belong to the rule list they were computed from, so that list is the one the server must still hold.
    mutationFn: ({ planned, expected }: { planned: Planned[]; expected: SavedRule[] }) => api<SavedRule[]>(
      `/repositories/${repositoryId}/review-rules`, "PUT", { changes: planned.map(({ change }) => change), expected_rules: expected }),
    onSuccess: async (next, { planned }) => {
      await storeRepositoryRules(cache, repositoryId!, next);
      setDone((current) => new Set([...current, ...planned.map(({ key }) => key)]));
      setConfirming(null);
      toast.success(planned.length === 1 ? "Rule saved." : planned.length + " rule changes saved.");
    },
    // Rules changed elsewhere: close the confirmation and reload, so every button plans again from the current list.
    onError: (error) => {
      if (!(error instanceof ApiError && error.status === 409)) return;
      setConfirming(null);
      void cache.invalidateQueries({ queryKey: ["/repositories"], exact: true });
    },
  });
  const names = new Set((saved ?? []).map((rule) => rule.name.trim().toLowerCase()));
  const added = artifact.rules.map((rule, index) => done.has("add:" + index)
    || (saved ?? []).some((item) => sameRule(item, ruleInput(rule))));
  const addPlan = (rule: ProposedRule, index: number): Planned | null =>
    added[index] || names.has(rule.name.trim().toLowerCase()) ? null
      : { key: "add:" + index, label: "Add " + rule.name, change: { operation: "add", rule: ruleInput(rule) } };
  const applied = changes.map((change, index) => done.has("change:" + index) || (!!saved && appliedEarlier(saved, change)));
  const changePlan = (change: RuleChange, index: number): Planned | null => {
    const at = saved && !applied[index] ? savedIndex(saved, change) : -1;
    if (at < 0 || !saved) return null;
    return change.operation === "delete"
      ? { key: "change:" + index, label: "Delete " + saved[at].name, change: { operation: "delete", index: at } }
      : { key: "change:" + index, label: "Edit " + saved[at].name, change: { operation: "edit", index: at, rule: ruleInput(change.rule!, saved[at].active ?? true) } };
  };
  const adds = artifact.rules.map(addPlan);
  const edits = changes.map(changePlan);
  const stale = changes.some((_, index) => !applied[index] && !edits[index]);
  // Edits keep every index; deletes from the end keep the lower indexes valid; new rules go last.
  const all = [
    ...edits.filter((item): item is Planned => item?.change.operation === "edit"),
    ...edits.filter((item): item is Planned => item?.change.operation === "delete")
      .sort((a, b) => (b.change as { index: number }).index - (a.change as { index: number }).index),
    ...adds.filter((item): item is Planned => item !== null),
  ];
  const total = (saved?.length ?? 0) + all.filter(({ change }) => change.operation === "add").length
    - all.filter(({ change }) => change.operation === "delete").length;
  const actions = canAdd && saved;
  // Rule names sit under the "New rules" heading only when a changes section comes first.
  const RuleHeading = changes.length > 0 ? "h5" : "h4";
  return <div className="space-y-4">
    {!confirming && <ErrorNotice error={apply.error} />}
    {actions && all.length > 1 && <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border bg-muted/40 p-3">
      <p className="text-sm">{stale ? "Some saved rules changed after this answer. Ask the chat again to apply every change."
        : all.length + " changes are ready to apply."}</p>
      <Button type="button" size="sm" className="pointer-coarse:min-h-11" disabled={stale || apply.isPending || total > 50}
        onClick={() => setConfirming({ planned: all, expected: saved ?? [] })}><ListChecks aria-hidden="true" />Apply all</Button>
    </div>}
    {changes.length > 0 && <section aria-label="Changes to saved rules" className="space-y-3">
      <h4 className="text-xs font-semibold text-muted-foreground">Changes to saved rules</h4>
      <ol className="space-y-3">
        {changes.map((change, index) => {
          const plan = edits[index];
          const isApplied = applied[index];
          const current = change.saved;
          const verb = change.operation === "delete" ? "Delete" : "Edit";
          return <li key={index} className="space-y-2 rounded-lg border p-4">
            <div className="flex flex-wrap items-start justify-between gap-2">
              <h5 className="min-w-0 wrap-anywhere text-sm font-semibold">
                <span className={change.operation === "delete" ? "text-destructive" : "text-primary"}>{verb}</span> · {current?.name}
              </h5>
              {actions && <Button type="button" size="sm" variant={change.operation === "delete" ? "destructive" : "outline"}
                className="pointer-coarse:min-h-11" aria-label={(isApplied ? "Applied " : verb + " rule ") + (current?.name ?? "")}
                disabled={isApplied || !plan || apply.isPending}
                onClick={() => plan && setConfirming({ planned: [plan], expected: saved ?? [] })}>
                {isApplied ? <><Check aria-hidden="true" />Applied</> : verb}
              </Button>}
            </div>
            {actions && !isApplied && !plan && <p className="text-xs text-muted-foreground">This saved rule changed after the answer. Ask the chat again.</p>}
            {change.operation === "edit" && change.rule ? <div className="grid gap-3 sm:grid-cols-2">
              <div className="space-y-1 rounded-md bg-muted/40 p-3">
                <p className="text-xs font-medium text-muted-foreground">Current</p>
                {current && <><Targets rule={current} /><p className="whitespace-pre-wrap wrap-anywhere text-sm text-muted-foreground">{current.instructions}</p></>}
              </div>
              <div className="space-y-1 rounded-md border p-3">
                <p className="text-xs font-medium text-muted-foreground">New{change.rule.name !== current?.name && <> · {change.rule.name}</>}</p>
                <Targets rule={change.rule} />
                <p className="whitespace-pre-wrap wrap-anywhere text-sm">{change.rule.instructions}</p>
              </div>
            </div> : current && <p className="whitespace-pre-wrap wrap-anywhere text-sm text-muted-foreground">{current.instructions}</p>}
            <p className="text-xs text-muted-foreground wrap-anywhere">{change.rationale}</p>
          </li>;
        })}
      </ol>
    </section>}
    {artifact.rules.length > 0 && <section aria-label="New rules" className="space-y-3">
      {changes.length > 0 && <h4 className="text-xs font-semibold text-muted-foreground">New rules</h4>}
      <ol className="space-y-3">
        {artifact.rules.map((rule, index) => {
          const exists = added[index];
          // Another saved rule already uses this name; the rule was not added.
          const taken = !exists && !adds[index];
          return <li key={index} className="space-y-2 rounded-lg border p-4">
            <div className="flex flex-wrap items-start justify-between gap-2">
              <RuleHeading className="min-w-0 wrap-anywhere text-sm font-semibold">{rule.name}</RuleHeading>
              {actions && <Button type="button" size="sm" variant="outline" className="pointer-coarse:min-h-11"
                aria-label={(exists ? "Added " : taken ? "Name in use: " : "Add rule ") + rule.name}
                disabled={exists || taken || apply.isPending || saved.length >= 50} onClick={() => apply.mutate({ planned: [adds[index]!], expected: saved ?? [] })}>
                {exists ? <><Check aria-hidden="true" />Added</> : taken ? "Name in use" : <><Plus aria-hidden="true" />Add rule</>}
              </Button>}
            </div>
            <Targets rule={rule} />
            <p className="whitespace-pre-wrap wrap-anywhere text-sm">{rule.instructions}</p>
            <p className="text-xs text-muted-foreground wrap-anywhere">{rule.rationale}</p>
          </li>;
        })}
      </ol>
    </section>}
    <Dialog open={confirming !== null} onOpenChange={(open) => { if (!open && !apply.isPending) setConfirming(null); }}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>{confirming?.planned.length === 1 ? confirming.planned[0].label + "?" : "Apply " + (confirming?.planned.length ?? 0) + " rule changes?"}</DialogTitle>
          <DialogDescription>
            {(confirming?.planned.length ?? 0) > 1 ? "These changes are saved together." : "This change is saved now."}
            {confirming?.planned.some(({ change }) => change.operation === "delete") && " A deleted rule cannot be restored."}
          </DialogDescription>
        </DialogHeader>
        <ul className="max-h-64 space-y-1 overflow-y-auto text-sm">
          {confirming?.planned.map(({ key, label }) => <li key={key} className="wrap-anywhere">{label}</li>)}
        </ul>
        <ErrorNotice error={apply.error} />
        <DialogFooter>
          <Button type="button" variant="outline" disabled={apply.isPending} onClick={() => setConfirming(null)}>Cancel</Button>
          <Button type="button" variant={confirming?.planned.some(({ change }) => change.operation === "delete") ? "destructive" : "default"}
            disabled={apply.isPending} onClick={() => confirming && apply.mutate(confirming)}>
            {apply.isPending ? "Saving…" : confirming?.planned.length !== 1 ? "Apply changes"
              : confirming.planned[0].change.operation === "delete" ? "Delete rule" : "Apply edit"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  </div>;
}

export function ChatArtifact({ artifact, revise, repositoryId, canAddRules = false }: {
  artifact: Artifact; revise?: () => void; repositoryId?: number; canAddRules?: boolean;
}) {
  const title = chatArtifactName(artifact);
  const kindLabel = { chart: "Chart", diagram: "Flow diagram", plan: "Plan", file: "File", rules: "Proposed review rules" }[artifact.kind];
  const Icon = chatArtifactIcon[artifact.kind];
  const downloadLabel = artifact.kind === "chart" ? "CSV" : artifact.kind === "diagram" ? "Mermaid"
    : artifact.kind === "rules" ? "JSON" : documentFilename(artifact.filename);
  const heading = useId();
  return <section aria-labelledby={heading} className="min-w-0">
    <header className="sticky top-0 z-10 flex flex-wrap items-center justify-between gap-3 border-b bg-background py-3 pr-14 pl-5 sm:pl-7">
      <div className="flex min-w-0 grow basis-full items-start gap-2.5 sm:basis-0">
        <Icon className="mt-1 size-4 shrink-0 text-primary" aria-hidden="true" />
        <div className="min-w-0">
          <p className="text-xs text-muted-foreground">{kindLabel}{artifact.kind === "chart" && " · " + artifact.unit}</p>
          <h3 id={heading} className="wrap-anywhere text-sm font-semibold">{title}</h3>
        </div>
      </div>
      <div className="flex flex-wrap items-center gap-1">
        {revise && <Button type="button" variant="ghost" size="sm" className="pointer-coarse:min-h-11" onClick={revise}>
          <Pencil aria-hidden="true" />Revise plan
        </Button>}
        <Button type="button" variant="outline" size="sm" aria-label={"Download " + downloadLabel}
          className="max-w-full whitespace-normal pointer-coarse:min-h-11"
          onClick={() => downloadArtifact(artifact)}>
          <Download aria-hidden="true" />{artifact.kind === "plan" || artifact.kind === "file" ? "Download" : "Download " + downloadLabel}
        </Button>
      </div>
    </header>
    <div className="min-w-0 px-5 py-5 sm:px-7">
      {artifact.kind === "chart" ? <ChartPreview chart={artifact} />
        : artifact.kind === "diagram" ? <DiagramPreview diagram={artifact} />
        : artifact.kind === "rules" ? <RuleSetPreview artifact={artifact} repositoryId={repositoryId} canAdd={canAddRules} />
          : artifact.kind === "plan" || /\.md$/i.test(artifact.filename)
            ? <Markdown gfm links={false} className="space-y-3 wrap-anywhere text-[0.9375rem] leading-relaxed
              [&_h1]:mt-8 [&_h1]:text-xl [&_h2]:mt-7 [&_h2]:text-lg [&_h3]:mt-5 [&_h3]:text-base"
            >{artifact.content}</Markdown>
            // Prose and data files wrap; only highlighted source keeps long lines and line numbers.
            : fileLanguage(artifact.filename) === "text" ? <pre className="whitespace-pre-wrap wrap-anywhere text-sm leading-relaxed" tabIndex={0}
              aria-label={artifact.filename}>{artifact.content}</pre>
            : <Code path={artifact.filename} label={artifact.filename} startLine={1}>{artifact.content}</Code>}
    </div>
  </section>;
}
