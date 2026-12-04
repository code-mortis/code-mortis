import { Fragment } from "react";
import { Link, useLocation, useMatch } from "react-router-dom";
import { useApi, type Schema } from "../api";
import { getInboxReturn } from "../lib/inbox-filters";
import { getDetailPath, getRepositoryReturn } from "../lib/navigation";
import { isOrganizationSection, useWorkspaceNavigation } from "../hooks/use-workspace-navigation";
import { SidebarToggle, useOrganizationSidebar } from "./app-sidebar";
import { Button } from "./ui/button";
import {
  Breadcrumb, BreadcrumbEllipsis, BreadcrumbItem, BreadcrumbLink,
  BreadcrumbList, BreadcrumbPage, BreadcrumbSeparator,
} from "./ui/breadcrumb";
import {
  DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger,
} from "./ui/dropdown-menu";

export const breadcrumbActionsId = "breadcrumb-actions";

type Crumb ={ label: string; to: string; state?: { inbox: string | null; repository: string | null } };

export function AppBreadcrumb({ admin }: { admin: boolean }) {
  const { repository } = useWorkspaceNavigation();
  const organizationSidebar = useOrganizationSidebar(admin);
  const sidebar = !!repository || !!organizationSidebar;
  const route = useLocation();
  const path = route.pathname.replace(/\/$/, "") || "/";
  const params = new URLSearchParams(route.search);
  const inboxReturn = getInboxReturn(route.state);
  const repositoryReturn = getRepositoryReturn(route.state);
  const detailPath = getDetailPath(route.pathname);
  const detail = useApi<Pick<Schema["PRDetail"], "repository" | "pull_request">>(detailPath ?? "", false, !!detailPath);
  const securityScanRoute = useMatch("/security/scans/:scanId");
  const securityRepositoryRoute = useMatch("/security/repositories/:repositoryId");
  const securityPath = securityScanRoute ? `/security/scans/${securityScanRoute.params.scanId}`
    : securityRepositoryRoute ? `/security/repositories/${securityRepositoryRoute.params.repositoryId}` : null;
  const securityDetail = useApi<Pick<Schema["SecurityScanDetail"], "repository"> & Partial<Pick<Schema["SecurityScanDetail"], "scan">>>(securityPath ?? "", false, !!securityPath);
  const organizationRoute = useMatch("/organizations/:owner/:section");
  const overviewRoute = useMatch("/repositories/:repositoryId/overview");
  const analyticsRoute = useMatch("/repositories/:repositoryId/analytics");
  const codeGraphRoute = useMatch("/repositories/:repositoryId/code-graph");
  const chatRoute = useMatch("/repositories/:repositoryId/chat");
  const artifactsRoute = useMatch("/repositories/:repositoryId/chat/artifacts");
  const graphFileRoute = useMatch("/repositories/:repositoryId/code/file");
  const repositorySettingsRoute = useMatch("/repositories/:repositoryId/settings");
  const customRulesRoute = useMatch("/repositories/:repositoryId/custom-rules");
  const pullListRoute = useMatch("/repositories/:repositoryId");
  const pull = detail.error ? undefined : detail.data?.pull_request;
  const security = securityDetail.error ? undefined : securityDetail.data;
  const repo = detailPath ? (pull ? detail.data?.repository : undefined)
    : securityPath ? security?.repository : repository;
  const crumbs: Crumb[] = [];
  if (!repo || inboxReturn) crumbs.push({ label: "Inbox", to: inboxReturn ?? "/" });

  if (repo) {
    const repositoryPath = `/repositories/${repo.id}`;
    const search = new URLSearchParams(params);
    search.delete("tab");
    const listPath = repositoryPath + (search.size ? `?${search}` : "");
    const savedList = repositoryReturn?.split("?")[0] === repositoryPath ? repositoryReturn : null;
    const returnPath = pullListRoute ? listPath : savedList ?? (repositorySettingsRoute ? listPath : repositoryPath);
    const returnState = { inbox: inboxReturn, repository: returnPath };
    crumbs.push({ label: repo.full_name.split("/").at(-1) || repo.full_name, to: repositoryPath + "/overview", state: returnState });
    if (overviewRoute || analyticsRoute) {
      crumbs.push({ label: analyticsRoute ? "Analytics" : "Overview", to: path });
    } else if (chatRoute) {
      crumbs.push({ label: "Repository chat", to: path + route.search });
    } else if (artifactsRoute) {
      crumbs.push({ label: "Repository chat", to: repositoryPath + "/chat" }, { label: "Artifacts", to: path });
    } else if (codeGraphRoute || graphFileRoute) {
      crumbs.push({ label: "Code graph", to: repositoryPath + "/code-graph" });
      if (graphFileRoute) crumbs.push({ label: params.get("path")?.split("/").at(-1) || "Indexed file", to: path });
    } else if ((repositorySettingsRoute || customRulesRoute) && admin) {
      crumbs.push({ label: customRulesRoute ? "Custom rules" : "Repository settings", to: path });
    } else if (securityPath) {
      crumbs.push({ label: "Security", to: `/security/repositories/${repo.id}` });
      if (securityScanRoute) crumbs.push({ label: security?.scan?.head_sha ? `Scan · ${security.scan.head_sha.slice(0, 7)}` : "Security scan", to: path });
    } else {
      crumbs.push({ label: "Pull requests", to: returnPath, state: returnState });
      if (pull) crumbs.push({ label: `#${pull.number}`, to: `/pulls/${pull.id}`, state: returnState });
      if (path.startsWith("/runs/")) crumbs.push({ label: "Review run", to: path });
    }
  } else if (path === "/repositories" || pullListRoute || repositorySettingsRoute || customRulesRoute || overviewRoute || analyticsRoute || codeGraphRoute || chatRoute || artifactsRoute || graphFileRoute) {
    crumbs.push({ label: analyticsRoute ? "Analytics" : overviewRoute ? "Overview" : chatRoute ? "Repository chat" : artifactsRoute ? "Artifacts" : "Repositories", to: path });
  } else if (organizationRoute && isOrganizationSection(organizationRoute.params.section)) {
    const owner = organizationRoute.params.owner ?? "";
    const repositoriesPath = `/organizations/${encodeURIComponent(owner)}/repositories`;
    crumbs.push({ label: owner || "Repositories", to: repositoriesPath });
    const organizationPages: Record<string, string> = { "custom-rules": "Custom rules", settings: "Organization settings" };
    const page = organizationPages[organizationRoute.params.section ?? ""];
    if (page && admin) crumbs.push({ label: page, to: path });
  } else if (detailPath) {
    crumbs.push({ label: path.startsWith("/runs/") ? "Review run" : "Pull request", to: path });
  } else if (path.startsWith("/security")) {
    crumbs.push({ label: "Repositories", to: "/repositories" });
    if (securityRepositoryRoute || securityScanRoute) crumbs.push({ label: securityScanRoute ? "Security scan" : "Security", to: path });
  } else if (path === "/analytics") {
    crumbs.push({ label: "Analytics", to: path + route.search });
  } else if (path === "/mcp/authorize") {
    crumbs.push({ label: "Agent authorization", to: path + route.search });
  } else if (path.startsWith("/mcp/approvals/")) {
    crumbs.push({ label: "Review action", to: path });
  } else if (path === "/settings/api-tokens/new") {
    crumbs.push({ label: "Settings", to: "/settings" });
    crumbs.push({ label: "API tokens", to: "/settings?tab=api-tokens" });
    crumbs.push({ label: "New token", to: path });
  } else if (path === "/settings") {
    const tab = params.get("tab") === "appearance" || params.get("tab") === "mcp" || params.get("tab") === "api-tokens" || admin ? params.get("tab") : null;
    crumbs.push({ label: "Settings", to: "/settings" });
    const tabLabels = new Map([["api-tokens", "API tokens"], ["mcp", "MCP access"], ["github", "GitHub"], ["team", "Team"], ["appearance", "Appearance"]]);
    crumbs.push({ label: tabLabels.get(tab ?? "") ?? "AI connections", to: path + route.search });
  } else if (path !== "/") {
    crumbs.push({ label: "Page not found", to: path });
  }

  const current = crumbs.at(-1)!;
  const ancestors = crumbs.slice(0, -1);

  if (path === "/") return null;
  // The chat page scrolls the window, so its toolbar stays below the fixed header (same offset as the sidebar).
  const sticky = chatRoute ? "sticky top-14 z-10 -mt-4 bg-background pt-4 pb-3 mb-3" : "mb-6";
  // On phones a page toolbar marked data-replaces-breadcrumb (the focused code graph file) takes the crumbs' place.
  return <div className={`${sticky} flex min-w-0 items-center gap-2 max-sm:has-[[data-replaces-breadcrumb]]:[&>nav]:hidden ${sidebar ? "lg:min-h-9" : ""}`}>
    {sidebar && <SidebarToggle />}
    <Breadcrumb aria-label="Breadcrumb" className="min-w-0 flex-1">
      <BreadcrumbList className="flex-nowrap">
        {ancestors.map((crumb, index) => <Fragment key={crumb.to}>
          <BreadcrumbItem className={index === 0 ? "min-w-0" : "hidden min-w-0 sm:inline-flex"}>
            <BreadcrumbLink asChild className="truncate rounded-sm" title={crumb.label}>
              <Link to={crumb.to} state={crumb.state}>{crumb.label}</Link>
            </BreadcrumbLink>
          </BreadcrumbItem>
          <BreadcrumbSeparator className={index === 0 ? "shrink-0" : "hidden shrink-0 sm:block"} />
        </Fragment>)}
        {ancestors.length > 1 && <>
          <BreadcrumbItem className="sm:hidden">
            <DropdownMenu>
              <DropdownMenuTrigger asChild>
                <Button variant="ghost" size="icon" aria-label="Show breadcrumb ancestors" tooltip="Show more"><BreadcrumbEllipsis /></Button>
              </DropdownMenuTrigger>
              <DropdownMenuContent align="start" className="max-w-[calc(100vw-2rem)]">
                {ancestors.slice(1).map((crumb) => <DropdownMenuItem asChild key={crumb.to}>
                  <Link to={crumb.to} state={crumb.state} className="break-all">{crumb.label}</Link>
                </DropdownMenuItem>)}
              </DropdownMenuContent>
            </DropdownMenu>
          </BreadcrumbItem>
          <BreadcrumbSeparator className="shrink-0 sm:hidden" />
        </>}
        <BreadcrumbItem className={graphFileRoute ? "min-w-0" : "min-w-0 shrink-0"}>
          <BreadcrumbPage className="truncate font-medium" title={current.label}>{current.label}</BreadcrumbPage>
        </BreadcrumbItem>
      </BreadcrumbList>
    </Breadcrumb>
    {/* Pages render their own toolbar here with createPortal. */}
    <div id={breadcrumbActionsId} className="flex shrink-0 items-center gap-1 empty:hidden" />
  </div>;
}
