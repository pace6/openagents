"""Erawan Builder's door: Erawan's control plane opens a website job's thread.

Erawan Builder (Erawan's own platform, erawan/src/erawan/builder.py there)
talks with a customer until their site's brief is right; when they confirm
it, the job becomes a thread here, where the team hands it to Claude Code on
a Mac. Nothing else in this API lets a machine open a thread — every other
way is a person, or an agent answering in a thread it was already in — so
this door does exactly three things, for one workspace, with one key:

  POST /v1/erawan/builder/jobs            {"job": 12, "title": "...", "text": "...", "wake": ["builder-claude"]}
       → {"channel": "channel/<name>"}    a thread opened for ERAWAN_BUILDER_OWNER, with
                                           ERAWAN_BUILDER_AGENT and the woken worker in it,
                                           the brief posted by ERAWAN_BUILDER_AGENT
  POST /v1/erawan/builder/jobs/messages   {"channel": "channel/<name>", "text": "...", "wake": [...]}
       → {}                               one more line in that thread, by the same agent
  GET  /v1/erawan/builder/workers?names=builder-claude,builder-codex
       → {"workers": [{"name": "builder-claude", "online": true}, ...]}
                                           whether each is online, as /v1/discover sees it

And one thing out: a coding worker's status line that starts "ความคืบหน้า:"
(posted with the connector's workspace_status, message_type "status") is
sent to ERAWAN_BUILDER_PROGRESS_URL with the same key, so the customer's page
can show where their site is (`forward_progress`). Every other status line
stays here.

The thread is opened the way Yumi opens one (app/services/yumi.py): through
this API, as the owner — so it is theirs, with the access a thread they made
by hand would have. The lines are posted the way a cloud agent's answer is
(cloud_agent._post_response), as the agent, waking exactly the agents in
`wake` — the coding worker that takes the job — and nobody else. Both push to the phone as any message does.

The door answers 404 when no key is configured, 401 for a wrong key, 503 when no workspace or owner is
configured, and 404 for a line to an unknown thread.

Erawan's control plane also runs Erawan Builder in these threads; that is an
ordinary Hermes agent here (provider "hermes"), whose address is the control
plane's door for it. Nothing in this file is involved in that.
"""

from __future__ import annotations

import hmac
import logging
import uuid
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.business.shared_facts import Rooms
from app.business.workspace_clients import BuilderProgressPort
from app.config import config
from app.database import get_db
from app.models import Workspace

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1/erawan/builder", tags=["erawan-builder"])


class NewJob(BaseModel):
    job: int
    title: str = Field(min_length=1, max_length=160)
    text: str = Field(min_length=1, max_length=20000)
    # Agents the brief wakes — the coding worker that takes the job. Each is
    # put in the thread too, so it is woken where it can answer.
    wake: list[str] = Field(default_factory=list, max_length=5)


class JobLine(BaseModel):
    channel: str = Field(min_length=1, max_length=200)
    text: str = Field(min_length=1, max_length=20000)
    # The agents this line wakes (a customer's change for the worker); none by default.
    wake: list[str] = Field(default_factory=list, max_length=5)


def _key(authorization: Optional[str] = Header(None)) -> None:
    if not config.ERAWAN_BUILDER_KEY:
        raise HTTPException(404)
    scheme, _, presented = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(
        presented.encode("latin-1", "replace"), config.ERAWAN_BUILDER_KEY.encode()
    ):
        raise HTTPException(401, "bad key")


def _workspace(db: Session) -> Workspace:
    """ERAWAN_BUILDER_WORKSPACE is the workspace's id or its slug. A slug is
    never compared with the id: Postgres refuses a non-UUID there (500)."""
    ref = (config.ERAWAN_BUILDER_WORKSPACE or "").strip()
    ws = None
    if ref:
        try:
            uuid.UUID(ref)
            match = or_(Workspace.id == ref, Workspace.slug == ref)
        except ValueError:
            match = Workspace.slug == ref
        ws = db.execute(select(Workspace).where(match)).scalar_one_or_none()
    if ws is None or not config.ERAWAN_BUILDER_OWNER:
        raise HTTPException(503, "Erawan Builder has no workspace or owner set here")
    return ws


async def _post(db: Session, ws: Workspace, channel: str, text: str, wake: list[str] | None = None) -> None:
    """A line by Erawan Builder that wakes exactly `wake` (the routing mod
    honours explicit_targets and drops unknown names) — nobody when empty."""
    from app.services.cloud_agent import _post_response

    targets = [w for w in (wake or []) if w]  # the routing mod drops a self-target
    await _post_response(db, str(ws.id), channel, config.ERAWAN_BUILDER_AGENT, text, 0, explicit_targets=targets)


@router.post("/jobs", dependencies=[Depends(_key)])
async def open_job(body: NewJob, db: Session = Depends(get_db)) -> dict:
    from app.services.yumi import WorkspaceApi

    ws = _workspace(db)
    # Erawan Builder, and the one worker the job went to — never the other
    # workers, so a line nobody is named in cannot wake a second one.
    agents = [config.ERAWAN_BUILDER_AGENT]
    agents += [w for w in body.wake if w and w not in agents]
    api = WorkspaceApi(str(ws.id), config.ERAWAN_BUILDER_OWNER)
    made = await api.post("/v1/events", json={
        "type": "network.channel.create",
        "source": f"human:{config.ERAWAN_BUILDER_OWNER}",
        "target": "core",
        "payload": {"title": body.title, "participants": agents},
        "metadata": {"erawan_builder_job": body.job},
        "network": str(ws.id),
    })
    name = ((made.get("data") or {}).get("metadata") or {}).get("channel_name") if made.get("ok") else None
    if not name:
        logger.warning("erawan_builder: job %s: no thread (%s)", body.job, made.get("error"))
        raise HTTPException(502, f"the thread was not opened: {made.get('error') or 'no name'}")
    channel = f"channel/{name}"
    await _post(db, ws, channel, body.text, body.wake)
    logger.info("erawan_builder: job %s opened %s", body.job, channel)
    return {"channel": channel}


@router.post("/jobs/messages", dependencies=[Depends(_key)])
async def job_line(body: JobLine, db: Session = Depends(get_db)) -> dict:
    ws = _workspace(db)
    if not body.channel.startswith("channel/"):
        raise HTTPException(422, "a thread: channel/<name>")
    name = body.channel[len("channel/"):]
    with _open_scope(db, str(ws.id)):
        found = _rooms.room(name)
    if found is None:
        raise HTTPException(404, "no such thread")
    await _post(db, ws, body.channel, body.text, body.wake)
    return {}


@router.get("/workers", dependencies=[Depends(_key)])
def workers(names: str = "", db: Session = Depends(get_db)) -> dict:
    """Which of the coding workers is online now: the control plane gives a
    new job to one that is, and the customer's page says so — or that the site
    comes within a day. The same reading /v1/discover gives."""
    from datetime import datetime, timezone

    from app.models import WorkspaceMember
    from app.routers.network import effective_agent_status

    ws = _workspace(db)
    names = [a.strip() for a in names.split(",") if a.strip()][:10]
    if not names:
        return {"workers": []}
    rows = db.execute(select(WorkspaceMember).where(
        WorkspaceMember.workspace_id == ws.id, WorkspaceMember.agent_name.in_(names),
        WorkspaceMember.status != "removed")).scalars().all()
    now = datetime.now(timezone.utc)
    seen = {m.agent_name: effective_agent_status(m, now) == "online" for m in rows}
    return {"workers": [{"name": n, "online": bool(seen.get(n))} for n in names]}


_progress: Optional[BuilderProgressPort] = None
_rooms: Optional[Rooms] = None
_open_scope = None


def bind_builder_progress(progress: BuilderProgressPort) -> None:
    global _progress
    _progress = progress


def bind_builder_rooms(rooms: Rooms, open_scope) -> None:
    """The shared Rooms port and the read scope a job line looks its room up in."""
    global _rooms, _open_scope
    _rooms, _open_scope = rooms, open_scope


def _builder_workspace_id() -> str:
    from app.database import SessionLocal

    with SessionLocal() as db:
        return str(_workspace(db).id)


def forward_progress(workspace_id: str, event: dict) -> None:
    """A worker's progress line in this workspace, to Erawan's control plane
    as {"channel", "agent", "text"} (Business Logic forward_builder_progress).
    Runs after the response; never raises."""
    try:
        _progress.forward_builder_progress(
            str(workspace_id), event, url=config.ERAWAN_BUILDER_PROGRESS_URL, key=config.ERAWAN_BUILDER_KEY,
            builder_workspace=_builder_workspace_id,
        )
    except Exception as exc:  # noqa: BLE001 — the page just ticks later
        logger.warning("erawan_builder: progress for %s not sent (%s)", event.get("target") or "", exc)
