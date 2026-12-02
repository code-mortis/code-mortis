from typing import Annotated

from fastapi import APIRouter, HTTPException, Path
from sqlalchemy import func, select

from code_mortis.api.dependencies import DB, SESSION_ADMIN
from code_mortis.core.db import now, uid
from code_mortis.models import CustomReviewRule, Installation
from code_mortis.reviews import rules
from code_mortis.schemas.common import (
    REVIEW_RULE_LIMIT,
    OrganizationReviewRules,
    ReviewRulesUpdate,
    StoredReviewRule,
)

router = APIRouter()
Owner = Annotated[str, Path(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?$")]


def organization(db, owner, *, lock=False):
    """Find the GitHub account of an active, connected installation by its login."""
    query = select(Installation).where(
        func.lower(Installation.account) == owner.lower(), Installation.active.is_(True),
        Installation.archived.is_(False), Installation.account_id.is_not(None),
    ).order_by(Installation.id.desc())
    installation = db.scalars(query).first()
    if installation is None:
        raise HTTPException(404, "Organization not found or its installation is inactive.")
    if lock:
        # Serialize rule writes for the account across all of its installations.
        db.scalars(select(Installation).where(Installation.account_id == installation.account_id)
                   .order_by(Installation.id).with_for_update()).all()
    return installation


@router.get("/organizations/{owner}/review-rules", response_model=OrganizationReviewRules)
def organization_review_rules(owner: Owner, db: DB, user: SESSION_ADMIN):
    installation = organization(db, owner)
    return OrganizationReviewRules(account=installation.account, rules=[
        rules.record(row) for row in rules.organization_rows(db, installation.account_id)
    ])


@router.put("/organizations/{owner}/review-rules", response_model=list[StoredReviewRule])
def update_organization_review_rules(owner: Owner, body: ReviewRulesUpdate, db: DB, user: SESSION_ADMIN):
    installation = organization(db, owner, lock=True)
    rows = rules.organization_rows(db, installation.account_id)
    records = [rules.record(row) for row in rows]
    if records != body.expected_rules:
        raise HTTPException(409, "Review rules changed while you were editing. Reload the rules and try again.")
    change = body.change
    if change.operation != "delete" and change.rule.files:
        raise HTTPException(422, "Organization rules use glob patterns. Exact file paths belong to one repository.")
    if change.operation == "add":
        if len(records) >= REVIEW_RULE_LIMIT:
            raise HTTPException(422, f"An organization can have at most {REVIEW_RULE_LIMIT} custom rules.")
        timestamp = now()
        row = CustomReviewRule(rule_id=uid(), scope="organization", account_id=installation.account_id,
                               position=rows[-1].position + 1 if rows else 0, definition=change.rule.model_dump(),
                               created_at=timestamp, updated_at=timestamp)
        db.add(row)
        records.append(rules.record(row))
    elif change.index >= len(records):
        raise HTTPException(422, "Review rule index is out of range.")
    elif change.operation == "delete":
        db.delete(rows[change.index])
        del records[change.index]
    else:
        row = rows[change.index]
        updated = change.rule.model_dump()
        if updated != records[change.index].for_execution():
            row.definition, row.updated_at = updated, now()
            records[change.index] = rules.record(row)
    return records
