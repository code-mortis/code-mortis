"""Conversation ownership, configuration and durable turn submission."""

from urllib.parse import quote

from fastapi import HTTPException
from pydantic import TypeAdapter
from sqlalchemy import func, select, true

from code_mortis.code_graph import service as graphs
from code_mortis.code_graph import store
from code_mortis.code_graph.explorer import source_redactor
from code_mortis.core import analysis, file_policy
from code_mortis.core.db import now
from code_mortis.integrations import github
from code_mortis.models import (
    AnalysisAttempt,
    AnalysisPlan,
    AnalysisTask,
    CodeGraphRepository,
    Connection,
    Job,
    PullRequest,
    Repository,
    RepositoryChat,
    RepositoryChatTurn,
)
from code_mortis.repository_chat import planning
from code_mortis.reviews.service import connection_snapshot, enqueue
from code_mortis.schemas.code_graph import GitSha
from code_mortis.schemas.common import ChatSettings
from code_mortis.schemas.repository_chat import (
    BranchName,
    ChatArtifactPage,
    ChatArtifactSummary,
    ChatSummary,
    ChatTurnOut,
)

ACTIVE = ("queued", "running")


def require_enabled(repo):
    if not repo.chat_settings.get("enabled", True):
        raise HTTPException(403, "Repository chat is disabled.")


def cancel_active_turns(db, repository_id, chat_id=None, reason="Repository chat was disabled."):
    active = (select(Job).join(RepositoryChatTurn).join(RepositoryChat)
              .where(RepositoryChat.repository_id == repository_id, Job.status.in_(ACTIVE))
              .order_by(Job.id).with_for_update(of=Job))
    if chat_id:
        active = active.where(RepositoryChat.id == chat_id)
    for job in db.scalars(active):
        analysis.cancel_tasks_in_transaction(db, job.id)
        job.status, job.lease_until, job.error = "cancelled", None, reason


SEARCH_PAGE = 25


def search(db, repo, actor, query, redact, offset):
    """Owner chats whose title or a question contains the query after current masking, with the next SQL offset.

    A locked chat matches by its title only.
    """
    digest = policy(repo)
    pattern = "%" + query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    asked = select(RepositoryChatTurn.job_id).where(RepositoryChatTurn.chat_id == RepositoryChat.id,
                                                    RepositoryChat.policy_digest == digest,
                                                    RepositoryChatTurn.question.ilike(pattern, escape="\\"))
    matching = (owned(db, repo, actor).where(RepositoryChat.title.ilike(pattern, escape="\\") | asked.exists())
                .order_by(RepositoryChat.created_at.desc(), RepositoryChat.id))
    needle = query.casefold()
    found = []
    # Stored text can hold a credential configured after the message; never match on masked text.
    # Read further batches so masked-only matches cannot end the results early.
    while len(found) < SEARCH_PAGE:
        rows = db.scalars(matching.offset(offset).limit(SEARCH_PAGE)).all()
        questions = {}
        for chat_id, question in db.execute(select(RepositoryChatTurn.chat_id, RepositoryChatTurn.question)
                                            .where(RepositoryChatTurn.chat_id.in_(
                                                [row.id for row in rows if row.policy_digest == digest]))):
            questions.setdefault(chat_id, []).append(question)
        for index, row in enumerate(rows):
            offset += 1
            if needle in redact(row.title).casefold() or any(
                    needle in redact(question).casefold() for question in questions.get(row.id, ())):
                found.append(row)
                if len(found) == SEARCH_PAGE:
                    # Unread rows in a short batch still belong to a later page.
                    if index + 1 < len(rows):
                        return found, offset
                    break
        if len(rows) < SEARCH_PAGE:
            return found, None
    return found, offset


def policy(repo):
    return analysis.fingerprint([store.policy(repo), file_policy.policy(repo.scan_settings)])


def owned(db, repo, actor):
    """Chats of this person, including those locked by a file policy change. Show only the title of a locked chat."""
    config = db.get(CodeGraphRepository, repo.id)
    conditions = [RepositoryChat.repository_id == repo.id, RepositoryChat.actor_id == actor.id]
    if not config or not config.enabled:
        conditions.append(RepositoryChat.graph_enabled.is_(False))
    return select(RepositoryChat).where(*conditions)


def visible(db, repo, actor):
    return owned(db, repo, actor).where(RepositoryChat.policy_digest == policy(repo))


def access(db, repository_id, actor_id, *, fresh=True):
    try:
        # Reads share the short GitHub permission cache; changes check GitHub again.
        _, remote = graphs.authorize_in_session(db, repository_id, actor_id, enabled=False, initiator=False, fresh=fresh)
        # The permission round trip can outlast a local revocation or policy update.
        db.expire_all()
        repo, _, _ = graphs.local_access(db, repository_id, actor_id, enabled=False, initiator=False)
        require_enabled(repo)
        return repo, remote
    except graphs.AccessLost:
        raise HTTPException(403, "Repository access is no longer available.") from None


def chat_latest(db, repo, remote, chat):
    """The head a new chat with the same scope would pin now, or None when it is unavailable."""
    try:
        if chat.pull_number is not None:
            return pull_request(db, repo, chat.pr_id).head_sha
        if chat.branch:
            return branch_head(db, repo, chat.branch)
        return latest_head(db, repo, remote)
    except (HTTPException, github.GitHubError, ValueError):
        return None


def latest_head(db, repo, remote):
    """The revision a new default chat pins: the indexed graph revision, else the default branch head."""
    config = db.get(CodeGraphRepository, repo.id)
    return config.default_sha if config and config.enabled and config.default_sha else graphs.default_head(repo, remote, db=db)


def pull_request(db, repo, pr_id):
    pr = db.get(PullRequest, pr_id) if pr_id else None
    if not pr or pr.repository_id != repo.id or pr.ignored:
        raise HTTPException(404, "The pull request is unavailable.")
    return pr


def branch_head(db, repo, branch):
    token = github.repository_read_token(db, repo.installation_id, repo.id)
    try:
        data = github.request("GET", f"/repos/{repo.full_name}/branches/{quote(branch, safe='')}", token)
    except github.GitHubError as error:
        if error.status == 404:
            raise HTTPException(404, "The branch is unavailable.") from None
        raise
    try:
        commit = data.get("commit") if isinstance(data, dict) else None
        return TypeAdapter(GitSha).validate_python(commit.get("sha") if isinstance(commit, dict) else None)
    except ValueError:
        raise HTTPException(422, "GitHub did not return a valid branch head.") from None


def branches(db, repo, remote, redact):
    """Up to 100 branch names a chat can focus on; the default branch uses a regular chat."""
    token = github.repository_read_token(db, repo.installation_id, repo.id)
    data = github.request("GET", f"/repos/{repo.full_name}/branches?per_page=100", token)
    names = (item.get("name") for item in data if isinstance(item, dict)) if isinstance(data, list) else ()
    valid = TypeAdapter(BranchName)
    result = []
    for name in names:
        try:
            name = valid.validate_python(name)
        except ValueError:
            continue
        # A branch name that contains a configured credential is withheld rather than masked.
        if name != remote.get("default_branch") and redact(name) == name:
            result.append(name)
    return result


def changes(db, repo, remote, body):
    """The immutable head and comparison base of a new pull request or branch chat."""
    if body.pull_request_id:
        pr = pull_request(db, repo, body.pull_request_id)
        revision = TypeAdapter(GitSha)
        return {"commit_sha": revision.validate_python(pr.head_sha), "base_sha": revision.validate_python(pr.base_sha),
                "pr_id": pr.id, "pull_number": pr.number}
    if body.branch == remote.get("default_branch"):
        raise HTTPException(422, "Start a regular chat to ask about the default branch.")
    return {"commit_sha": branch_head(db, repo, body.branch), "base_sha": graphs.default_head(repo, remote, db=db),
            "branch": body.branch}


def chat_for(db, repo, actor, chat_id, *, locked=False):
    require_enabled(repo)
    row = db.scalar((owned if locked else visible)(db, repo, actor).where(RepositoryChat.id == chat_id))
    if not row:
        raise HTTPException(404, "Chat unavailable under the current repository permissions or file policy.")
    return row


def selected_connection(db, repo, connection_id=None, model=""):
    override = repo.chat_settings.get("connection_id")
    default = override or repo.connection_id
    identity = connection_id or default
    selected = db.get(Connection, identity) if identity else None
    if not selected or selected.kind != "api":
        raise ValueError("Select a shared API connection in repository settings to start a chat.")
    result = connection_snapshot(selected, workflow=True)
    if not model and identity == default:
        model = repo.chat_settings.get("model") or (None if override else repo.settings.get("model"))
    result["model"] = (model or selected.model or "").strip()
    if not result["model"]:
        raise ValueError("Select a model in repository settings to start a chat.")
    return selected, result


def turns(db, chat_id):
    return (select(RepositoryChatTurn, Job).join(Job, Job.id == RepositoryChatTurn.job_id)
            .where(RepositoryChatTurn.chat_id == chat_id))


def summary(row, redact, digest=None):
    """Pass the current policy digest when the row can come from a locked chat."""
    result = ChatSummary.model_validate(row, from_attributes=True)
    result.locked = digest is not None and row.policy_digest != digest
    result.title = redact(result.title)
    result.branch = redact(result.branch) if result.branch else None
    return result


def masked(value, redact):
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {key: masked(child, redact) for key, child in value.items()}
    if isinstance(value, list):
        return [masked(child, redact) for child in value]
    return value


def token_usage(db, job_ids):
    totals = dict.fromkeys(job_ids, 0)
    rows = db.execute(select(AnalysisPlan.job_id, AnalysisAttempt.usage_tokens, AnalysisAttempt.usage_state)
                      .join(AnalysisTask, AnalysisTask.plan_id == AnalysisPlan.id)
                      .join(AnalysisAttempt, AnalysisAttempt.task_id == AnalysisTask.id)
                      .where(AnalysisPlan.job_id.in_(job_ids)))
    for job_id, tokens, state in rows:
        known = state == "known" and tokens is not None and totals[job_id] is not None
        totals[job_id] = totals[job_id] + tokens if known else None
    return totals


def turn_out(turn, job, redact, usage=None):
    # Saved text is masked again on read so a credential recorded after the answer is withheld.
    done = job.status == "done"
    tokens = usage.get(job.id, 0) if done and usage is not None else None
    return ChatTurnOut(id=job.id, question=redact(turn.question), output=turn.output, status=job.status, error=job.error,
                       finding=job.payload.get("resolved_finding") or job.payload.get("requested_finding"),
                       answer=masked(turn.answer, redact) if done else None,
                       sources=masked(turn.sources, redact) if done else [], created_at=turn.created_at,
                       finished_at=job.finished_at, usage={
                           "model": (job.payload.get("connection") or {}).get("model"), "tokens": tokens,
                       } if done and usage is not None else None)


def submit(db, repo, actor, remote, chat_id, body):
    redact = source_redactor(db, actor, repo)
    question = redact(body.question)
    if not question.strip():
        raise ValueError("Enter a text question.")
    requested = body.finding.model_dump(mode="json") if body.finding else None
    selection = {"connection_id": body.connection_id, "model": body.model}
    greeting = planning.social_reply(body.output, question) if requested is None else None
    # Resolve a new conversation's revision before taking the per-repository submission lock.
    new_head = scope = None
    if not db.get(RepositoryChat, chat_id):
        selected_connection(db, repo, **selection)
        if body.pull_request_id or body.branch:
            scope = changes(db, repo, remote, body)
        else:
            new_head = latest_head(db, repo, remote)
    # Serialize first turns, double submissions and the active-turn check.
    repo = db.scalar(select(Repository).where(Repository.id == repo.id).with_for_update(key_share=True)
                     .execution_options(populate_existing=True))
    require_enabled(repo)
    settings = ChatSettings.model_validate(repo.chat_settings)
    chat = db.get(RepositoryChat, chat_id)
    if chat:
        chat = chat_for(db, repo, actor, chat_id)
        if ((body.pull_request_id and body.pull_request_id != chat.pr_id)
                or (body.branch and body.branch != chat.branch)):
            raise HTTPException(409, "This chat already has its own scope. Start a new chat.")
        previous = db.execute(turns(db, chat_id).where(RepositoryChatTurn.request_id == str(body.request_id))).first()
        if previous:
            if (previous[0].question != question or previous[0].output != body.output
                    or previous[1].payload.get("requested_finding") != requested
                    or previous[1].payload.get("selection", {"connection_id": None, "model": ""}) != selection
                    or previous[1].payload.get("effort", "medium") != body.effort):
                raise HTTPException(409, "This request ID already belongs to a different message.")
            return turn_out(*previous, redact)
        if chat.pull_number is not None:
            # Repository access is checked per request; the pull request must also still be visible here.
            pull_request(db, repo, chat.pr_id)
        if settings.max_turns and db.scalar(select(func.count()).select_from(RepositoryChatTurn)
                                             .where(RepositoryChatTurn.chat_id == chat_id)) >= settings.max_turns:
            raise HTTPException(409, f"This chat has {settings.max_turns} messages. Start a new chat.")
        if db.scalar(select(Job.id).join(RepositoryChatTurn).where(
                RepositoryChatTurn.chat_id == chat_id, Job.status.in_(ACTIVE)).limit(1)):
            raise HTTPException(409, "Wait for the current answer in this conversation or cancel it.")
    if settings.max_question_chars and len(body.question) > settings.max_question_chars:
        raise HTTPException(422, f"Questions must fit within {settings.max_question_chars} characters.")
    if settings.max_active_turns and db.scalar(select(func.count(Job.id)).join(RepositoryChatTurn).join(RepositoryChat)
            .where(RepositoryChat.repository_id == repo.id, Job.status.in_(ACTIVE))) >= settings.max_active_turns:
        raise HTTPException(409, "The repository has reached its active chat request limit.")
    _, connection = selected_connection(db, repo, **selection)
    if not chat:
        config = db.get(CodeGraphRepository, repo.id, populate_existing=True)
        enabled = bool(config and config.enabled)
        if scope is None and (body.pull_request_id or body.branch):
            raise HTTPException(409, "The chat changed while this message was sent. Send it again.")
        sha = scope["commit_sha"] if scope else config.default_sha if enabled and config.default_sha else new_head
        if not sha:
            raise HTTPException(409, "The repository revision changed. Send the message again.")
        chat = RepositoryChat(id=chat_id, repository_id=repo.id, actor_id=actor.id, title=question[:100],
                              graph_enabled=enabled, policy_digest=policy(repo), **(scope or {"commit_sha": sha}))
        db.add(chat)
        db.flush()
    ttl = settings.queue_timeout_seconds
    job = enqueue(db, "repository_chat", {
        **analysis.new_engine_snapshot(repo.settings), "execution_limits": analysis.EXECUTION_LIMITS,
        "actor_id": actor.id, "repository_id": repo.id, "chat_id": chat_id, "head": chat.commit_sha,
        "connection": connection, "connection_id": connection["id"], "selection": selection, "effort": body.effort,
        "requested_finding": requested,
        "limits": settings.model_dump(exclude={"enabled", "connection_id", "model"}),
        "file_policy": file_policy.policy(file_policy.effective_settings(repo)), "expires_at": now().timestamp() + ttl if ttl else None,
    })
    if greeting:
        job.status, job.finished_at = "done", now()
        job.payload = {**job.payload, "interaction": "social"}
    db.flush()
    turn = RepositoryChatTurn(chat_id=chat.id, job_id=job.id, request_id=str(body.request_id), question=question,
                              output=body.output, answer=greeting.model_dump(mode="json") if greeting else None,
                              sources=[], created_at=now())
    db.add(turn)
    return turn_out(turn, job, redact)


ARTIFACT_PAGE = 25
ARTIFACT_KINDS = ("plan", "file", "chart", "diagram", "rules")


def artifacts(db, repo, actor, redact, kind=None, page=1):
    """One page of saved artifacts from the owner's visible chats, newest first, without their content."""
    chats = visible(db, repo, actor).subquery()
    element = (func.json_array_elements(RepositoryChatTurn.answer["artifacts"])
               .table_valued("value", with_ordinality="ordinality").lateral())
    value = element.c.value
    query = (select(RepositoryChatTurn.chat_id, RepositoryChatTurn.job_id, RepositoryChatTurn.created_at, element.c.ordinality,
                    chats.c.title, chats.c.commit_sha, chats.c.pull_number, chats.c.branch,
                    value.op("->>")("kind").label("kind"),
                    func.coalesce(value.op("->>")("filename"), value.op("->>")("title"), "").label("name"))
             .join(chats, chats.c.id == RepositoryChatTurn.chat_id)
             .join(Job, Job.id == RepositoryChatTurn.job_id)
             .join(element, true())
             .where(Job.status == "done", func.json_typeof(RepositoryChatTurn.answer["artifacts"]) == "array",
                    # Skip malformed saved elements instead of failing the whole page.
                    func.json_typeof(value) == "object", value.op("->>")("kind").in_(ARTIFACT_KINDS)))
    if kind:
        query = query.where(value.op("->>")("kind") == kind)
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    rows = db.execute(query.order_by(RepositoryChatTurn.created_at.desc(), RepositoryChatTurn.job_id.desc(), element.c.ordinality)
                      .offset((page - 1) * ARTIFACT_PAGE).limit(ARTIFACT_PAGE)).all()
    items = [ChatArtifactSummary(
        id=f"{row.job_id}-{row.ordinality - 1}", chat_id=row.chat_id, chat_title=redact(row.title), turn_id=row.job_id,
        index=row.ordinality - 1, kind=row.kind, name=redact(row.name), commit_sha=row.commit_sha, created_at=row.created_at,
        pull_number=row.pull_number, branch=redact(row.branch) if row.branch else None) for row in rows]
    return ChatArtifactPage(items=items, total=total, page=page, page_size=ARTIFACT_PAGE)
