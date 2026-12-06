import { GitPullRequest, LoaderCircle, ShieldAlert } from "lucide-react";
import { Link } from "react-router-dom";
import { useApi, type Repository, type Schema } from "../api";
import { useWorkspaceNavigation } from "../hooks/use-workspace-navigation";
import { inlineLink, StatusCell, StatusStrip } from "./page-header";

const numberFormat = new Intl.NumberFormat();
const scanActive = (repository: Repository) => ["queued", "running", "blocked"].includes(repository.security?.latest_status ?? "");
const needsReviewFilters = "review=not_reviewed&review=outdated";
const plural = (count: number, one: string, many: string) => `${numberFormat.format(count)} ${count === 1 ? one : many}`;

/** Enabled repositories without a current scan, or with a D or F grade. Paused repositories are not scanned, so they are left out. */
export function securityAttention(repository: Repository) {
  const summary = repository.security;
  return repository.enabled && (!summary || summary.state === "not_scanned" || summary.freshness === "outdated"
    || ["D", "F"].includes(summary.grade ?? ""));
}

export function securityAttentionReason(repository: Repository) {
  const summary = repository.security;
  if (!summary || summary.state === "not_scanned") return "Not scanned";
  if (["D", "F"].includes(summary.grade ?? "")) return `Grade ${summary.grade}`;
  return "Outdated scan";
}

// What needs attention across every repository, above the inbox.
export function WorkspaceAttention() {
  const { repositories } = useWorkspaceNavigation();
  const needsReview = useApi<Pick<Schema["InboxOut"], "total">>(`/pulls?state=open&${needsReviewFilters}`, true);
  if (!repositories.length) return null;
  const reviewing = repositories.filter((repository) => repository.has_running_review).length;
  const scanning = repositories.filter(scanActive).length;
  const attention = repositories.filter(securityAttention);
  const needsReviewCount = needsReview.error ? undefined : needsReview.data?.total;
  return <div className="mb-6"><StatusStrip>
    <StatusCell label="Needs review" regionLabel="Needs review: open pull requests not reviewed or reviewed on an older commit" icon={GitPullRequest}
      value={needsReviewCount === undefined ? <span className="text-sm font-normal text-muted-foreground">{needsReview.isPending ? "Loading…" : "Unavailable"}</span>
        : plural(needsReviewCount, "pull request", "pull requests")}
      action={!!needsReviewCount && <Link className={inlineLink} to={`/?${needsReviewFilters}`}>Show them</Link>} />
    <StatusCell label="Running now" icon={LoaderCircle}
      value={reviewing || scanning ? [reviewing && `${numberFormat.format(reviewing)} reviewing`,
        scanning && `${numberFormat.format(scanning)} scanning`].filter(Boolean).join(" · ") : "Nothing running"}
      action={!!reviewing && <Link className={inlineLink} to="/?review=running&review=queued&review=blocked">Show running reviews</Link>} />
    <StatusCell label="Security attention" icon={ShieldAlert}
      value={attention.length ? plural(attention.length, "repository", "repositories") : "All scans current"}
      action={attention.length > 0 && <Link className={inlineLink} to="/repositories">View repositories</Link>}>
      {attention.length ? attention.slice(0, 3).map((repository, index) => <span key={repository.id} className="min-w-0 wrap-anywhere">
        <Link className="underline-offset-2 hover:underline" to={`/security/repositories/${repository.id}`}>{repository.full_name}</Link>
        {` (${securityAttentionReason(repository)})`}{index < Math.min(attention.length, 3) - 1 && ", "}
      </span>).concat(attention.length > 3 ? [<span key="more">and {numberFormat.format(attention.length - 3)} more</span>] : [])
        : "No enabled repository has an outdated scan or a D or F grade."}
    </StatusCell>
  </StatusStrip></div>;
}
