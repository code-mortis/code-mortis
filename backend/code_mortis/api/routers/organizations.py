from typing import Annotated

from fastapi import APIRouter, HTTPException, Path
from sqlalchemy import select

from code_mortis.api.dependencies import DB, SESSION_ADMIN
from code_mortis.core import organizations
from code_mortis.core.db import now, uid
from code_mortis.integrations import github
from code_mortis.models import Connection, CustomReviewRule, Installation, OrganizationSettings
from code_mortis.reviews import rules
from code_mortis.schemas.common import (
    REVIEW_RULE_LIMIT,
    OrganizationApplyChange,
    OrganizationApplyInput,
    OrganizationApplyOut,
    OrganizationApplyRepository,
    OrganizationContext,
    OrganizationReviewRules,
    OrganizationSettingsInput,
    OrganizationSettingsOut,
    OrganizationUsage,
    ReviewRulesUpdate,
    StoredReviewRule,
)

router = APIRouter()
Owner = Annotated[str, Path(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?$")]


@router.get("/organizations/{owner}/review-rules", response_model=OrganizationReviewRules)
def organization_review_rules(owner: Owner, db: DB, user: SESSION_ADMIN):
    installation = organizations.find(db, owner)
    return OrganizationReviewRules(account=installation.account, rules=[
        rules.record(row) for row in rules.organization_rows(db, installation.account_id)
    ])


@router.put("/organizations/{owner}/review-rules", response_model=list[StoredReviewRule])
def update_organization_review_rules(owner: Owner, body: ReviewRulesUpdate, db: DB, user: SESSION_ADMIN):
    installation = organizations.find(db, owner, lock=True)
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


def settings_out(db, installation, row):
    review, scan, chat = organizations.defaults(row)
    start = organizations.month_start(now())
    used = organizations.monthly_usage(db, [installation.account_id], start).get(installation.account_id, 0)
    return OrganizationSettingsOut(
        account=installation.account, connection_id=row.connection_id if row else None,
        review=review, scan=scan, chat=chat, updated_at=row.updated_at if row else None,
        context=OrganizationContext(exclusions=row.exclusions if row else "", background=row.background if row else ""),
        monthly_token_cap=row.monthly_token_cap if row else None,
        usage=OrganizationUsage(month=start.date(), tokens=used),
    )


@router.get("/organizations/{owner}/settings", response_model=OrganizationSettingsOut)
def organization_settings(owner: Owner, db: DB, user: SESSION_ADMIN):
    installation = organizations.find(db, owner)
    return settings_out(db, installation, db.get(OrganizationSettings, installation.account_id))


@router.put("/organizations/{owner}/settings", response_model=OrganizationSettingsOut)
def update_organization_settings(owner: Owner, body: OrganizationSettingsInput, db: DB, user: SESSION_ADMIN):
    installation = organizations.find(db, owner, lock=True)
    row = db.get(OrganizationSettings, installation.account_id)
    if (row.updated_at if row else None) != body.expected_updated_at:
        raise HTTPException(409, "Organization settings changed while you were editing. Reload settings and try again.")
    if body.connection_id is not None:
        connection = db.scalar(select(Connection).where(Connection.id == body.connection_id).with_for_update())
        if connection is None or connection.kind != "api":
            raise HTTPException(422, "Choose an existing shared API connection.")
    elif body.review.model.strip():
        raise HTTPException(422, "Choose an AI connection before choosing a model.")
    if row is None:
        row = OrganizationSettings(account_id=installation.account_id)
        db.add(row)
    row.connection_id = body.connection_id
    row.review, row.scan, row.chat = body.review.model_dump(), body.scan.model_dump(), body.chat.model_dump()
    row.exclusions, row.background = body.context.exclusions, body.context.background
    row.monthly_token_cap = body.monthly_token_cap
    row.updated_at = now()
    # Exclusions and background apply live, so every repository of the account receives them now.
    for repo in organizations.account_repositories(db, installation.account_id, active_only=False):
        organizations.refresh_repository_context(db, repo, installation.account_id, row=row)
    db.flush()
    return settings_out(db, installation, row)


@router.post("/organizations/{owner}/settings/apply", response_model=OrganizationApplyOut)
def apply_organization_settings(owner: Owner, body: OrganizationApplyInput, db: DB, user: SESSION_ADMIN):
    installation = organizations.find(db, owner)
    _current_template(db, installation, body)
    requested = set(body.repository_ids or ())
    candidates = [repo for repo in organizations.account_repositories(db, installation.account_id)
                  if body.dry_run or repo.id in requested]
    # GitHub checks run before any lock, so slow or throttled GitHub calls never block repository sync.
    access = {repo.id: _repository_access(db, user, repo) for repo in candidates}
    if not body.dry_run:
        installation = organizations.find(db, owner, lock=True)
    row = _current_template(db, installation, body)
    results = []
    for repo in candidates:
        if access[repo.id] == "hidden":
            continue  # Repositories the administrator cannot read on GitHub stay unnamed.
        skipped = None if access[repo.id] == "write" else "You need write access to this repository on GitHub."
        if not body.dry_run and not skipped:
            db.refresh(repo, with_for_update=True)
            moved = db.get(Installation, repo.installation_id)
            if not repo.active or moved is None or moved.account_id != installation.account_id:
                continue
        changes = [] if skipped else organizations.template_changes(db, row, repo)
        if not skipped and not body.dry_run and changes:
            _check_enabled_repository(db, row, repo, changes)
            organizations.apply_template(db, row, repo)
            if repo.chat_settings.get("enabled") is False and any(field == "chat_settings.enabled" for field, *_ in changes):
                from code_mortis.repository_chat.service import cancel_active_turns

                cancel_active_turns(db, repo.id)
        results.append(OrganizationApplyRepository(
            id=repo.id, full_name=repo.full_name, skipped_reason=skipped,
            changes=[OrganizationApplyChange(field=field, before=before, after=after) for field, before, after in changes],
        ))
    db.flush()
    return OrganizationApplyOut(repositories=results, applied=not body.dry_run)


def _current_template(db, installation, body):
    row = db.get(OrganizationSettings, installation.account_id)
    # A missing row matches updated_at=None, as in the settings read and update endpoints.
    if (row.updated_at if row else None) != body.expected_updated_at:
        raise HTTPException(409, "Organization settings changed. Reload settings and try again.")
    if row is None:
        raise HTTPException(422, "Save organization settings before applying them to existing repositories.")
    return row


def _repository_access(db, user, repo):
    """Return "write", "read" or "hidden"; settings changes need the same write access as the settings page."""
    try:
        remote = github.authorize_repo(db, user, repo.full_name, write=True)
    except github.GitHubError as exc:
        if exc.status not in {403, 404} or exc.retry_after:
            raise
        try:
            remote = github.authorize_repo(db, user, repo.full_name)
        except github.GitHubError as denied:
            if denied.status not in {403, 404} or denied.retry_after:
                raise
            return "hidden"
        return "read" if type(remote.get("id")) is int and remote["id"] == repo.id else "hidden"
    return "write" if type(remote.get("id")) is int and remote["id"] == repo.id else "hidden"


def _check_enabled_repository(db, row, repo, changes):
    if not repo.enabled:
        return
    fields = {field: after for field, _before, after in changes}
    connection = organizations.usable_connection(db, fields.get("connection_id", repo.connection_id))
    model = fields.get("settings.model", repo.settings.get("model", ""))
    if connection and not (model.strip() or connection.model.strip()):
        raise HTTPException(422, f"{repo.full_name} has reviews on and needs a model. Choose a model first.")
    if fields.get("settings.auto_resolve") is True:
        github.installation_token(db, repo.installation_id, resolve=True)
