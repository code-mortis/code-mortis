"""Conversation ownership, configuration and durable turn submission."""

from fastapi import HTTPException
from sqlalchemy import func, select

from code_mortis.code_graph import service as graphs
from code_mortis.code_graph import store
from code_mortis.code_graph.explorer import source_redactor
from code_mortis.core import analysis, file_policy
from code_mortis.core.db import now
from code_mortis.models import (
    CodeGraphRepository,
    Connection,
    Job,
    Repository,
    RepositoryChat,
    RepositoryChatTurn,
)
from code_mortis.repository_chat import planning
from code_mortis.reviews.service import connection_snapshot, enqueue
from code_mortis.schemas.repository_chat import ChatSummary, ChatTurnOut

ACTIVE = ("queued", "running")
MAX_TURN_TOKENS = 60_000
MAX_ANSWER_TOKENS = 8192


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
        return repo, remote
    except graphs.AccessLost:
        raise HTTPException(403, "Repository access is no longer available.") from None


def chat_for(db, repo, actor, chat_id):
    row = db.scalar(visible(db, repo, actor).where(RepositoryChat.id == chat_id))
    if not row:
        raise HTTPException(404, "Chat unavailable under the current repository permissions or file policy.")
    return row


def selected_connection(db, repo):
    selected = db.get(Connection, repo.connection_id) if repo.connection_id else None
    if not selected or selected.kind != "api":
        raise ValueError("Select a shared API connection in repository settings to start a chat.")
    result = connection_snapshot(selected, workflow=True)
    result["model"] = (repo.settings.get("model") or selected.model).strip()
    if not result["model"]:
        raise ValueError("Select a model in repository settings to start a chat.")
    return selected, result


def turns(db, chat_id):
    return (select(RepositoryChatTurn, Job).join(Job, Job.id == RepositoryChatTurn.job_id)
            .where(RepositoryChatTurn.chat_id == chat_id))


def summary(row):
    return ChatSummary.model_validate(row, from_attributes=True)


def turn_out(turn, job):
    return ChatTurnOut(id=job.id, question=turn.question, output=turn.output, status=job.status, error=job.error,
                       finding=job.payload.get("resolved_finding") or job.payload.get("requested_finding"),
                       answer=turn.answer if job.status == "done" else None,
                       sources=turn.sources if job.status == "done" else [])


def submit(db, repo, actor, remote, chat_id, body):
    question = source_redactor(db, actor, repo)(body.question)
    if not question.strip():
        raise ValueError("Enter a text question.")
    requested = body.finding.model_dump(mode="json") if body.finding else None
    greeting = planning.social_reply(body.output, question) if requested is None else None
    # Resolve a new conversation's revision before taking the per-repository submission lock.
    new_head = None
    if not db.get(RepositoryChat, chat_id):
        selected_connection(db, repo)
        config = db.get(CodeGraphRepository, repo.id)
        new_head = config.default_sha if config and config.enabled and config.default_sha else graphs.default_head(repo, remote, db=db)
    # Serialize first turns, double submissions and the active-turn check.
    repo = db.scalar(select(Repository).where(Repository.id == repo.id).with_for_update(key_share=True)
                     .execution_options(populate_existing=True))
    chat = db.get(RepositoryChat, chat_id)
    if chat:
        chat = chat_for(db, repo, actor, chat_id)
        previous = db.execute(turns(db, chat_id).where(RepositoryChatTurn.request_id == str(body.request_id))).first()
        if previous:
            if (previous[0].question != question or previous[0].output != body.output
                    or previous[1].payload.get("requested_finding") != requested):
                raise HTTPException(409, "This request ID already belongs to a different message.")
            return turn_out(*previous)
        if db.scalar(select(func.count()).select_from(RepositoryChatTurn).where(RepositoryChatTurn.chat_id == chat_id)) >= 40:
            raise HTTPException(409, "This chat has 40 messages. Start a new chat.")
    active = db.scalar(select(Job.id).join(RepositoryChatTurn).join(RepositoryChat)
                       .where(RepositoryChat.repository_id == repo.id, RepositoryChat.actor_id == actor.id,
                              Job.status.in_(ACTIVE)).limit(1))
    if active:
        raise HTTPException(409, "Wait for your current repository answer or cancel it before sending another message.")
    _, connection = selected_connection(db, repo)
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
    timeout = min(repo.settings.get("summary_timeout_seconds") or 180, 180)
    budget = min(repo.settings.get("summary_token_budget") or MAX_TURN_TOKENS, MAX_TURN_TOKENS)
    job = enqueue(db, "repository_chat", {
        **analysis.new_engine_snapshot(repo.settings), "execution_limits": analysis.EXECUTION_LIMITS,
        "actor_id": actor.id, "repository_id": repo.id, "chat_id": chat_id, "head": chat.commit_sha,
        "connection": connection, "connection_id": repo.connection_id,
        "requested_finding": requested,
        "limits": {"token_budget": budget, "timeout_seconds": timeout, "max_output_tokens": MAX_ANSWER_TOKENS},
        "file_policy": file_policy.policy(repo.settings), "expires_at": now().timestamp() + 600,
    })
    if greeting:
        job.status, job.finished_at = "done", now()
        job.payload = {**job.payload, "interaction": "social"}
    db.flush()
    turn = RepositoryChatTurn(chat_id=chat.id, job_id=job.id, request_id=str(body.request_id), question=question,
                              output=body.output, answer=greeting.model_dump(mode="json") if greeting else None,
                              sources=[])
    db.add(turn)
    return turn_out(turn, job)
