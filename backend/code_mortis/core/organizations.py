"""Organization defaults keyed by GitHub account ID.

Templates are copied into a repository when it is first synchronized, or when an
administrator applies them to existing repositories. Repositories keep their own
copy, so later template changes never alter saved repository settings silently.
"""

from datetime import UTC

from fastapi import HTTPException
from sqlalchemy import case, func, select
from sqlalchemy.dialects.postgresql import insert

from code_mortis.core import file_policy
from code_mortis.core.db import uid
from code_mortis.models import (
    AnalysisAttempt,
    AnalysisPlan,
    AnalysisTask,
    Connection,
    Installation,
    OrganizationSettings,
    OrganizationUsageAlert,
    Repository,
)
from code_mortis.schemas.common import (
    OrganizationChatDefaults,
    OrganizationReviewDefaults,
    OrganizationScanDefaults,
)


def find(db, owner, *, lock=False):
    """Return the newest active, connected installation for a GitHub login."""
    installation = db.scalars(select(Installation).where(
        func.lower(Installation.account) == owner.lower(), Installation.active.is_(True),
        Installation.archived.is_(False), Installation.account_id.is_not(None),
    ).order_by(Installation.id.desc())).first()
    if installation is None:
        raise HTTPException(404, "Organization not found or its installation is inactive.")
    if lock:
        # Serialize organization writes for the account across all of its installations.
        db.scalars(select(Installation).where(Installation.account_id == installation.account_id)
                   .order_by(Installation.id).with_for_update()).all()
    return installation


def defaults(row):
    """Validated templates; absent keys take the same defaults as a new repository."""
    return (
        OrganizationReviewDefaults.model_validate(row.review if row else {}),
        OrganizationScanDefaults.model_validate(row.scan if row else {}),
        OrganizationChatDefaults.model_validate(row.chat if row else {}),
    )


def usable_connection(db, connection_id):
    connection = db.get(Connection, connection_id) if connection_id else None
    return connection if connection and connection.kind == "api" else None


def template_changes(db, row, repo):
    """Describe each repository value that the organization template would replace."""
    review, scan, chat = defaults(row)
    connection = usable_connection(db, row.connection_id)
    changes = []
    if connection:
        if repo.connection_id != connection.id:
            changes.append(("connection_id", repo.connection_id, connection.id))
        review_values = review.model_dump()
    else:
        # A model belongs to a connection; without a default connection keep the repository model.
        review_values = review.model_dump(exclude={"model"})
    for section, saved, values in (
        ("settings", repo.settings or {}, review_values),
        ("scan_settings", repo.scan_settings or {}, scan.model_dump()),
        ("chat_settings", repo.chat_settings or {}, chat.model_dump()),
    ):
        for key, value in values.items():
            if saved.get(key, _repository_default(section, key)) != value:
                changes.append((f"{section}.{key}", saved.get(key, _repository_default(section, key)), value))
    return changes


def apply_template(db, row, repo):
    """Copy the organization template into one repository and return what changed."""
    changes = template_changes(db, row, repo)
    updates = {"settings": {}, "scan_settings": {}, "chat_settings": {}}
    for field, _before, after in changes:
        if field == "connection_id":
            repo.connection_id = after
        else:
            section, key = field.split(".", 1)
            updates[section][key] = after
    for section, values in updates.items():
        if values:
            setattr(repo, section, {**(getattr(repo, section) or {}), **values})
    return changes


def seed_new_repository(db, repo, account_id):
    """Give a newly synchronized repository its organization template. Reviews stay off."""
    repo.settings = {"second_pass": OrganizationReviewDefaults().second_pass}
    row = db.get(OrganizationSettings, account_id) if account_id else None
    if row is not None:
        apply_template(db, row, repo)
        repo.organization_context = context_of(row)


def context_of(row):
    """The organization values that add to repository exclusions and background."""
    return {"exclusions": row.exclusions, "background": row.background} if row and (row.exclusions or row.background) else {}


def effective_settings(repo):
    return file_policy.effective_settings(repo)


def execution_context(repo):
    """Exclusions and background to place in an immutable run snapshot after settings validation."""
    effective = effective_settings(repo)
    return {"exclusions": effective["exclusions"], "background": effective["background"]}


def refresh_repository_context(db, repo, account_id, *, row=None):
    """Store the current organization context on a repository; refresh its graph when its policy changes."""
    from code_mortis.code_graph import service as graphs
    from code_mortis.code_graph import store

    row = row if row is not None else (db.get(OrganizationSettings, account_id) if account_id else None)
    context = context_of(row)
    if (repo.organization_context or {}) == context:
        return False
    before = store.policy(repo)
    repo.organization_context = context
    if repo.id is not None and before != store.policy(repo):
        graphs.schedule_refresh(db, repo.id, retry=True)
    return True


def account_repositories(db, account_id, *, active_only=True):
    query = select(Repository).join(Installation, Installation.id == Repository.installation_id).where(
        Installation.account_id == account_id)
    if active_only:
        query = query.where(Installation.active.is_(True), Repository.active.is_(True))
    return db.scalars(query.order_by(Repository.full_name)).all()


def _repository_default(section, key):
    from code_mortis.schemas.common import ChatSettings, RepoSettings, ScanSettings

    model = {"settings": RepoSettings, "scan_settings": ScanSettings, "chat_settings": ChatSettings}[section]
    return model.model_fields[key].get_default(call_default_factory=True)


BUDGET_THRESHOLDS = (80, 100)


def month_start(at):
    """Budgets use calendar months in UTC."""
    return at.astimezone(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def monthly_usage(db, account_ids, start):
    """Tokens that Mortis engine attempts used since `start`, by account.

    Every engine workflow records attempts: reviews, summaries, scans, chat and context generation.
    Unknown usage counts its reservation, so a warning errs toward appearing early.
    """
    if not account_ids:
        return {}
    tokens = case(
        (AnalysisAttempt.usage_state == "known", AnalysisAttempt.usage_tokens),
        (AnalysisAttempt.usage_state.in_(("unknown", "unknown_acknowledged")), AnalysisAttempt.reserved_tokens),
        else_=0,
    )
    rows = db.execute(
        select(Installation.account_id, func.coalesce(func.sum(tokens), 0))
        .select_from(AnalysisAttempt)
        .join(AnalysisTask, AnalysisTask.id == AnalysisAttempt.task_id)
        .join(AnalysisPlan, AnalysisPlan.id == AnalysisTask.plan_id)
        .join(Repository, Repository.id == AnalysisPlan.repository_id)
        .join(Installation, Installation.id == Repository.installation_id)
        .where(Installation.account_id.in_(account_ids), AnalysisAttempt.started_at >= start)
        .group_by(Installation.account_id)
    ).all()
    return {account: int(total) for account, total in rows}


def record_budget_alerts(db, at):
    """Record one warning per account, month and crossed threshold. Runs are never stopped."""
    start = month_start(at)
    rows = db.scalars(select(OrganizationSettings).where(OrganizationSettings.monthly_token_cap.is_not(None))).all()
    usage = monthly_usage(db, [row.account_id for row in rows], start)
    recorded = 0
    for row in rows:
        used = usage.get(row.account_id, 0)
        for threshold in BUDGET_THRESHOLDS:
            if used * 100 >= row.monthly_token_cap * threshold:
                result = db.execute(insert(OrganizationUsageAlert).values(
                    id=uid(), account_id=row.account_id, month=start.date(), threshold=threshold,
                    tokens=used, token_cap=row.monthly_token_cap,
                ).on_conflict_do_nothing(index_elements=["account_id", "month", "threshold"])
                    .returning(OrganizationUsageAlert.id))
                recorded += result.first() is not None
    return recorded
