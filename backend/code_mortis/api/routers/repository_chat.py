from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse

from code_mortis.api.dependencies import DB, SESSION_USER, session_cookie
from code_mortis.code_graph.explorer import source_redactor
from code_mortis.core import analysis
from code_mortis.models import Job, RepositoryChat, RepositoryChatTurn
from code_mortis.repository_chat import live, service
from code_mortis.schemas.repository_chat import ChatDetail, ChatInput, ChatSummary, ChatTurnOut

router = APIRouter(prefix="/repositories/{repository_id}/chats")


@router.get("/{chat_id}/turns/{turn_id}/events", response_class=StreamingResponse, dependencies=[Depends(session_cookie)],
            responses={200: {"content": {"text/event-stream": {"schema": {"type": "string"}}}}})
def turn_events(repository_id: int, chat_id: UUID, turn_id: UUID, request: Request):
    # snapshot authenticates the browser session in a short transaction. An open
    # EventSource never owns a database connection between events.
    args = (request, repository_id, str(chat_id), str(turn_id))
    initial = live.snapshot(*args, fresh=True)
    return StreamingResponse(live.events(*args, initial), media_type="text/event-stream",
                             headers={"Cache-Control": "private, no-store", "X-Accel-Buffering": "no"})


def context(db, repository_id, user, response):
    response.headers["Cache-Control"] = "private, no-store"
    return service.access(db, repository_id, user.id)


@router.get("", response_model=list[ChatSummary])
def chats(repository_id: int, db: DB, user: SESSION_USER, response: Response, offset: int = Query(0, ge=0)):
    repo, _ = context(db, repository_id, user, response)
    rows = db.scalars(service.visible(db, repo, user).order_by(RepositoryChat.created_at.desc(), RepositoryChat.id)
                      .offset(offset).limit(25))
    redact = source_redactor(db, user, repo)
    return [service.summary(row, redact) for row in rows]


@router.get("/{chat_id}", response_model=ChatDetail)
def detail(repository_id: int, chat_id: UUID, db: DB, user: SESSION_USER, response: Response):
    repo, _ = context(db, repository_id, user, response)
    chat = service.chat_for(db, repo, user, str(chat_id))
    rows = db.execute(service.turns(db, chat.id).order_by(RepositoryChatTurn.created_at, RepositoryChatTurn.job_id)).all()
    redact = source_redactor(db, user, repo)
    usage = service.token_usage(db, [job.id for _, job in rows if job.status == "done"])
    return ChatDetail(**service.summary(chat, redact).model_dump(),
                      turns=[service.turn_out(*row, redact, usage) for row in rows])


@router.post("/{chat_id}/turns", response_model=ChatTurnOut, status_code=202)
def send(repository_id: int, chat_id: UUID, body: ChatInput, db: DB, user: SESSION_USER, response: Response):
    repo, remote = context(db, repository_id, user, response)
    try:
        result = service.submit(db, repo, user, remote, str(chat_id), body)
        db.commit()
        return result
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None


@router.post("/{chat_id}/turns/{turn_id}/cancel", response_model=ChatTurnOut)
def cancel(repository_id: int, chat_id: UUID, turn_id: UUID, db: DB, user: SESSION_USER, response: Response):
    repo, _ = context(db, repository_id, user, response)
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
