from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import Session

from code_mortis.core.ordering import list_order, sort_snapshots
from code_mortis.models import AnalysisPlan, AnalysisTask, ReviewCandidate, ReviewRun
from code_mortis.reviews import assessment
from code_mortis.schemas.common import CandidateFilters, CandidateOut, CandidatePage


def found(db: Session, run: ReviewRun) -> list[CandidateOut]:
    """Validated analysis comments from saved tasks, shown until save_analysis registers candidates."""
    plan_id, claim = run.progress.get("analysis_plan_id"), run.progress.get("execution")
    if (not plan_id or not claim or run.progress.get("analysis_saved") or run.cancel_requested
            or run.status not in {"queued", "running", "blocked"} or not assessment.enabled(run)):
        return []
    # Load only the comments, not whole task results, because active runs poll this.
    rows = db.execute(select(AnalysisTask.id, AnalysisTask.result["comments"]).join(AnalysisPlan).where(
        # A resumed run keeps the old plan ID until its new job saves a plan; show only the current job's plan.
        AnalysisPlan.id == plan_id, AnalysisPlan.run_id == run.id, AnalysisPlan.job_id == claim.rpartition(":")[0],
        AnalysisTask.stage == "analysis", AnalysisTask.status == "completed",
        AnalysisTask.result["kind"].as_string() == "final",
    ).order_by(AnalysisTask.id))
    items = [CandidateOut(id=f"found:{task_id}:{index}", snapshot=comment, status="found", result=None,
                          finding_id=None, is_new=False, error=None)
             for task_id, comments in rows if isinstance(comments, list)
             for index, comment in enumerate(comments) if isinstance(comment, dict)]
    # shortcut: path order, not plan order; the saved candidates take plan positions after analysis.
    return sorted(items, key=lambda item: (str(item.snapshot.get("path", "")), item.snapshot.get("start_line") or 0))


def found_revision(items: list[CandidateOut]) -> int:
    # Saved tasks only add comments, so the count changes whenever the list does; negative never meets a saved revision.
    return -len(items)


def found_page(items: list[CandidateOut], filters: CandidateFilters, revision: int) -> CandidatePage:
    def count(key):
        return {value: sum(item.snapshot.get(key) == value for item in items)
                for value in dict.fromkeys(item.snapshot.get(key) for item in items) if value}
    severity_counts = dict.fromkeys(["critical", "high", "medium", "low"], 0)
    severity_counts.update({key: value for key, value in count("severity").items() if key in severity_counts})
    query = filters.q.strip().casefold()
    matches = [item for item in items
               if (not filters.outcome or "pending" in filters.outcome)
               and (not filters.severity or item.snapshot.get("severity") in filters.severity)
               and (not filters.category or item.snapshot.get("category") in filters.category)
               and (not query or any(query in str(item.snapshot.get(key) or "").casefold()
                                     for key in ["content", "path", "category"]))]
    field = filters.ordering.removeprefix("-")
    ordering = filters.ordering if field in {"severity", "path"} else filters.ordering.replace(field, "position")
    matches = sort_snapshots(matches, ordering, lambda item: item.snapshot)
    size = filters.page_size
    page = min(filters.page, max(1, (len(matches) + size - 1) // size))
    return CandidatePage(
        items=matches[(page - 1) * size:page * size], total=len(matches), registered_total=len(items),
        outcome_counts={**dict.fromkeys(["new", "merged", "repeated", "rejected", "withheld"], 0), "pending": len(items)},
        severity_counts=severity_counts, category_counts=count("category"),
        revision=revision, page=page, page_size=size, has_more=page * size < len(matches),
    )


def list_candidates(db: Session, run: ReviewRun, filters: CandidateFilters) -> CandidatePage:
    revision = run.progress.get("assessment_revision", 0)
    if early := found(db, run):
        return found_page(early, filters, found_revision(early))
    scope = ReviewCandidate.run_id == run.id
    outcome = case(
        (ReviewCandidate.duplicate_of.is_not(None), "merged"),
        (ReviewCandidate.finding_id.is_not(None) & ReviewCandidate.is_new, "new"),
        (ReviewCandidate.finding_id.is_not(None), "repeated"),
        (ReviewCandidate.result["verdict"].as_string() == "rejected", "rejected"),
        (ReviewCandidate.status.in_(["queued", "running"]), "pending"),
        else_="withheld",
    )
    counts = dict.fromkeys(["new", "merged", "repeated", "rejected", "withheld", "pending"], 0)
    counts.update(dict(db.execute(select(outcome, func.count()).where(scope).group_by(outcome)).all()))
    severity = ReviewCandidate.snapshot["severity"].as_string()
    severity_counts = dict.fromkeys(["critical", "high", "medium", "low"], 0)
    severity_counts.update({key: count for key, count in db.execute(
        select(severity, func.count()).where(scope).group_by(severity)
    ) if key in severity_counts})
    category = ReviewCandidate.snapshot["category"].as_string()
    category_counts = {key: count for key, count in db.execute(
        select(category, func.count()).where(scope).group_by(category)
    ) if key}
    conditions = [scope]
    if filters.outcome:
        conditions.append(outcome.in_(filters.outcome))
    if filters.severity:
        conditions.append(severity.in_(filters.severity))
    if filters.category:
        conditions.append(category.in_(filters.category))
    if query := filters.q.strip():
        conditions.append(or_(*[
            ReviewCandidate.snapshot[key].as_string().icontains(query, autoescape=True)
            for key in ["content", "path", "category"]
        ]))
    total = db.scalar(select(func.count()).select_from(ReviewCandidate).where(*conditions))
    size = filters.page_size
    page = min(filters.page, max(1, (total + size - 1) // size))
    items = db.scalars(select(ReviewCandidate).where(*conditions).order_by(
        *list_order(filters.ordering, {"position": ReviewCandidate.position, "created_at": ReviewCandidate.created_at,
            "finished_at": ReviewCandidate.finished_at, "severity": severity, "path": ReviewCandidate.snapshot["path"].as_string()},
            ReviewCandidate.position, ReviewCandidate.id),
    ).offset((page - 1) * size).limit(size))
    return CandidatePage(
        items=[CandidateOut.model_validate(item) for item in items], total=total,
        registered_total=sum(counts.values()), outcome_counts=counts, severity_counts=severity_counts,
        category_counts=category_counts,
        revision=revision, page=page, page_size=size, has_more=page * size < total,
    )
