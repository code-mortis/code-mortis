import logging
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse
from sqlalchemy import select

from code_mortis.api.dependencies import DB, SESSION_USER, session_cookie
from code_mortis.code_graph.explorer import source_redactor
from code_mortis.core import analysis
from code_mortis.models import Job, Repository, RepositoryChat, RepositoryChatTurn
from code_mortis.repository_chat import live, service
from code_mortis.schemas.repository_chat import (
    ChatArtifactPage,
    ChatDetail,
    ChatInput,
    ChatRename,
    ChatRevision,
    ChatSummary,
    ChatSummaryPage,
    ChatTurnOut,
)

log = logging.getLogger(__name__)
router = APIRouter(prefix="/repositories/{repository_id}/chats")
repository_router = APIRouter(prefix="/repositories/{repository_id}")


@router.get("/{chat_id}/turns/{turn_id}/events", response_class=StreamingResponse, dependencies=[Depends(session_cookie)],
            responses={200: {"content": {"text/event-stream": {"schema": {"type": "string"}}}}})
def turn_events(repository_id: int, chat_id: UUID, turn_id: UUID, request: Request):
    # snapshot authenticates the browser session in a short transaction. An open
    # EventSource never owns a database connection between events.
    args = (request, repository_id, str(chat_id), str(turn_id))
    initial = live.snapshot(*args, fresh=True)
    return StreamingResponse(live.events(*args, initial), media_type="text/event-stream",
                             headers={"Cache-Control": "private, no-store", "X-Accel-Buffering": "no"})


def context(db, repository_id, user, response, *, fresh=False):
    response.headers["Cache-Control"] = "private, no-store"
    return service.access(db, repository_id, user.id, fresh=fresh)


@router.get("", response_model=list[ChatSummary])
def chats(repository_id: int, db: DB, user: SESSION_USER, response: Response, offset: int = Query(0, ge=0)):
    repo, _ = context(db, repository_id, user, response)
    rows = db.scalars(service.owned(db, repo, user).order_by(RepositoryChat.created_at.desc(), RepositoryChat.id)
                      .offset(offset).limit(25))
    redact, digest = source_redactor(db, user, repo), service.policy(repo)
    return [service.summary(row, redact, digest) for row in rows]


@router.get("/{chat_id}", response_model=ChatDetail)
def detail(repository_id: int, chat_id: UUID, db: DB, user: SESSION_USER, response: Response):
    repo, _ = context(db, repository_id, user, response)
    chat = service.chat_for(db, repo, user, str(chat_id))
    rows = db.execute(service.turns(db, chat.id).order_by(RepositoryChatTurn.created_at, RepositoryChatTurn.job_id)).all()
    redact = source_redactor(db, user, repo)
    usage = service.token_usage(db, [job.id for _, job in rows if job.status == "done"])
    return ChatDetail(**service.summary(chat, redact).model_dump(),
                      turns=[service.turn_out(*row, redact, usage) for row in rows])


@router.get("/{chat_id}/revision", response_model=ChatRevision)
def revision(repository_id: int, chat_id: UUID, db: DB, user: SESSION_USER, response: Response):
    repo, remote = context(db, repository_id, user, response)
    chat = service.chat_for(db, repo, user, str(chat_id))
    return ChatRevision(pinned_sha=chat.commit_sha, latest_sha=service.chat_latest(db, repo, remote, chat))


@router.patch("/{chat_id}", response_model=ChatSummary)
def rename(repository_id: int, chat_id: UUID, body: ChatRename, db: DB, user: SESSION_USER, response: Response):
    repo, _ = context(db, repository_id, user, response, fresh=True)
    chat = service.chat_for(db, repo, user, str(chat_id))
    redact = source_redactor(db, user, repo)
    chat.title = redact(body.title)
    db.commit()
    return service.summary(chat, redact)


@router.delete("/{chat_id}", status_code=204)
def delete(repository_id: int, chat_id: UUID, db: DB, user: SESSION_USER, response: Response):
    repo, _ = context(db, repository_id, user, response, fresh=True)
    # Take the submission lock so a message sent at the same time is either cancelled here or refused.
    db.scalar(select(Repository).where(Repository.id == repo.id).with_for_update(key_share=True))
    chat = service.chat_for(db, repo, user, str(chat_id), locked=True)
    # Jobs, plans and usage stay for budget accounting; turns, answers and artifacts cascade with the chat.
    service.cancel_active_turns(db, repo.id, chat.id, "The chat was deleted.")
    db.delete(chat)
    db.commit()


@router.post("/{chat_id}/turns", response_model=ChatTurnOut, status_code=202)
def send(repository_id: int, chat_id: UUID, body: ChatInput, db: DB, user: SESSION_USER, response: Response):
    repo, remote = context(db, repository_id, user, response, fresh=True)
    try:
        result = service.submit(db, repo, user, remote, str(chat_id), body)
        db.commit()
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    if result.status == "queued":
        start_dispatch()
    return result


def start_dispatch():
    from code_mortis import jobs

    # Start the message now instead of at the next scheduled dispatch; that schedule remains the fallback.
    try:
        jobs.dispatch.apply_async(queue="dispatch", retry=False)
    except Exception as error:  # noqa: BLE001 - a broker failure must not fail a saved message
        log.warning("chat_dispatch_failed error_type=%s", type(error).__name__)


@router.post("/{chat_id}/turns/{turn_id}/cancel", response_model=ChatTurnOut)
def cancel(repository_id: int, chat_id: UUID, turn_id: UUID, db: DB, user: SESSION_USER, response: Response):
    repo, _ = context(db, repository_id, user, response, fresh=True)
    chat = service.chat_for(db, repo, user, str(chat_id))
    row = db.execute(service.turns(db, chat.id).where(Job.id == str(turn_id)).with_for_update(of=Job)).first()
    if not row:
        raise HTTPException(404, "Message not found.")
    turn, job = row
    if job.status in service.ACTIVE:
        analysis.cancel_tasks_in_transaction(db, job.id)
        job.status, job.lease_until, job.error = "cancelled", None, None
        db.commit()
    return service.turn_out(turn, job, source_redactor(db, user, repo))


@repository_router.get("/chat-artifacts", response_model=ChatArtifactPage)
def artifacts(repository_id: int, db: DB, user: SESSION_USER, response: Response, page: int = Query(1, ge=1, le=1000000),
              kind: Literal["plan", "file", "chart", "diagram", "rules"] | None = None):
    repo, _ = context(db, repository_id, user, response)
    return service.artifacts(db, repo, user, source_redactor(db, user, repo), kind, page)


@repository_router.get("/chat-branches", response_model=list[str])
def branches(repository_id: int, db: DB, user: SESSION_USER, response: Response):
    repo, remote = context(db, repository_id, user, response)
    return service.branches(db, repo, remote, source_redactor(db, user, repo))


@repository_router.get("/chat-search", response_model=ChatSummaryPage)
def search(repository_id: int, db: DB, user: SESSION_USER, response: Response,
           query: str = Query(min_length=1, max_length=100), offset: int = Query(0, ge=0)):
    repo, _ = context(db, repository_id, user, response)
    redact = source_redactor(db, user, repo)
    rows, next_offset = service.search(db, repo, user, query.strip() or query, redact, offset)
    digest = service.policy(repo)
    return ChatSummaryPage(items=[service.summary(row, redact, digest) for row in rows], next_offset=next_offset)
