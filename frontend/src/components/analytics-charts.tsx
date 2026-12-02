import { useState, type ReactNode } from "react";
import { cn } from "cn";
import { Bar, BarChart, CartesianGrid, XAxis, YAxis } from "recharts";
import type { Schema } from "../api";
import { analyticsCompactNumber, analyticsLabel, analyticsNumber } from "../lib/analytics";
import { ChartContainer, ChartLegend, ChartLegendContent, ChartTooltip, ChartTooltipContent, type ChartConfig } from "./ui/chart";
import { Tooltip, TooltipContent, TooltipTrigger } from "./ui/tooltip";
import { panel } from "./page-header";

const series = {
  runs: { label: "Review runs", color: "var(--chart-1)" },
  findings: { label: "Findings detected", color: "var(--chart-2)" },
  tokens: { label: "Reported tokens", color: "var(--chart-1)" },
} satisfies ChartConfig;
const dateLabel = (value: string) => new Date(`${value}T12:00:00`).toLocaleDateString(undefined, { month: "short", day: "numeric" });
const longDate = (value: string) => /^\d{4}-\d{2}-\d{2}$/.test(value) ? new Date(`${value}T12:00:00`).toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" }) : value;

export function AnalyticsNumber({ value }: { value: number | null | undefined }) {
  const [open, setOpen] = useState(false);
  const full = analyticsNumber(value);
  if (value == null || Math.abs(value) < 1000) return full;
  return <Tooltip open={open} onOpenChange={setOpen}>
    <TooltipTrigger asChild><button type="button" className="cursor-help rounded-sm focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring" aria-label={full} onClick={(event) => { event.preventDefault(); setOpen(true); }}>{analyticsCompactNumber(value)}</button></TooltipTrigger>
    <TooltipContent sideOffset={6}>{full}</TooltipContent>
  </Tooltip>;
}

export function AnalyticsPanel({ title, description, children, className }: { title: string; description?: ReactNode; children: ReactNode; className?: string }) {
  return <section aria-label={title} className={cn(panel, "min-w-0 rounded-xl p-4 sm:p-5", className)}>
    <h2 className="text-base leading-snug font-semibold">{title}</h2>
    {description && <p className="mt-1 max-w-[75ch] text-xs leading-relaxed text-muted-foreground">{description}</p>}
    <div className="mt-3.5">{children}</div>
  </section>;
}

export function DataTable({ label, headings, rows }: { label: string; headings: string[]; rows: ReactNode[][] }) {
  return <div className="max-w-full overflow-x-auto" tabIndex={0} role="region" aria-label={label}>
    <table className="w-full text-left text-sm">
      <caption className="sr-only">{label}</caption>
      <thead><tr className="border-b">{headings.map((heading, index) => <th key={heading} scope="col" className={`px-3 pb-3 text-xs font-medium whitespace-nowrap text-muted-foreground first:pl-0 last:pr-0 ${index ? "text-right" : ""}`}>{heading}</th>)}</tr></thead>
      <tbody>{rows.map((row, index) => <tr key={index} className="border-b last:border-0">{row.map((cell, column) => <td key={column} className={`px-3 py-3 align-top first:pl-0 last:pr-0 ${column ? "text-right tabular-nums" : "max-w-64 break-words [overflow-wrap:anywhere]"}`}>{cell}</td>)}</tr>)}</tbody>
    </table>
    {!rows.length && <p className="py-5 text-sm text-muted-foreground">No recorded activity in this period.</p>}
  </div>;
}

export function TrendChart({ title, description, data, keys, runLabel = "Review runs", className }: {
  title: string; description: string; data: Schema["AnalyticsPoint"][]; keys: (keyof typeof series)[]; runLabel?: string; className?: string;
}) {
  const config = { ...series, runs: { ...series.runs, label: runLabel } };
  const showMissingReports = keys.includes("tokens");
  return <AnalyticsPanel title={title} description={description} className={className}>
    <ChartContainer config={config} className="h-[clamp(13rem,22cqi,17rem)] w-full aspect-auto">
      {/* Daily counts are discrete, so columns show them without the zigzag a line implies. */}
      <BarChart accessibilityLayer data={data} margin={{ top: 8, right: 4, bottom: 0, left: 0 }} barGap={1} barCategoryGap="18%">
        <CartesianGrid vertical={false} />
        <XAxis dataKey="date" tickFormatter={dateLabel} tickLine={false} axisLine={false} minTickGap={36} tickMargin={10} />
        <YAxis tickFormatter={analyticsCompactNumber} tickLine={false} axisLine={false} width={42} allowDecimals={false} />
        <ChartTooltip cursor={{ fill: "var(--muted)" }} filterNull={!showMissingReports} content={<ChartTooltipContent labelFormatter={(label, payload) => {
          const missingReports = showMissingReports ? payload[0]?.payload?.missing_reports : undefined;
          return <>{longDate(String(label))}{typeof missingReports === "number" && <span className="mt-1 block font-normal text-muted-foreground">Missing reports: {analyticsNumber(missingReports)}</span>}</>;
        }} />} />
        <ChartLegend content={<ChartLegendContent />} />
        {keys.map((key) => <Bar key={key} dataKey={key} fill={`var(--color-${key})`} radius={[2, 2, 0, 0]} maxBarSize={14} isAnimationActive={false} />)}
      </BarChart>
    </ChartContainer>
  </AnalyticsPanel>;
}

// Status and severity rows reuse the theme's semantic colors; every other row uses the first chart color.
const tones: Record<string, string> = {
  critical: "var(--chart-critical)", high: "var(--chart-high)", medium: "var(--chart-medium)", low: "var(--chart-low)",
  completed: "var(--success)", resolved: "var(--success)", failed: "var(--destructive)",
  partial: "var(--warning)", blocked: "var(--warning)", withheld: "var(--warning)", waived: "var(--warning)", accepted_risk: "var(--warning)",
  dismissed: "var(--muted-foreground)", false_positive: "var(--muted-foreground)", cancelled: "var(--muted-foreground)",
  rejected: "var(--muted-foreground)", pending: "var(--muted-foreground)",
};

const severityRank: Record<string, number> = { critical: 0, high: 1, medium: 2, low: 3 };

export function BreakdownChart({ title, description, data, onSelect, share = true, className }: {
  title: string; description?: ReactNode; data: Schema["AnalyticsCount"][]; onSelect?: (key: string) => void;
  /** False when rows overlap (one item counted in several rows), so a share of the sum would mislead. */
  share?: boolean; className?: string;
}) {
  // Severity is an ordinal scale, so it always reads critical to low whatever the count ordering.
  const ordered = data.length && data.every((row) => row.key in severityRank) ? [...data].sort((a, b) => severityRank[a.key] - severityRank[b.key]) : data;
  const visible = ordered.slice(0, 10);
  const total = data.reduce((sum, row) => sum + row.count, 0);
  const max = Math.max(1, ...visible.map((row) => row.count));
  return <AnalyticsPanel title={title} description={description} className={className}>
    {total > 0 ? <ul className="-mx-2">{visible.map((row) => {
      const name = analyticsLabel(row.key);
      const body = <>
        <span className="flex items-baseline justify-between gap-3 text-sm">
          <span className="min-w-0 break-words [overflow-wrap:anywhere]">{name}</span>
          <span className="shrink-0 tabular-nums">
            <span className="font-medium">{onSelect ? analyticsCompactNumber(row.count) : <AnalyticsNumber value={row.count} />}</span>
            {share && <span className="ms-2 inline-block w-9 text-end text-xs text-muted-foreground">{Math.round(row.count / total * 100)}%</span>}
          </span>
        </span>
        <span aria-hidden="true" className="mt-1.5 block h-1.5 overflow-hidden rounded-full bg-muted">
          <span className="block h-full rounded-full" style={{ width: `${row.count / max * 100}%`, background: tones[row.key] ?? "var(--chart-1)" }} />
        </span>
      </>;
      const button = onSelect && <button type="button" aria-label={`${name}: ${analyticsNumber(row.count)} findings`} onClick={() => onSelect(row.key)}
        className="block w-full rounded-md px-2 py-2 text-start transition-colors hover:bg-accent focus-visible:outline-2 focus-visible:outline-offset-0 focus-visible:outline-ring">{body}</button>;
      // A row button cannot hold the AnalyticsNumber tooltip button, so the whole row carries the full count.
      return <li key={row.key}>{button ? row.count >= 1000 ? <Tooltip>
        <TooltipTrigger asChild>{button}</TooltipTrigger>
        <TooltipContent sideOffset={6}>{analyticsNumber(row.count)}</TooltipContent>
      </Tooltip> : button : <div className="px-2 py-2">{body}</div>}</li>;
    })}</ul> : <p className="py-7 text-sm text-muted-foreground">No recorded results in this period.</p>}
    {data.length > visible.length && <p className="mt-2 text-xs text-muted-foreground">Showing {visible.length} of {analyticsNumber(data.length)} results.</p>}
  </AnalyticsPanel>;
}
