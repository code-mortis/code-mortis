import type { ReactNode } from "react";
import { Globe, LockKeyhole, type LucideIcon } from "lucide-react";

// Workspace pages share one chrome: a quiet title with a context line, labelled actions on the title row,
// a status strip and soft panels.
// --panel names the surface so content drawn on it (calendar cells, sticky labels) can match it.
// The filled panel color without a radius, for surfaces that set their own corners.
export const panelSurface = "bg-(--panel) [--panel:color-mix(in_oklab,var(--muted)_70%,var(--background))] dark:[--panel:color-mix(in_oklab,var(--muted)_50%,var(--background))]";
export const panel = `rounded-2xl ${panelSurface}`;
// A list or form section drawn on the soft panel, rows split by soft rules.
export const listPanel = `${panel} divide-y divide-border/70 overflow-hidden rounded-xl`;
export const contextCode = "min-w-0 shrink px-1.5 py-0 font-normal wrap-anywhere whitespace-normal";
// Labelled page action on the title row.
export const toolbarAction = "ml-1 pointer-coarse:h-11";
export const inlineLink = "inline-flex min-h-6 items-center gap-0.5 rounded-sm font-medium text-primary hover:text-primary/80 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring pointer-coarse:min-h-11";
// A status cell's secondary action: a button that reads like the cell's links.
export const cellAction = `${inlineLink} gap-1.5 disabled:pointer-events-none disabled:opacity-50 [&_svg]:size-3.5`;

// Page actions share the title row, at its end; on narrow screens they wrap under the title.
export function PageActions({ children }: { children: ReactNode }) {
  return <div className="ml-auto flex max-w-full flex-wrap items-center justify-end gap-1">{children}</div>;
}

// One strip of status cells under the title; each cell keeps the action for its own state.
export function StatusStrip({ children }: { children: ReactNode }) {
  return <div data-slot="repository-header-summary" className={`${panel} mt-5 grid divide-y divide-border/70 rounded-xl md:grid-cols-3 md:divide-x md:divide-y-0`}>{children}</div>;
}

export function StatusCell({ label, regionLabel, icon: Icon, value, children, action }: {
  label: string; regionLabel?: string; icon: LucideIcon; value: ReactNode; children?: ReactNode; action?: ReactNode;
}) {
  // Cells that pass a detail keep the row even when it is empty, so the columns of a strip line up.
  // Cells without a detail, such as the inbox summary, leave the row out.
  return <section aria-label={regionLabel ?? label} className="flex min-w-0 flex-col px-5 py-4">
    <h2 className="flex items-center gap-1.5 text-xs font-medium text-muted-foreground">
      <Icon aria-hidden="true" className="size-3.5 shrink-0" />{label}
    </h2>
    <div className="mt-2 flex min-h-7 min-w-0 flex-wrap items-center gap-2 text-base font-semibold">{value}</div>
    {children !== undefined && <div className="mt-1 flex min-h-5 min-w-0 flex-wrap items-center gap-x-2 gap-y-1 text-xs text-muted-foreground">{children}</div>}
    {action && <div className="mt-auto flex flex-wrap items-center gap-3 pt-3 text-sm">{action}</div>}
  </section>;
}

// Repository visibility and full name, shown once on the repository Overview.
export function RepositoryContext({ repository }: { repository: { private: boolean; full_name: string } }) {
  return <p className="flex flex-wrap items-center gap-x-2.5 gap-y-1 text-xs text-muted-foreground">
    <span className="inline-flex items-center gap-1.5">
      {repository.private ? <LockKeyhole aria-hidden="true" className="size-3.5 text-primary" /> : <Globe aria-hidden="true" className="size-3.5 text-primary" />}
      {repository.private ? "Private repository" : "Public repository"}
    </span>
    <span aria-hidden="true">·</span>
    <span className="wrap-anywhere font-medium text-foreground/80">{repository.full_name}</span>
  </p>;
}
