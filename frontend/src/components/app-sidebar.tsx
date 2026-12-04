import type { ReactNode } from "react";
import { Link, useLocation } from "react-router-dom";
import { ChartNoAxesCombined, FolderGit2, House, GitPullRequest, ListChecks, LoaderCircle, Sparkles, Network, Settings, ShieldCheck, X } from "lucide-react";
import { useWorkspaceNavigation } from "../hooks/use-workspace-navigation";
import { getInboxReturn } from "../lib/inbox-filters";
import { getRepositoryReturn } from "../lib/navigation";
import { Button } from "./ui/button";
import { Sidebar, SidebarContent, SidebarHeader, SidebarMenu, SidebarMenuButton, SidebarMenuItem, SidebarTrigger, useSidebar } from "./ui/sidebar";

export function SidebarToggle() {
  const { isMobile, open, openMobile } = useSidebar();
  return <SidebarTrigger
    className={`size-9 lg:fixed lg:top-[4.75rem] lg:z-10 lg:size-7 lg:bg-background lg:transition-[left] lg:duration-200 lg:ease-linear motion-reduce:transition-none ${open ? "lg:left-[calc(var(--sidebar-width)+0.125rem)]" : "lg:left-0.5"}`}
    aria-label={isMobile ? "Open navigation" : open ? "Hide sidebar" : "Show sidebar"}
    aria-expanded={isMobile ? openMobile : open} aria-controls="workspace-navigation" />;
}

// Organization pages have their own sections only for administrators; members see just the repository list.
export function useOrganizationSidebar(admin: boolean) {
  const { organization, organizationSection } = useWorkspaceNavigation();
  return admin && organizationSection ? organization : undefined;
}

function OrganizationSidebar({ organization, section }: { organization: string; section?: string }) {
  const { setOpenMobile } = useSidebar();
  const base = `/organizations/${encodeURIComponent(organization)}`;
  const items = [
    { key: "repositories", label: "Repositories", path: base + "/repositories", icon: FolderGit2 },
    { key: "custom-rules", label: "Custom rules", path: base + "/custom-rules", icon: ListChecks },
    { key: "settings", label: "Organization settings", path: base + "/settings", icon: Settings },
  ];
  return <SidebarFrame label="Organization sections">
    <SidebarMenu>
      {items.map(({ key, label, path, icon: Icon }) => <SidebarMenuItem key={key}>
        <SidebarMenuButton asChild isActive={section === key} className="h-10">
          <Link to={path} aria-current={section === key ? "page" : undefined} onClick={() => setOpenMobile(false)}>
            <Icon aria-hidden="true" /><span className="flex-1">{label}</span>
          </Link>
        </SidebarMenuButton>
      </SidebarMenuItem>)}
    </SidebarMenu>
  </SidebarFrame>;
}

function SidebarFrame({ label, children }: { label: string; children: ReactNode }) {
  const { setOpenMobile } = useSidebar();
  return <Sidebar collapsible="offcanvas" className="top-14 h-[calc(100svh-3.5rem)]">
    <SidebarHeader className="items-end px-4 py-2 lg:hidden">
      <Button variant="ghost" size="icon" className="size-9" aria-label="Close navigation" onClick={() => setOpenMobile(false)}><X /></Button>
    </SidebarHeader>
    <SidebarContent className="p-2">
      <nav id="workspace-navigation" aria-label={label} className="flex flex-1 flex-col">{children}</nav>
    </SidebarContent>
  </Sidebar>;
}

export function AppSidebar({ admin }: { admin: boolean }) {
  const { repository, section, organizationSection } = useWorkspaceNavigation();
  const organization = useOrganizationSidebar(admin);
  const route = useLocation();
  const { setOpenMobile } = useSidebar();
  if (!repository) return organization ? <OrganizationSidebar organization={organization} section={organizationSection} /> : null;
  const base = `/repositories/${repository.id}`;
  const repositoryReturn = getRepositoryReturn(route.state);
  const inbox = getInboxReturn(route.state);
  const search = new URLSearchParams(route.search);
  search.delete("tab");
  const listPath = base + (search.size ? `?${search}` : "");
  const savedList = repositoryReturn?.split("?")[0] === base ? repositoryReturn : null;
  const pullPath = route.pathname.replace(/\/+$/, "") === base ? listPath
    : savedList ?? (section === "settings" ? listPath : base);
  const running = ["queued", "running", "blocked"].includes(repository.security?.latest_status ?? "");
  // Daily work first, exploration next, configuration at the bottom.
  const items = [
    { key: "overview", label: "Overview", path: base + "/overview", icon: House },
    { key: "pulls", label: "Pull requests", path: pullPath, icon: GitPullRequest },
    { key: "security", label: "Security", path: `/security/repositories/${repository.id}`, icon: ShieldCheck },
  ];
  const explore = [
    { key: "repository-chat", label: "Repository chat", path: base + "/chat", icon: Sparkles },
    { key: "code-graph", label: "Code graph", path: base + "/code-graph", icon: Network },
    { key: "analytics", label: "Analytics", path: base + "/analytics", icon: ChartNoAxesCombined },
  ];
  const settings = admin ? [
    { key: "custom-rules", label: "Custom rules", path: base + "/custom-rules", icon: ListChecks },
    { key: "settings", label: "Repository settings", path: base + "/settings", icon: Settings },
  ] : [];
  const menu = (entries: typeof items, className?: string) => <SidebarMenu className={className}>
    {entries.map(({ key, label, path, icon: Icon }) => <SidebarMenuItem key={key}>
      <SidebarMenuButton asChild isActive={section === key} className="h-10">
        <Link to={path} state={{ inbox, repository: pullPath }} aria-label={key === "security" && running ? "Security, scan running" : undefined} aria-current={section === key ? "page" : undefined} onClick={() => setOpenMobile(false)}>
          <Icon aria-hidden="true" /><span className="flex-1">{label}</span>
          {((key === "security" && running) || (key === "pulls" && repository.has_running_review)) && <LoaderCircle aria-hidden="true" className="size-3 text-primary motion-safe:animate-spin" />}
        </Link>
      </SidebarMenuButton>
    </SidebarMenuItem>)}
  </SidebarMenu>;
  return <SidebarFrame label="Repository sections">
    {menu(items)}
    {menu(explore, "mt-1")}
    {settings.length > 0 && menu(settings, "mt-auto pt-4")}
  </SidebarFrame>;
}
