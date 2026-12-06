import { isValidElement, useId, useState, type ComponentProps, type MouseEvent, type ReactNode } from "react";
import { MermaidDiagram, mermaidStart } from "./mermaid-diagram";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { Link } from "react-router-dom";
import { AlertCircle, ArrowUpRight, ChevronDown, Copy, LoaderCircle, Settings2, TriangleAlert, type LucideIcon } from "lucide-react";
import { toast } from "sonner";
import { Badge, badgeRadius } from "./ui/badge";
import { Label } from "./ui/label";
import { Button } from "./ui/button";
import { cn } from "@/lib/utils";
import { Code } from "./code";
import { engineDiagnostic, errorFeedback } from "../lib/error-feedback";
import { panel } from "./page-header";

export { Code, CodeComparison } from "./code";

export const active = (status: string) =>
  ["queued", "running"].includes(status);
export const date = (value: string) =>
  new Intl.DateTimeFormat(undefined, {
    dateStyle: "medium",
    timeStyle: "short",
  }).format(new Date(value));
export const words = (value: string) => value.replaceAll("_", " ");
const listDate = new Intl.DateTimeFormat(undefined, { month: "short", day: "numeric" });
export function ListDate({ value }: { value: string }) {
  return <time dateTime={value} title={date(value)} className="text-xs tabular-nums text-muted-foreground">{listDate.format(new Date(value))}</time>;
}
export function StatusGroup({ children }: { children: ReactNode }) {
  return <span data-slot="status-group" className={cn("inline-flex w-fit overflow-hidden border border-border align-middle [&_[data-slot=badge]]:rounded-none [&_[data-slot=badge]]:border-0 [&_a]:rounded-none [&_a:focus-visible]:-outline-offset-2", badgeRadius)}>{children}</span>;
}
export function FindingCount({ count }: { count: number }) {
  // Zero needs no attention, so it stays plain text.
  if (!count) return <span className="text-xs text-muted-foreground">0<span className="sr-only"> unresolved findings</span></span>;
  return <Badge variant="destructive">{count} unresolved<span className="sr-only"> findings</span></Badge>;
}
export function Status({ value, label, icon, showSpinner = true }: { value: string; label?: string; icon?: ReactNode; showSpinner?: boolean }) {
  // Success badges use the brand color.
  const good = ["completed", "complete", "resolved", "published", "connected", "success", "active"].includes(value);
  const bad = ["failed", "critical", "high", "failure", "timed_out"].includes(value);
  const caution = ["partial", "medium", "partially_published", "action_required", "blocked", "outdated", "paused"].includes(value);
  return (
    <Badge
      variant={value === "running" ? "default" : "outline"}
      className={cn(
        "gap-1.5",
        !label && "capitalize",
        good && "border-transparent bg-primary/10 text-primary",
        bad && "border-transparent bg-destructive/8 text-destructive",
        caution &&
          "border-transparent bg-warning/8 text-warning",
      )}
    >
      {label || words(value)}
      {showSpinner && ["queued", "running"].includes(value) && (
        <LoaderCircle className="size-3 motion-safe:animate-spin" />
      )}
      {icon}
    </Badge>
  );
}
export function ErrorNotice({ error, title, tone = "error" }: { error: unknown; title?: string; tone?: "error" | "warning" }) {
  if (!error) return null;
  // Titled notices already supply readable copy and their own diagnostics.
  const feedback = title ? {
    title, message: engineDiagnostic(error instanceof Error ? error.message : String(error)), details: "",
  } : errorFeedback(error);
  const heading = title || feedback.title;
  const Icon = tone === "warning" ? TriangleAlert : AlertCircle;
  return (
    <div
      role="alert"
      className={cn("flex gap-3 rounded-md border p-4 text-sm", tone === "warning"
        ? "border-warning/25 bg-warning/8 text-warning"
        : "border-destructive/25 bg-destructive/5 text-destructive")}
    >
      <Icon aria-hidden="true" className="mt-0.5 size-4 shrink-0" />
      <div className="min-w-0 flex-1 break-words [overflow-wrap:anywhere]">
        {heading && <p className="mb-1 font-medium">{heading}</p>}
        <p className="leading-relaxed">{feedback.message}</p>
        {feedback.details && <div className="mt-2"><TechnicalDetails error={feedback.details} name={heading || "Error"} /></div>}
      </div>
    </div>
  );
}
export function TechnicalDetails({ error, name, compact = false }: { error: string; name: string; compact?: boolean }) {
  const [copying, setCopying] = useState(false);
  const message = engineDiagnostic(error);
  return <details className="group text-xs text-muted-foreground">
    <summary className="flex min-h-11 w-fit cursor-pointer list-none items-center gap-2 outline-offset-4 focus-visible:outline-2 focus-visible:outline-ring sm:min-h-8 [&::-webkit-details-marker]:hidden">Technical details<ChevronDown aria-hidden="true" className="size-3 shrink-0 transition-transform group-open:rotate-180" /></summary>
    <div className={cn("group/diagnostics relative", compact ? "mt-0.5" : "mt-3")}>
      <pre role="region" aria-label={`${name} technical details`} tabIndex={0} className="min-h-14 max-h-64 overflow-auto whitespace-pre-wrap break-words rounded-md border bg-muted/40 p-3 pr-14 font-mono text-xs leading-relaxed outline-offset-2 focus-visible:outline-2 focus-visible:outline-ring sm:min-h-11 sm:pr-12 [overflow-wrap:anywhere]">{message}</pre>
      <Button variant="ghost" size="icon" aria-label={`${copying ? "Copying" : "Copy"} ${name} details`} tooltip={`${copying ? "Copying" : "Copy"} ${name} details`} className="absolute right-1 top-1 size-11 text-muted-foreground opacity-0 transition-opacity group-hover/diagnostics:opacity-100 group-focus-within/diagnostics:opacity-100 sm:size-8 [@media(hover:none)]:opacity-100" disabled={copying} onClick={async () => {
        setCopying(true);
        try {
          await navigator.clipboard.writeText(message);
          toast.success(`${name} details copied`);
        } catch {
          toast.error("Could not copy details", { description: "Select the text in Technical details and copy it manually." });
        } finally { setCopying(false); }
      }}>{copying ? <LoaderCircle aria-hidden="true" className="size-3.5 motion-safe:animate-spin" /> : <Copy aria-hidden="true" className="size-3.5" />}</Button>
    </div>
  </details>;
}

export function Loading() {
  return null;
}
export function FeatureOff({ id, name, icon: Icon, title, description, settings, features }: {
  id: string;
  name: string;
  icon: LucideIcon;
  title: string;
  description: string;
  settings?: { label: string; to: string };
  features: { label: string; icon: LucideIcon }[];
}) {
  return <section aria-labelledby={id} className="mx-auto flex min-h-[max(24rem,calc(100dvh-14rem))] max-w-xl flex-col items-center justify-center pb-[10vh] text-center">
    <span className="flex size-12 items-center justify-center rounded-full bg-muted text-muted-foreground">
      <Icon aria-hidden="true" className="size-5" />
    </span>
    <h2 id={id} className="mt-5 text-2xl font-semibold tracking-tight">{title}</h2>
    <p className="mt-2 text-sm leading-relaxed text-muted-foreground">{description}</p>
    {settings && <Button asChild className="mt-6">
      <Link to={settings.to}><Settings2 aria-hidden="true" />{settings.label}</Link>
    </Button>}
    <ul aria-label={`${name} features`} className="mt-10 flex flex-wrap justify-center gap-2">
      {features.map(({ label, icon: FeatureIcon }) => <li key={label} className="inline-flex items-center gap-2 rounded-full bg-muted/50 px-3.5 py-2 text-sm text-muted-foreground">
        <FeatureIcon aria-hidden="true" className="size-4 shrink-0 text-primary" />{label}
      </li>)}
    </ul>
  </section>;
}

export function Empty({
  title,
  children,
  className,
}: {
  title: string;
  children?: ReactNode;
  className?: string;
}) {
  return (
    <div className={cn(panel, "rounded-xl px-6 py-12 text-center", className)}>
      <h2 className="text-base font-semibold">{title}</h2>
      <div className="mx-auto mt-2 max-w-md text-sm leading-relaxed text-muted-foreground">
        {children}
      </div>
    </div>
  );
}
export function PageTitle({
  title,
  context,
  titleMeta,
  headingProps,
  children,
  actions,
  footer,
  className,
}: {
  title: ReactNode;
  context?: ReactNode;
  titleMeta?: ReactNode;
  headingProps?: ComponentProps<"h1">;
  children?: ReactNode;
  actions?: ReactNode;
  footer?: ReactNode;
  className?: string;
}) {
  return (
    <header data-slot="page-title" className={cn("mb-6 min-w-0", className)}>
      {context && <div className="mb-2">{context}</div>}
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div className="min-w-0 flex-1 basis-72">
          <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
            <h1 {...headingProps} className={cn("min-w-0 break-words text-2xl font-semibold tracking-tight [overflow-wrap:anywhere] sm:text-3xl", headingProps?.className)}>{title}</h1>
            {titleMeta}
          </div>
          {children && (
            <div className="mt-2 text-sm leading-relaxed text-muted-foreground">
              {children}
            </div>
          )}
        </div>
        {actions && <div className="flex max-w-full shrink-0 flex-wrap items-center gap-2">{actions}</div>}
      </div>
      {footer}
    </header>
  );
}
export function Field({
  label,
  children,
  hint,
  action,
}: {
  label: string;
  children: (id: string) => ReactNode;
  hint?: ReactNode;
  action?: ReactNode;
}) {
  const id = useId();
  return (
    <div className="space-y-2">
      {action ? (
        <div className="flex flex-wrap items-end justify-between gap-2">
          <Label htmlFor={id}>{label}</Label>
          {action}
        </div>
      ) : <Label htmlFor={id}>{label}</Label>}
      {children(id)}
      {hint && (
        <p className="text-xs leading-relaxed text-muted-foreground">{hint}</p>
      )}
    </div>
  );
}
export function Markdown({ children, gfm = false, links = true, citations, onCitationClick, className, diagrams = true }: {
  children: string;
  onCitationClick?: (marker: string, event: MouseEvent<HTMLAnchorElement>) => void;
  diagrams?: boolean;
  gfm?: boolean;
  links?: boolean;
  citations?: ReadonlyMap<string, string>;
  className?: string;
}) {
  return (
    <div className={cn("markdown text-sm", className)}>
      <ReactMarkdown
        skipHtml
        remarkPlugins={gfm ? [remarkGfm] : []}
        components={{
          img: () => null,
          table: ({ children }) => <div className="my-3 overflow-x-auto"><table className="w-max max-w-full [&_td]:border [&_td]:px-3 [&_td]:py-1 [&_th]:border [&_th]:bg-muted [&_th]:px-3 [&_th]:py-1">{children}</table></div>,
          pre: ({ children }) => {
            if (!isValidElement<{ children?: ReactNode; className?: string }>(children)) return <pre>{children}</pre>;
            const language = children.props.className?.match(/\blanguage-([\w+-]+)/)?.[1];
            const text = String(children.props.children ?? "");
            if (diagrams && (language === "mermaid" || (!language && mermaidStart.test(text)))) return <MermaidDiagram source={text} />;
            return <Code language={language}>{text}</Code>;
          },
          a: ({ href, children }) => {
            const citation = href ? citations?.get(href) : undefined;
            if (citation !== undefined) {
              // Models often write adjacent citations with no space, so each pill keeps its own gap.
              const className = "mx-0.5 inline-flex rounded-sm bg-muted px-1.5 py-0.5 font-mono text-[0.7rem] text-primary no-underline! hover:bg-accent";
              if (!citation) return <span className={className.replace(" text-primary", " text-muted-foreground").replace(" hover:bg-accent", "")}>{children}</span>;
              return citation.startsWith("https://github.com/") ? <a href={citation} target="_blank" rel="noreferrer" className={className}>{children}</a>
                : <Link to={citation} className={className} onClick={(event) => onCitationClick?.(href!, event)}>{children}</Link>;
            }
            return links && href ? <a href={href} target="_blank" rel="noreferrer">{children}</a> : <>{children}</>;
          },
        }}
      >
        {children}
      </ReactMarkdown>
    </div>
  );
}
export function ExternalLink({
  href,
  children,
}: {
  href: string;
  children: ReactNode;
}) {
  return (
    <Button asChild variant="outline" size="sm">
      <a href={href} target="_blank" rel="noreferrer">
        {children}
        <ArrowUpRight className="size-3.5" />
      </a>
    </Button>
  );
}
