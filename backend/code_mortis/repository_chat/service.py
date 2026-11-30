"""Conversation ownership, configuration and durable turn submission."""

from fastapi import HTTPException
from sqlalchemy import func, select

from code_mortis.code_graph import service as graphs
from code_mortis.code_graph import store
from code_mortis.code_graph.explorer import source_redactor
from code_mortis.core import analysis, file_policy
from code_mortis.core.db import now
from code_mortis.models import (
    AnalysisAttempt,
    AnalysisPlan,
    AnalysisTask,
    CodeGraphRepository,
    Connection,
    Job,
    Repository,
    RepositoryChat,
    RepositoryChatTurn,
)
from code_mortis.repository_chat import planning
from code_mortis.reviews.service import connection_snapshot, enqueue
from code_mortis.schemas.common import ChatSettings
from code_mortis.schemas.repository_chat import ChatSummary, ChatTurnOut

ACTIVE = ("queued", "running")


def require_enabled(repo):
    if not repo.chat_settings.get("enabled", True):
        raise HTTPException(403, "Repository chat is disabled.")


def cancel_active_turns(db, repository_id):
    active = (select(Job).join(RepositoryChatTurn).join(RepositoryChat)
              .where(RepositoryChat.repository_id == repository_id, Job.status.in_(ACTIVE))
              .order_by(Job.id).with_for_update(of=Job))
    for job in db.scalars(active):
        analysis.cancel_tasks_in_transaction(db, job.id)
        job.status, job.lease_until, job.error = "cancelled", None, "Repository chat was disabled."


def policy(repo):
    return analysis.fingerprint([store.policy(repo), file_policy.policy(repo.scan_settings)])


def visible(db, repo, actor):
    config = db.get(CodeGraphRepository, repo.id)
    conditions = [RepositoryChat.repository_id == repo.id, RepositoryChat.actor_id == actor.id,
                  RepositoryChat.policy_digest == policy(repo)]
    if not config or not config.enabled:
        conditions.append(RepositoryChat.graph_enabled.is_(False))
    return select(RepositoryChat).where(*conditions)


def access(db, repository_id, actor_id):
    try:
        _, remote = graphs.authorize_in_session(db, repository_id, actor_id, enabled=False, initiator=False)
        # The permission round trip can outlast a local revocation or policy update.
        db.expire_all()
        repo, _, _ = graphs.local_access(db, repository_id, actor_id, enabled=False, initiator=False)
        require_enabled(repo)
        return repo, remote
    except graphs.AccessLost:
        raise HTTPException(403, "Repository access is no longer available.") from None


def chat_for(db, repo, actor, chat_id):
    require_enabled(repo)
    row = db.scalar(visible(db, repo, actor).where(RepositoryChat.id == chat_id))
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


def summary(row, redact):
    result = ChatSummary.model_validate(row, from_attributes=True)
    result.title = redact(result.title)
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
    new_head = None
    if not db.get(RepositoryChat, chat_id):
        selected_connection(db, repo, **selection)
        config = db.get(CodeGraphRepository, repo.id)
        new_head = config.default_sha if config and config.enabled and config.default_sha else graphs.default_head(repo, remote, db=db)
    # Serialize first turns, double submissions and the active-turn check.
    repo = db.scalar(select(Repository).where(Repository.id == repo.id).with_for_update(key_share=True)
                     .execution_options(populate_existing=True))
    require_enabled(repo)
    settings = ChatSettings.model_validate(repo.chat_settings)
    chat = db.get(RepositoryChat, chat_id)
    if chat:
        chat = chat_for(db, repo, actor, chat_id)
        previous = db.execute(turns(db, chat_id).where(RepositoryChatTurn.request_id == str(body.request_id))).first()
        if previous:
            if (previous[0].question != question or previous[0].output != body.output
                    or previous[1].payload.get("requested_finding") != requested
                    or previous[1].payload.get("selection", {"connection_id": None, "model": ""}) != selection
                    or previous[1].payload.get("effort", "medium") != body.effort):
                raise HTTPException(409, "This request ID already belongs to a different message.")
            return turn_out(*previous, redact)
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
        sha = config.default_sha if enabled and config.default_sha else new_head
        if not sha:
            raise HTTPException(409, "The repository revision changed. Send the message again.")
        chat = RepositoryChat(id=chat_id, repository_id=repo.id, actor_id=actor.id, title=question[:100],
                              commit_sha=sha, graph_enabled=enabled, policy_digest=policy(repo))
        db.add(chat)
        db.flush()
    ttl = settings.queue_timeout_seconds
    job = enqueue(db, "repository_chat", {
        **analysis.new_engine_snapshot(repo.settings), "execution_limits": analysis.EXECUTION_LIMITS,
        "actor_id": actor.id, "repository_id": repo.id, "chat_id": chat_id, "head": chat.commit_sha,
        "connection": connection, "connection_id": connection["id"], "selection": selection, "effort": body.effort,
        "requested_finding": requested,
        "limits": settings.model_dump(exclude={"enabled", "connection_id", "model"}),
        "file_policy": file_policy.policy(repo.settings), "expires_at": now().timestamp() + ttl if ttl else None,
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
