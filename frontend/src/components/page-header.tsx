import type { ReactNode } from "react";
import type { LucideIcon } from "lucide-react";

// Workspace pages share one chrome: a quiet title with a context line, actions on the title row,
// one muted status line and soft panels.
export const panel = "rounded-2xl bg-[color-mix(in_oklab,var(--muted)_70%,var(--background))] dark:bg-[color-mix(in_oklab,var(--muted)_50%,var(--background))]";
export const contextCode = "min-w-0 shrink px-1.5 py-0 font-normal wrap-anywhere whitespace-normal";
// Labelled round page action, next to the icon actions on the title row.
export const toolbarAction = "ml-1 rounded-full px-3.5 pointer-coarse:h-11";
export const inlineLink = "inline-flex min-h-6 items-center gap-0.5 rounded-sm font-medium text-primary hover:text-primary/80 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring pointer-coarse:min-h-11";

// Page actions share the title row, at its end; on narrow screens they wrap under the title.
export function PageActions({ children }: { children: ReactNode }) {
  return <div className="ml-auto flex max-w-full flex-wrap items-center justify-end gap-1">{children}</div>;
}

export function StatusLine({ label, regionLabel, icon: Icon, children }: {
  label: string; regionLabel?: string; icon: LucideIcon; children: ReactNode;
}) {
  return <section aria-label={regionLabel ?? label} className="flex min-w-0 flex-wrap items-center gap-x-2.5 gap-y-1">
    <Icon aria-hidden="true" className="-mr-1 size-3.5 shrink-0 text-primary" />
    <h2 className="font-medium text-foreground/80">{label}</h2>
    {children}
  </section>;
}
