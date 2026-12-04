from sqlalchemy import String, and_, case, cast, func, or_, select, true
from sqlalchemy.orm import Session

from code_mortis.models import Finding, PullRequest, Repository, ReviewRun, review_publishing
from code_mortis.schemas.common import (
    LIST_PAGE_SIZE,
    InboxFilters,
    InboxOut,
    InboxPage,
    InboxPullOut,
    InboxRepository,
)


def list_pulls(db: Session, repositories: list[Repository], filters: InboxFilters, *, strict_state: bool = False) -> InboxOut:
    permitted = [repo.id for repo in repositories]
    requested = set(filters.repo)
    selected = [repo_id for repo_id in permitted if not requested or repo_id in requested]
    visibility = [] if filters.visibility == "all" else [PullRequest.ignored.is_(filters.visibility == "ignored")]
    current = and_(ReviewRun.head_sha == PullRequest.head_sha, ReviewRun.base_sha == PullRequest.base_sha)
    runs = select(
        ReviewRun.pr_id, ReviewRun.id.label("run_id"),
        case((review_publishing(), "running"), else_=ReviewRun.status).label("status"),
        ReviewRun.publication, ReviewRun.publication_error, current.label("current"),
        func.bool_or(or_(ReviewRun.status == "running", review_publishing())).over(
            partition_by=ReviewRun.pr_id,
        ).label("has_running_review"),
        func.row_number().over(
            partition_by=ReviewRun.pr_id,
            order_by=(
                case((current, 0), else_=1),
                case((or_(ReviewRun.status.in_(["running", "queued", "blocked"]), review_publishing()), 0), else_=1),
                ReviewRun.created_at.desc(), ReviewRun.id.desc(),
            ),
        ).label("rank"),
    ).join(PullRequest, PullRequest.id == ReviewRun.pr_id).where(
        PullRequest.repository_id.in_(selected)
    ).cte("inbox_runs")
    findings = select(Finding.pr_id, func.count().label("open_findings")).join(
        PullRequest, PullRequest.id == Finding.pr_id
    ).where(PullRequest.repository_id.in_(selected), Finding.status == "open").group_by(
        Finding.pr_id
    ).cte("inbox_findings")
    review_status = case(
        (runs.c.run_id.is_(None), "not_reviewed"),
        (runs.c.current.is_(False), "outdated"),
        else_=runs.c.status,
    )
    has_running_review = func.coalesce(runs.c.has_running_review, False)
    group = case(
        (has_running_review, "active"),
        (PullRequest.state == "merged", "merged"),
        (PullRequest.state == "closed", "closed"),
        else_="active",
    )
    base = select(
        PullRequest.id, PullRequest.repository_id, Repository.full_name.label("repository_name"),
        PullRequest.number, PullRequest.title, PullRequest.author, PullRequest.state,
        PullRequest.draft, PullRequest.ignored, PullRequest.fork, PullRequest.head_ref, PullRequest.created_at, PullRequest.updated_at, review_status.label("review_status"),
        has_running_review.label("has_running_review"),
        runs.c.run_id, runs.c.publication, runs.c.publication_error,
        func.coalesce(findings.c.open_findings, 0).label("open_findings"), group.label("group"),
    ).join(Repository, Repository.id == PullRequest.repository_id).outerjoin(
        runs, and_(runs.c.pr_id == PullRequest.id, runs.c.rank == 1)
    ).outerjoin(findings, findings.c.pr_id == PullRequest.id).where(
        PullRequest.repository_id.in_(selected), *visibility,
    ).cte("inbox_base")
    conditions = []
    if filters.review:
        conditions.append(or_(base.c.review_status.in_(filters.review),
                              and_("running" in filters.review, base.c.has_running_review)))
    if filters.author:
        conditions.append(func.lower(base.c.author).in_([value.lower() for value in filters.author]))
    if filters.findings:
        conditions.append(base.c.open_findings > 0 if filters.findings == "open" else base.c.open_findings == 0)
    if query := filters.q.strip():
        predicates = [
            base.c.title.icontains(query, autoescape=True),
            base.c.head_ref.icontains(query, autoescape=True),
            base.c.repository_name.icontains(query, autoescape=True),
        ]
        if author_query := query.lstrip("@"):
            predicates.append(base.c.author.icontains(author_query, autoescape=True))
        if number_query := query.lstrip("#"):
            predicates.append(cast(base.c.number, String) == number_query)
        conditions.append(or_(*predicates))
    # State facets describe the list before state filtering. Group totals and repository counts describe the filtered list.
    state_counts = {state: 0 for state in ["open", "merged", "closed"]}
    state_matches = true()
    count = matched_count = func.count()
    all_states = "all" in filters.state
    if not all_states:
        state_matches = base.c.state.in_(filters.state)
        if not strict_state:
            state_matches = or_(state_matches, base.c.has_running_review)
        matched_count = count.filter(state_matches)
    facets = (base.c.repository_id, base.c.state, base.c.group)
    totals, matched_repositories = {}, set()
    for repo_id, state, name, total, matched in db.execute(
        select(*facets, count, matched_count).where(*conditions).group_by(*facets)
    ):
        state_counts[state] = state_counts.get(state, 0) + total
        if matched:
            totals[name] = totals.get(name, 0) + matched
            matched_repositories.add(repo_id)
    filtered = select(base).where(*conditions, state_matches).cte("inbox_filtered")
    states = {"open", "merged", "closed"} if all_states else set(filters.state)
    enabled = [name for name, state in [
        ("active", "open"), ("merged", "merged"), ("closed", "closed")
    ] if state in states or (name == "active" and totals.get(name, 0))]
    if filters.group == "all":
        enabled = ["all"]
    sort_column = {
        "created_at": filtered.c.created_at, "updated_at": filtered.c.updated_at,
        "title": func.lower(filtered.c.title), "repository": func.lower(filtered.c.repository_name),
        "author": func.lower(filtered.c.author),
    }[filters.ordering.removeprefix("-")]
    order = sort_column.desc() if filters.ordering.startswith("-") else sort_column.asc()
    pages = []
    for name in enabled:
        if filters.group and name != filters.group:
            continue
        total = sum(totals.values()) if name == "all" else totals.get(name, 0)
        page = min(filters.page if filters.group else 1, max(1, (total + LIST_PAGE_SIZE - 1) // LIST_PAGE_SIZE))
        items = db.execute(select(filtered).where(True if name == "all" else filtered.c.group == name).order_by(
            case((filtered.c.has_running_review, 0),
                 (and_(filtered.c.group == "active", filtered.c.review_status == "queued"), 1), else_=2),
            order.nulls_last(), filtered.c.id.desc(),
        ).offset((page - 1) * LIST_PAGE_SIZE).limit(LIST_PAGE_SIZE)).mappings()
        pages.append(InboxPage(
            group=name, items=[InboxPullOut.model_validate(row) for row in items],
            total=total, page=page, has_more=page * LIST_PAGE_SIZE < total,
        ))
    author_counts = db.execute(select(PullRequest.author, func.count())
        .where(PullRequest.repository_id.in_(permitted), *visibility)
        .group_by(PullRequest.author).order_by(PullRequest.author)).all()
    return InboxOut(
        groups=pages, total=sum(totals.values()),
        repository_count=len(matched_repositories),
        registered_total=sum(count for _, count in author_counts),
        repositories=[InboxRepository(id=repo.id, full_name=repo.full_name) for repo in repositories],
        authors=[author for author, _ in author_counts],
        state_counts=state_counts,
    )
