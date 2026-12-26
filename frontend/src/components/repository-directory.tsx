import { Link, Navigate, useLocation, useParams, useSearchParams } from "react-router-dom";
import { Bug, GitPullRequest, ShieldCheck } from "lucide-react";
import { accessLost, useApi, type Repository, type Schema } from "../api";
import { useWorkspaceNavigation } from "../hooks/use-workspace-navigation";
import { DataTable, TrendChart } from "./analytics-charts";
import { Empty, ErrorNotice, ListDate, Loading, PageTitle, Status } from "./common";
import { panel, StatusCell, StatusStrip } from "./page-header";
import { SecurityGrade } from "./security-grade";
import { Button } from "./ui/button";
import { securityAttention } from "./workspace-attention";
import { Repositories } from "../reviews";

const numberFormat = new Intl.NumberFormat();
const timezone = Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
// The analytics endpoint accepts at most 100 repository filters.
const ANALYTICS_REPOSITORY_LIMIT = 100;

export function RepositoryDirectory({ admin }: { admin: boolean }) {
  const { owner } = useParams();
  const [params] = useSearchParams();
  const { directory, loadedRepositories: repositories, organization } = useWorkspaceNavigation();
  if (!owner && (params.has("repo") || params.has("configure"))) return <Repositories admin={admin} />;
  if (directory.isPending) return <Loading />;
  const failure = directory.error && <div className="mb-4 space-y-3"><ErrorNotice error={directory.error} /><Button variant="outline" onClick={() => directory.refetch()}>Retry directory</Button></div>;
  if (failure && (!directory.data || accessLost(directory.error))) return failure;
  const items = owner ? repositories.filter((repo) => repo.full_name.split("/")[0].toLowerCase() === owner.toLowerCase()) : repositories;
  const context = owner ? items.find((repo) => repo.organization_context?.background)?.organization_context?.background : undefined;
  return <>
    {failure}
    <PageTitle title={owner ? `${organization ?? owner} repositories` : "Repositories"}>
      Pull requests, findings, and security grades across {owner ? "this organization" : "your repositories"}.
    </PageTitle>
    {context && <details className="-mt-2 mb-6 text-sm">
      <summary className="cursor-pointer font-medium text-muted-foreground">Organization context</summary>
      <p className="mt-2 whitespace-pre-wrap break-words text-muted-foreground">{context}</p>
    </details>}
    {items.length ? <RepositoryBoard repositories={items} scoped={!!owner} label={owner ? `Repositories in ${organization ?? owner}` : "Repositories"} /> : <Empty title={owner ? "No repositories available" : "Connect your first repository"}>
      {admin ? <>Connect repositories in <Link className="underline" to="/settings?tab=github">GitHub settings</Link>.</> : "Ask your administrator to connect a repository you can access on GitHub."}
    </Empty>}
  </>;
}

function RepositoryBoard({ repositories, scoped, label }: { repositories: Repository[]; scoped: boolean; label: string }) {
  // shortcut: organizations over the analytics filter limit skip the 30-day totals; add an organization scope to the API if that becomes common.
  const analyticsAvailable = !scoped || repositories.length <= ANALYTICS_REPOSITORY_LIMIT;
  const params = new URLSearchParams({ timezone });
  if (scoped) repositories.forEach((repo) => params.append("repo", String(repo.id)));
  const overview = useApi<Schema["AnalyticsOverview"]>(`/analytics/overview?${params}`, false, analyticsAvailable);
  const totals = accessLost(overview.error) ? undefined : overview.data;
  const openPrs = repositories.reduce((sum, repo) => sum + repo.open_prs, 0);
  const attention = repositories.filter(securityAttention);
  const grades = new Map<string, number>();
  for (const repo of repositories) {
    const grade = repo.security?.grade ?? (repo.security?.state === "not_scanned" || !repo.security ? "Unscanned" : "Unrated");
    grades.set(grade, (grades.get(grade) ?? 0) + 1);
  }
  const pending = analyticsAvailable && overview.isPending;
  const thirtyDays = (value: (data: Schema["AnalyticsOverview"]) => string) =>
    !analyticsAvailable ? `30-day totals cover up to ${ANALYTICS_REPOSITORY_LIMIT} repositories.` : pending ? "Loading…" : totals ? value(totals) : "30-day totals unavailable";
  return <>
    <div className="mb-6"><StatusStrip>
      <StatusCell label="Pull requests" icon={GitPullRequest} value={`${numberFormat.format(openPrs)} open`}>
        {thirtyDays((data) => `${numberFormat.format(data.reviewed_prs)} reviewed in the last 30 days`)}
      </StatusCell>
      <StatusCell label="Review findings" icon={Bug}
        value={totals ? `${numberFormat.format(totals.findings)} found` : <span className="text-sm font-normal text-muted-foreground">{pending ? "Loading…" : "Unavailable"}</span>}>
        {thirtyDays((data) => `${numberFormat.format(data.resolved)} resolved in the last 30 days`)}
      </StatusCell>
      <StatusCell label="Security" icon={ShieldCheck}
        value={attention.length ? `${numberFormat.format(attention.length)} need attention` : "All scans current"}>
        {[...grades].sort(([a], [b]) => a.localeCompare(b)).map(([grade, count]) => `${grade} ${numberFormat.format(count)}`).join(" · ")}
      </StatusCell>
    </StatusStrip></div>
    {overview.error && analyticsAvailable && <div className="mb-6"><ErrorNotice error={overview.error} title="Could not load 30-day activity" /></div>}
    {totals && <TrendChart title="Review activity" className="mb-6" description="Last 30 days. Runs are grouped by creation date; findings by first detection."
      data={totals.trend} keys={["runs", "findings"]} />}
    <div className={`${panel} rounded-xl px-4 pt-4 pb-1 sm:px-5`}><DataTable label={label} headings={["Repository", "Security", "Open PRs", "Last review", "Status"]} rows={repositories.map((repo) => [
      <Link key="name" to={`/repositories/${repo.id}/overview`} className="font-medium whitespace-nowrap hover:text-primary">{repo.full_name}</Link>,
      <span key="security" className="inline-flex flex-wrap items-center justify-end gap-1.5">
        {repo.security?.grade && repo.security.freshness === "outdated" && <Status value="outdated" label="Outdated" />}
        <SecurityGrade repositoryId={repo.id} summary={repo.security} />
      </span>,
      numberFormat.format(repo.open_prs),
      repo.latest_completed_review
        ? <Link key="review" to={`/runs/${repo.latest_completed_review.run_id}`} className="hover:text-primary"><ListDate value={repo.latest_completed_review.finished_at} /></Link>
        : <span key="review" className="text-muted-foreground">None</span>,
      repo.has_running_review ? <Status key="status" value="running" label="Reviewing" />
        : ["queued", "running", "blocked"].includes(repo.security?.latest_status ?? "") ? <Status key="status" value="running" label="Scanning" />
        : <Status key="status" value={repo.enabled ? "active" : "paused"} label={repo.enabled ? "Active" : "Paused"} />,
    ])} /></div>
  </>;
}

export function LegacyAnalytics() {
  const location = useLocation();
  const { directory, repositories } = useWorkspaceNavigation();
  const params = new URLSearchParams(location.search);
  const ids = [...new Set(params.getAll("repo"))];
  const repository = ids.length === 1 ? repositories.find((repo) => String(repo.id) === ids[0]) : undefined;
  if (directory.isPending) return <Loading />;
  params.delete("repo");
  return <Navigate to={repository ? `/repositories/${repository.id}/analytics${params.size ? `?${params}` : ""}${location.hash}` : "/repositories"} state={location.state} replace />;
}
