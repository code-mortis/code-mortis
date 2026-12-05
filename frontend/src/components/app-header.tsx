import { useEffect, useState } from "react";
import { Link, useLocation, useNavigate } from "react-router-dom";
import { Building, FolderGit2, LoaderCircle, Moon, Settings, Sun } from "lucide-react";
import type { Schema } from "../api";
import { hasActivity, useWorkspaceNavigation } from "../hooks/use-workspace-navigation";
import logo from "../assets/logo.svg";
import { AccountMenu } from "./account-menu";
import { Button } from "./ui/button";
import { NotificationInbox } from "./notification-inbox";
import { WorkspaceProgress } from "./workspace-progress";
import { Combobox, ComboboxContent, ComboboxEmpty, ComboboxInput, ComboboxItem, ComboboxList, ComboboxTrigger } from "./ui/combobox";

type Option = { value: string; label: string; active?: boolean };

const sectionPaths: Record<string, (id: number) => string> = {
  overview: (id) => `/repositories/${id}/overview`,
  pulls: (id) => `/repositories/${id}`,
  security: (id) => `/security/repositories/${id}`,
  "repository-chat": (id) => `/repositories/${id}/chat`,
  "code-graph": (id) => `/repositories/${id}/code-graph`,
  analytics: (id) => `/repositories/${id}/analytics`,
  "custom-rules": (id) => `/repositories/${id}/custom-rules`,
  settings: (id) => `/repositories/${id}/settings`,
};

function WorkspacePicker({ label, value, placeholder, searchLabel, options, onChoose, disabled, loading, shortcut }: {
  label: "Organization" | "Repository"; value?: string; placeholder: string; searchLabel: string;
  options: Option[]; onChoose: (value: string) => void; disabled?: boolean; loading?: boolean; shortcut?: boolean;
}) {
  const [open, setOpen] = useState(false);
  const current = options.find((item) => item.value === value) ?? null;
  const selected = current?.label ?? placeholder;
  const Icon = loading ? LoaderCircle : label === "Organization" ? Building : FolderGit2;
  useEffect(() => {
    if (!shortcut || disabled) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key.toLowerCase() === "k" && (event.metaKey || event.ctrlKey) && !event.altKey && !event.shiftKey) {
        event.preventDefault();
        setOpen(true);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [shortcut, disabled]);
  return <Combobox items={options} value={current} open={open} onOpenChange={setOpen}
    itemToStringLabel={(item) => item.label} isItemEqualToValue={(item, current) => item.value === current.value}
    disabled={disabled} autoHighlight onValueChange={(item) => { if (item) onChoose(item.value); }}>
    <ComboboxTrigger render={<Button variant="ghost" size="sm" />} aria-label={`${label}: ${selected}`} aria-busy={loading || undefined}
      aria-keyshortcuts={shortcut ? "Meta+K Control+K" : undefined} title={shortcut ? `${selected} (⌘K / Ctrl+K)` : selected}
      className="min-w-0 max-w-48 shrink gap-1.5 px-2 font-normal has-[>svg]:px-2 aria-expanded:bg-accent max-sm:gap-1 max-sm:has-[>svg]:px-1.5 pointer-coarse:h-11 [&>[data-slot=combobox-trigger-icon]]:size-3.5">
      <Icon aria-hidden="true" className={`size-4 text-muted-foreground ${loading ? "motion-safe:animate-spin" : ""}`} />
      <span className={label === "Repository" && value ? "truncate font-semibold" : "truncate"}>{selected}</span>
    </ComboboxTrigger>
    <ComboboxContent aria-label={searchLabel} className="w-72 min-w-0">
      <ComboboxInput aria-label={searchLabel} placeholder={searchLabel} showTrigger={false} className="[&>input]:m-0" />
      <ComboboxEmpty>No matches found.</ComboboxEmpty>
      <ComboboxList>
        {(item: Option) => <ComboboxItem key={item.value} value={item} className="min-h-10 break-words [overflow-wrap:anywhere]">
          <span className="flex-1">{item.label}</span>
          {item.active && <><span aria-hidden="true" title="Activity running" className="size-2 shrink-0 rounded-full bg-primary motion-safe:animate-pulse" /><span className="sr-only">, activity running</span></>}
        </ComboboxItem>}
      </ComboboxList>
    </ComboboxContent>
  </Combobox>;
}

export function AppHeader({ user, onLogout, signingOut, dark, onToggleTheme }: {
  user: Schema["UserOut"]; onLogout: () => void; signingOut: boolean; dark: boolean; onToggleTheme: () => void;
}) {
  const route = useLocation();
  const navigate = useNavigate();
  const { directory, organizations, repositories, organization, organizationSection, repository, section } = useWorkspaceNavigation();
  const themeLabel = dark ? "Switch to light mode" : "Switch to dark mode";
  const unavailable = directory.isPending || !!directory.error;
  const available = organization
    ? repositories.filter((repo) => (repo.full_name.split("/")[0]).toLowerCase() === organization.toLowerCase())
    : repositories;
  const repositoryLabel = (name: string) => organization ? name.split("/").slice(1).join("/") || name : name;
  // Keep the current section when the user switches between repositories; elsewhere open the overview.
  const repositoryPath = (id: number) => (repository ? sectionPaths[section] ?? sectionPaths.overview : sectionPaths.overview)(id);
  return <header className="sticky top-0 z-20 border-b bg-background px-4 sm:px-8">
    <div className="flex min-h-14 min-w-0 flex-wrap items-center gap-2 sm:gap-3">
      <Link to="/" aria-label="Code Mortis home" className="shrink-0 rounded-md">
        <img src={logo} alt="" className="h-7 w-auto" width="232" height="192" />
      </Link>
      <nav aria-label="Workspace" className="order-last flex w-full min-w-0 items-center gap-1 pb-3 sm:order-none sm:w-auto sm:flex-1 sm:pb-0">
        <WorkspacePicker label="Organization" value={organization ?? "__workspace__"} placeholder="All organizations" searchLabel="Find an organization"
          disabled={unavailable} loading={directory.isPending} options={[
            { value: "__workspace__", label: "All organizations" },
            ...organizations.map((name) => ({ value: name, label: name, active: repositories.some((repo) => repo.full_name.split("/")[0].toLowerCase() === name.toLowerCase() && hasActivity(repo)) })),
          ]} onChoose={(name) => navigate(name === "__workspace__" ? "/"
            : `/organizations/${encodeURIComponent(name)}/${organizationSection ?? "repositories"}`)} />
        {(organization || available.length > 0) && <>
          {organization && <span aria-hidden="true" className="shrink-0 text-sm text-muted-foreground">/</span>}
          <WorkspacePicker label="Repository" value={repository ? String(repository.id) : undefined} placeholder="Choose repository" searchLabel="Find a repository"
            disabled={unavailable || !available.length} shortcut
            options={available.map((repo) => ({ value: String(repo.id), label: repositoryLabel(repo.full_name), active: hasActivity(repo) }))}
            onChoose={(id) => navigate(repositoryPath(Number(id)))} />
        </>}
      </nav>
      <div className="ml-auto flex shrink-0 items-center gap-1 max-sm:min-h-14">
        <NotificationInbox key={user.id} userId={user.id} />
        <Button variant="ghost" size="icon" onClick={onToggleTheme} aria-label={themeLabel} tooltip={themeLabel}
          className="relative text-muted-foreground motion-reduce:transition-none pointer-coarse:size-11">
          <Sun aria-hidden="true" className="size-4 rotate-0 scale-100 transition-transform duration-200 ease-out dark:-rotate-90 dark:scale-0 motion-reduce:transition-none" />
          <Moon aria-hidden="true" className="absolute size-4 rotate-90 scale-0 transition-transform duration-200 ease-out dark:rotate-0 dark:scale-100 motion-reduce:transition-none" />
        </Button>
        <Button asChild variant="ghost" size="icon" className="text-muted-foreground pointer-coarse:size-11" tooltip="Settings">
          <Link to="/settings" aria-label="Settings" aria-current={route.pathname.startsWith("/settings") ? "page" : undefined}>
            <Settings aria-hidden="true" />
          </Link>
        </Button>
        <span aria-hidden="true" className="mx-1 h-5 w-px bg-border" />
        <AccountMenu user={user} onLogout={onLogout} signingOut={signingOut} />
      </div>
    </div>
    <WorkspaceProgress />
  </header>;
}
