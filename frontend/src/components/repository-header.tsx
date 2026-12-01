import type { LucideIcon } from "lucide-react";
import type { ReactNode } from "react";

export const repositoryHeaderLink = "inline-flex min-h-11 items-center gap-1 rounded-sm no-underline outline-offset-2 hover:text-foreground focus-visible:outline-2 focus-visible:outline-ring sm:min-h-6";
export const repositoryActivityLink = `${repositoryHeaderLink} w-fit text-xs font-semibold text-primary`;

export function RepositoryCardHeading({ label, icon: Icon, id, children }: {
  label: string;
  icon: LucideIcon;
  id?: string;
  children?: ReactNode;
}) {
  return <div className="flex min-h-[26px] min-w-0 flex-wrap items-center justify-between gap-x-2 gap-y-1">
    <h2 id={id} className="flex min-w-0 items-center gap-2 text-[15px] font-[650]">
      <Icon aria-hidden="true" className="size-[18px] shrink-0 text-primary" strokeWidth={1.65} />
      <span className="min-w-0 wrap-anywhere">{label}</span>
    </h2>
    <div className="ml-auto flex min-w-0 flex-wrap items-center justify-end gap-2 empty:hidden @max-[17.5rem]/repository-card:ml-0">{children}</div>
  </div>;
}
