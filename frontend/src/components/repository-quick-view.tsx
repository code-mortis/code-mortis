import { ChevronRight, GitPullRequest, ShieldCheck, type LucideIcon } from "lucide-react";
import { useId, type ReactNode } from "react";
import { Link } from "react-router-dom";
import { useApi, type Repository, type Schema } from "../api";
import { date, Status } from "./common";
import { inlineLink, panel } from "./page-header";
import { SecurityGrade } from "./security-grade";

const numberFormat = new Intl.NumberFormat();
const scanDateFormat = new Intl.DateTimeFormat(undefined, { month: "short", day: "numeric" });
const heroNumber = "text-4xl leading-none font-semibold tracking-tight tabular-nums";
const heroLink = `${heroNumber} rounded-sm text-primary no-underline hover:text-primary/80 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring`;

export function RepositoryQuickView({ repository }: { repository: Repository }) {
  const { id, enabled, settings } = repository;
  const reviews = useApi<Schema["AnalyticsFindings"]>(`/analytics/findings?repo=${id}&all_time=true&status=open`);
  const reviewsPath = `/repositories/${id}`;
  const needsReviewFilters = "state=open&review=not_reviewed&review=outdated&strict_state=true";
  const needsReview = useApi<Pick<Schema["InboxOut"], "total">>(`${reviewsPath}/pulls?${needsReviewFilters}`);
  const needsReviewCount = needsReview.error ? undefined : needsReview.data?.total;
  const securityPath = `/security/repositories/${id}`;
  const security = useApi<Schema["SecurityRepositoryOut"]>(securityPath);
  const summary = security.error ? undefined : security.data?.summary;
  const counts = security.error ? undefined : security.data?.finding_state_counts;
  const openSeverities = security.error ? undefined : security.data?.open_finding_severity_counts;
  const lastCompletedScan = security.error ? undefined : security.data?.last_completed_scan_at;
  const outdatedGrade = summary?.grade && summary.freshness === "outdated";

  const policy = !enabled ? "Paused" : settings.automatic ? "Automatic" : "Manual only";

  return <div className="mb-6 grid gap-3.5 md:grid-cols-2">
    <QuickViewCard
      title="Reviews" icon={GitPullRequest} to={reviewsPath} linkLabel="View pull requests"
      hero={needsReviewCount === undefined ? <span>{needsReview.isPending ? "Loading pull requests…" : "PRs needing review unavailable"}</span> : <>
        <Link className={heroLink} to={`${reviewsPath}?${needsReviewFilters}`}
          aria-label={`${numberFormat.format(needsReviewCount)} ${needsReviewCount === 1 ? "PR" : "PRs"} needing review`}>
          {numberFormat.format(needsReviewCount)}
        </Link>
        {needsReviewCount === 1 ? "PR needing review" : "PRs needing review"}
      </>}
      details={[
        ["Open findings", reviews.error ? "Unavailable" : reviews.data ? numberFormat.format(reviews.data.total) : "Loading…"],
        ["Review policy", policy],
      ]}
    />
    <QuickViewCard
      title="Security" icon={ShieldCheck} to={securityPath} linkLabel="View security"
      badge={summary && <>
        <SecurityGrade showLabel showIcon={false} repositoryId={id} summary={summary} />
        {outdatedGrade && <Status value="outdated" label="Outdated" />}
      </>}
      hero={!counts ? <span>{security.isPending ? "Loading findings…" : "Finding count unavailable"}</span> : <>
        <Link className={heroLink} to={securityPath}
          aria-label={`${numberFormat.format(counts.open ?? 0)} open ${counts.open === 1 ? "finding" : "findings"}`}>
          {numberFormat.format(counts.open ?? 0)}
        </Link>
        {counts.open === 1 ? "open finding" : "open findings"}
      </>}
      details={[
        ["Priority findings", openSeverities ? <span className="flex flex-wrap justify-end gap-x-3 gap-y-1">
          {(["critical", "high"] as const).map((severity) => {
            const count = openSeverities[severity] ?? 0;
            return <Link key={severity} className={inlineLink} to={`${securityPath}?severity=${severity}`}
              aria-label={`${numberFormat.format(count)} open ${severity} ${count === 1 ? "finding" : "findings"}`}>
              {numberFormat.format(count)} {severity}
            </Link>;
          })}
        </span> : security.isPending ? "Loading…" : "Unavailable"],
        ["Latest completed scan", lastCompletedScan
          ? <time dateTime={lastCompletedScan} title={date(lastCompletedScan)}>{scanDateFormat.format(new Date(lastCompletedScan))}</time>
          : lastCompletedScan === null ? "Never" : security.isPending ? "Loading…" : "Unavailable"],
      ]}
    />
  </div>;
}

// Same soft panel, label and link styles as the repository status strips.
function QuickViewCard({ title, icon: Icon, to, linkLabel, badge, hero, details }: {
  title: string;
  icon: LucideIcon;
  to: string;
  linkLabel: string;
  badge?: ReactNode;
  hero: ReactNode;
  details: [string, ReactNode][];
}) {
  const heading = useId();
  return <section aria-labelledby={heading} className={`${panel} flex min-w-0 flex-col rounded-xl px-5 py-4`}>
    <div className="flex min-h-6 flex-wrap items-center justify-between gap-2">
      <h2 id={heading} className="flex items-center gap-1.5 text-xs font-medium text-muted-foreground">
        <Icon aria-hidden="true" className="size-3.5 shrink-0" />{title}
      </h2>
      {badge && <div className="flex flex-wrap items-center gap-1.5">{badge}</div>}
    </div>
    <p className="mt-2 flex min-h-11 flex-wrap items-baseline gap-x-2 text-sm text-muted-foreground">{hero}</p>
    <dl className="mt-3 space-y-1.5 text-[13px]">
      {details.map(([label, value]) => <div key={label} className="flex items-baseline justify-between gap-3">
        <dt className="text-muted-foreground">{label}</dt>
        <dd className="text-right font-medium wrap-anywhere">{value}</dd>
      </div>)}
    </dl>
    <Link to={to} className={`${inlineLink} mt-auto w-fit pt-4 text-sm`}>
      {linkLabel}<ChevronRight aria-hidden="true" className="size-3.5" />
    </Link>
  </section>;
}
