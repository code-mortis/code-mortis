from collections import defaultdict
from datetime import UTC

from sqlalchemy import and_, case, false, or_, select

from code_mortis.models import CustomReviewRule, Installation, Repository
from code_mortis.schemas.common import StoredReviewRule

# Broader scopes run first, so repository rules have the last word.
SCOPE_ORDER = case({"workspace": 0, "organization": 1, "repository": 2}, value=CustomReviewRule.scope)


def record(row):
    return StoredReviewRule.model_validate({
        **row.definition, "rule_id": row.rule_id,
        "created_at": row.created_at.astimezone(UTC) if row.created_at is not None else None,
        "updated_at": row.updated_at.astimezone(UTC) if row.updated_at is not None else None,
    })


def repository_rows(db, repository_ids):
    if not repository_ids:
        return []
    return db.scalars(select(CustomReviewRule).where(
        CustomReviewRule.scope == "repository", CustomReviewRule.repository_id.in_(repository_ids),
    ).order_by(CustomReviewRule.repository_id, CustomReviewRule.position)).all()


def organization_rows(db, account_id):
    return db.scalars(select(CustomReviewRule).where(
        CustomReviewRule.scope == "organization", CustomReviewRule.account_id == account_id,
    ).order_by(CustomReviewRule.position)).all()


def by_repository(db, repository_ids):
    grouped = defaultdict(list)
    for row in repository_rows(db, repository_ids):
        grouped[row.repository_id].append(record(row))
    return grouped


def account_id(db, repository_id):
    return db.scalar(select(Installation.account_id).join(Repository, Repository.installation_id == Installation.id)
                     .where(Repository.id == repository_id))


def effective(db, repository_id, *, repository_draft=None):
    """Return the rules a review applies, in order, with the scope of each rule."""
    account = account_id(db, repository_id)
    shared = or_(
        CustomReviewRule.scope == "workspace",
        and_(CustomReviewRule.scope == "organization", CustomReviewRule.account_id == account) if account else false(),
    )
    scope = or_(shared, CustomReviewRule.repository_id == repository_id) if repository_draft is None else shared
    rows = db.scalars(select(CustomReviewRule).where(scope).order_by(SCOPE_ORDER, CustomReviewRule.position)).all()
    records = [record(row) for row in rows]
    sources = [row.scope for row in rows]
    if repository_draft is not None:
        return [*records, *repository_draft], [*sources, *["repository"] * len(repository_draft)]
    return records, sources
