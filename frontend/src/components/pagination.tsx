import { ChevronLeft, ChevronRight } from "lucide-react";
import { ErrorNotice } from "./common";
import { Button } from "./ui/button";

export function Pagination({ page, pageSize, total, loading = false, error = null, onPageChange, onRetry, label, compact = false }: {
  page: number;
  pageSize: number;
  total: number;
  loading?: boolean;
  error?: Error | null;
  onPageChange: (page: number) => void;
  onRetry?: () => unknown;
  label: string;
  /** Arrow buttons and "1 / 8" for narrow places such as board columns. */
  compact?: boolean;
}) {
  const pages = Math.max(1, Math.ceil(total / pageSize));
  if (pages === 1 && page === 1 && !error) return null;
  const previous = { disabled: page <= 1, "aria-disabled": loading || page <= 1, onClick: () => { if (!loading) onPageChange(page - 1); } };
  const next = { disabled: page >= pages, "aria-disabled": loading || page >= pages, onClick: () => { if (!loading) onPageChange(page + 1); } };
  const disabledStyle = "aria-disabled:pointer-events-none aria-disabled:opacity-50";
  if (compact) return <div className="space-y-2 px-2 py-1.5" data-slot="pagination">
    <ErrorNotice error={error} />
    {error && onRetry && <Button variant="outline" size="sm" disabled={loading} onClick={() => onRetry()}>Retry {label}</Button>}
    {(pages > 1 || page > 1) && <nav aria-label={`${label} pagination`} aria-busy={loading} className="flex items-center justify-between gap-2">
      <Button variant="ghost" size="icon" className={disabledStyle} {...previous}><ChevronLeft aria-hidden="true" className="size-4" /><span className="sr-only">Previous {label}</span></Button>
      <span role="status" className="text-xs tabular-nums text-muted-foreground"><span className="sr-only">Page </span>{page}<span aria-hidden="true"> / </span><span className="sr-only"> of </span>{pages}</span>
      <Button variant="ghost" size="icon" className={disabledStyle} {...next}><span className="sr-only">Next {label}</span><ChevronRight aria-hidden="true" className="size-4" /></Button>
    </nav>}
  </div>;
  return <div className="space-y-2 px-4 py-3 sm:px-5" data-slot="pagination">
    <ErrorNotice error={error} />
    {error && onRetry && <Button variant="outline" size="sm" disabled={loading} onClick={() => onRetry()}>Retry {label}</Button>}
    {(pages > 1 || page > 1) && <nav aria-label={`${label} pagination`} aria-busy={loading} className="flex flex-wrap items-center justify-between gap-3">
      <div className="flex items-center gap-2">
        <Button variant="ghost" size="sm" className="aria-disabled:pointer-events-none aria-disabled:opacity-50" disabled={page <= 1} aria-disabled={loading || page <= 1} onClick={() => { if (!loading) onPageChange(page - 1); }}><ChevronLeft aria-hidden="true" className="size-4" />Previous<span className="sr-only"> {label}</span></Button>
        <Button variant="ghost" size="sm" className="aria-disabled:pointer-events-none aria-disabled:opacity-50" disabled={page >= pages} aria-disabled={loading || page >= pages} onClick={() => { if (!loading) onPageChange(page + 1); }}>Next<span className="sr-only"> {label}</span><ChevronRight aria-hidden="true" className="size-4" /></Button>
      </div>
      <span role="status" className="ml-auto text-xs tabular-nums text-muted-foreground">Page {page} of {pages} · {total} total</span>
    </nav>}
  </div>;
}
