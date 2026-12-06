import { GitPullRequest, List, LoaderCircle, ShieldAlert } from "lucide-react";
import { Link } from "react-router-dom";
import { useApi, type Repository, type Schema } from "../api";
import { useWorkspaceNavigation } from "../hooks/use-workspace-navigation";
import { Status } from "./common";
import { inlineLink, StatusCell, StatusStrip } from "./page-header";
import { SecurityGrade } from "./security-grade";
import { Button } from "./ui/button";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle, DialogTrigger } from "./ui/dialog";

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
      value={attention.length ? <>{plural(attention.length, "repository", "repositories")}<SecurityAttentionList repositories={attention} /></> : "All scans current"} />
  </StatusStrip></div>;
}

function SecurityAttentionList({ repositories }: { repositories: Repository[] }) {
  return <Dialog>
    <DialogTrigger asChild>
      <Button variant="ghost" size="icon-sm" className="text-muted-foreground" aria-label="Show repositories that need security attention" tooltip="Show repositories"><List /></Button>
    </DialogTrigger>
    <DialogContent className="max-h-[85dvh] overflow-y-auto">
      <DialogHeader>
        <DialogTitle>Security attention</DialogTitle>
        <DialogDescription>Missing, outdated, or low-grade scans.</DialogDescription>
      </DialogHeader>
      <ul aria-label="Repositories that need security attention" className="divide-y divide-border/70">
        {repositories.map((repository) => <li key={repository.id} className="flex items-center justify-between gap-3 py-3 text-sm">
          <Link to={`/security/repositories/${repository.id}`} className="min-w-0 font-medium wrap-anywhere hover:text-primary">{repository.full_name}</Link>
          <span className="flex shrink-0 items-center gap-2">
            {repository.security?.freshness === "outdated" && <Status value="outdated" label="Outdated" />}
            <SecurityGrade repositoryId={repository.id} summary={repository.security} />
          </span>
        </li>)}
      </ul>
    </DialogContent>
  </Dialog>;
}
