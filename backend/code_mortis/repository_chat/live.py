"""Short-lived, redacted previews for the current worker attempt. Final answers live in PostgreSQL."""

import asyncio
import json
import logging
import re
import time
from functools import lru_cache

from fastapi import HTTPException
from pydantic_core import from_json
from redis import Redis
from redis.exceptions import RedisError
from starlette.concurrency import run_in_threadpool

from code_mortis.api.dependencies import current_user
from code_mortis.code_graph import service as graphs
from code_mortis.core.config import settings
from code_mortis.core.db import transaction
from code_mortis.integrations.github import GitHubError
from code_mortis.models import Job
from code_mortis.repository_chat import service

log = logging.getLogger(__name__)


@lru_cache(maxsize=1)
def preview_cache():
    return Redis.from_url(settings().redis_url, socket_connect_timeout=0.5, socket_timeout=0.5)


def key(job_id, attempt):
    return f"code-mortis:chat:preview:{job_id}:{attempt}"


def message_preview(raw, redact):
    # Structured JSON can break anywhere in a UTF-8 escape, artifact, or property.
    # Only the top-level user-facing answer is eligible for display.
    if not isinstance(raw, str) or len(raw) > 160_000:
        return ""
    try:
        complete = from_json(raw, allow_partial=True)
        if not isinstance(complete, dict):
            return ""
        if isinstance(message := complete.get("message"), str):
            return redact(message)[:12000]
        partial = from_json(raw, allow_partial="trailing-strings")
        message = partial.get("message") if isinstance(partial, dict) else None
        if not isinstance(message, str) or len(message) > 12000 or redact(message) != message:
            return ""
        # Do not emit the unfinished token or any suffix that can complete a credential.
        safe = message[:redact.preview_end(message)]
        return re.sub(r"\S+$", "", safe).rstrip()
    except (ValueError, UnicodeError, TypeError):
        return ""


class ChatProgress:
    def __init__(self, job_id, attempt, redact):
        self.key = key(job_id, attempt)
        self.redact = redact
        self.state = {"phase": "answering", "text": ""}
        self.written = 0.0

    def publish(self, ex=300):
        self.written = time.monotonic()
        try:
            preview_cache().set(self.key, json.dumps(self.state), ex=ex)
        except RedisError:
            # A lost preview must never cause a second inference call.
            log.debug("chat_preview_unavailable")

    def phase(self, phase):
        if phase != "checking":
            self.state["text"] = ""
        self.state["phase"] = phase
        self.publish()

    def limited(self, seconds):
        """The provider limits requests: show when the next one is sent. Zero ends the wait."""
        self.state.pop("retry_at", None)
        if seconds:
            self.state["retry_at"] = int(time.time() + seconds)
        self.publish(ex=300 + int(seconds))

    def on_text(self, raw):
        if self.state["text"] and time.monotonic() - self.written < 0.15:
            return
        try:
            draft = message_preview(raw, self.redact)
        except Exception:
            # The preview is display only; it must never fail the paid inference that feeds it.
            log.warning("chat_preview_failed", exc_info=True)
            return
        # An empty draft means the preview cannot grow safely; keep the text already shown.
        if draft and draft != self.state["text"]:
            self.state["text"] = draft
            self.publish()


def snapshot(request, repository_id, chat_id, turn_id, *, fresh):
    with transaction() as db:
        user = current_user(request, db)
        if fresh:
            repo, _ = service.access(db, repository_id, user.id, fresh=False)
        else:
            repo, _, _ = graphs.local_access(db, repository_id, user.id, enabled=False, initiator=False)
        service.chat_for(db, repo, user, chat_id)
        row = db.execute(service.turns(db, chat_id).where(Job.id == turn_id)).first()
        if not row:
            raise HTTPException(404, "Message not found.")
        _, job = row
        if job.status not in service.ACTIVE:
            return "end", {"status": job.status}
        status, attempt = job.status, job.attempts
    try:
        saved = preview_cache().get(key(turn_id, attempt)) if status == "running" else None
        if saved:
            return "progress", json.loads(saved)
    except (RedisError, ValueError):
        pass
    return "progress", {"phase": "queued" if status == "queued" else "answering", "text": ""}


async def events(request, repository_id, chat_id, turn_id, initial):
    previous = None
    renewed = heartbeat = time.monotonic()
    frame = initial
    while not await request.is_disconnected():
        if frame != previous:
            name, payload = frame
            yield "event: " + name + "\ndata: " + json.dumps(payload, ensure_ascii=True) + "\n\n"
            if name != "progress":
                return
            previous = frame
        if time.monotonic() - heartbeat > 12:
            yield ": keep-alive\n\n"
            heartbeat = time.monotonic()
        await asyncio.sleep(0.35)
        fresh = time.monotonic() - renewed >= 5
        try:
            frame = await run_in_threadpool(snapshot, request, repository_id, chat_id, turn_id, fresh=fresh)
        except (HTTPException, graphs.AccessLost, GitHubError) as exc:
            status = getattr(exc, "status_code", getattr(exc, "status", 403))
            if status in {401, 403, 404} and not (isinstance(exc, GitHubError) and exc.rate_limited):
                yield 'event: unavailable\ndata: {}\n\n'
            return
        if fresh:
            renewed = time.monotonic()
