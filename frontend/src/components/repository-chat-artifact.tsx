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

type Artifact = Schema["ChatAnswer"]["artifacts"][number];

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

function downloadArtifact(artifact: Artifact) {
  if (artifact.kind === "diagram") {
    downloadTextFile(slug(artifact.title, "flowchart") + ".mmd", mermaidSource(artifact));
  } else if (artifact.kind === "rules") {
    downloadTextFile(slug(artifact.title, "review-rules") + ".json", JSON.stringify(artifact.rules, null, 2) + "\n");
  } else if (artifact.kind === "chart") {
    const rows = artifact.points.map(({ label, value }) => [label, value, artifact.unit].map(csvCell).join(","));
    downloadTextFile(slug(artifact.title, "chart") + ".csv", "\uFEFF" + ["label,value,unit", ...rows, ""].join("\r\n"), "text/csv");
  } else {
    downloadTextFile(documentFilename(artifact.filename), artifact.content);
  }
}

function documentFilename(filename: string) {
  // Keep generated markup, spreadsheets and executables inert when opened from the download folder.
  return /\.(?:md|txt|json|jsonl|ya?ml|toml|diff|patch)$/i.test(filename) ? filename : filename + ".txt";
}

function ChartPreview({ chart }: { chart: Schema["ChatChart"] }) {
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

function DiagramPreview({ diagram }: { diagram: Schema["ChatDiagram"] }) {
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

function RuleSetPreview({ rules, repositoryId, canAdd }: { rules: ProposedRule[]; repositoryId?: number; canAdd: boolean }) {
  const cache = useQueryClient();
  const { repository } = useWorkspaceNavigation();
  const saved = repository?.id === repositoryId ? repository?.review_rules ?? [] : null;
  const [added, setAdded] = useState<Set<number>>(() => new Set());
  const add = useMutation({
    mutationFn: ({ rule }: { index: number; rule: ProposedRule }) => api<Schema["StoredReviewRule"][]>(
      `/repositories/${repositoryId}/review-rules`, "PUT", {
        change: { operation: "add", rule: { name: rule.name, instructions: rule.instructions, glob: rule.glob ?? "",
          files: rule.files ?? [], globs: rule.globs ?? [], active: true } },
        expected_rules: saved ?? [],
      }),
    onSuccess: async (next, { index }) => {
      await storeRepositoryRules(cache, repositoryId!, next);
      setAdded((current) => new Set(current).add(index));
      toast.success("Rule added.");
    },
    // Rules changed elsewhere: reload them so the next attempt sends the current list.
    onError: (error) => { if (error instanceof ApiError && error.status === 409) void cache.invalidateQueries({ queryKey: ["/repositories"], exact: true }); },
  });
  const names = new Set((saved ?? []).map((rule) => rule.name.trim().toLowerCase()));
  return <div className="space-y-4">
    <ErrorNotice error={add.error} />
    <ol className="space-y-3">
      {rules.map((rule, index) => {
        const targets = [...(rule.glob ? [rule.glob] : []), ...(rule.globs ?? []), ...(rule.files ?? [])];
        const exists = added.has(index) || names.has(rule.name.trim().toLowerCase());
        return <li key={index} className="space-y-2 rounded-lg border p-4">
          <div className="flex flex-wrap items-start justify-between gap-2">
            <h4 className="min-w-0 wrap-anywhere text-sm font-semibold">{rule.name}</h4>
            {canAdd && saved && <Button type="button" size="sm" variant="outline" className="pointer-coarse:min-h-11"
              aria-label={(exists ? "Added " : "Add rule ") + rule.name}
              disabled={exists || add.isPending || saved.length >= 50} onClick={() => add.mutate({ index, rule })}>
              {exists ? <><Check aria-hidden="true" />Added</> : <><Plus aria-hidden="true" />Add rule</>}
            </Button>}
          </div>
          <p className="text-xs text-muted-foreground wrap-anywhere">
            {targets.length ? targets.map((target, i) => <code key={i} className="mr-2">{target}</code>) : "All reviewed files"}
          </p>
          <p className="whitespace-pre-wrap wrap-anywhere text-sm">{rule.instructions}</p>
          <p className="text-xs text-muted-foreground wrap-anywhere">{rule.rationale}</p>
        </li>;
      })}
    </ol>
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
        : artifact.kind === "rules" ? <RuleSetPreview rules={artifact.rules} repositoryId={repositoryId} canAdd={canAddRules} />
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
