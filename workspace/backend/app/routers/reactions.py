"""Human message reactions. One added on a bot's message wakes that bot (services/bot_reactions.py)."""
from typing import Optional
from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException
from pydantic import BaseModel, Field, field_validator
from pydantic_core import PydanticCustomError
from sqlalchemy import select
from sqlalchemy.orm import Session
from app.boundary.reactions import reaction_operations
from app.business.reactions import ReactionRefused, is_reactable
from app.database import get_db
from app.models import Channel
from app.routers.sharing import _load
from app.services.access_model import can_view_channel
from app.services.emoji_catalog import emoji_groups, reaction_emoji
from app.response import success_response
from app.services.event_store import EventStore, RawEventIds, Service

router = APIRouter(prefix="/v1/reactions", tags=["Reactions"])
class QueryInput(BaseModel):
    ids: list[str] = Field(max_length=200)

class ReactionInput(BaseModel):
    emoji: str = Field(min_length=1, max_length=32)
    active: bool

    @field_validator("emoji")
    @classmethod
    def validate_emoji(cls, value: str) -> str:
        try:
            return reaction_emoji(value)
        except ValueError:
            raise PydanticCustomError("invalid_emoji", "Choose one emoji") from None


@router.get('/catalog')
def get_catalog():
    return success_response(emoji_groups())


def _visible_ids(db, ctx, events):
    events = [event for event in events if event is not None
              and is_reactable(ctx.wid, event.network_id, event.type, event.source, event.payload)]
    room_names = {event.target[8:] for event in events if event.target.startswith("channel/")}
    visible_rooms = set()
    if room_names:
        rooms = db.scalars(
            select(Channel).where(Channel.workspace_id == ctx.wid, Channel.name.in_(room_names),
                                  Channel.status != "deleted")
        )
        visible_rooms = {room.name for room in rooms if can_view_channel(db, ctx.wid, ctx.viewer, room)}
    caller = f"human:{ctx.viewer.email}"
    return [
        event.id for event in events
        if (event.target[8:] in visible_rooms if event.target.startswith("channel/")
            else caller in (event.source, event.target))
    ]


@router.post('/query')
def query_reactions(body: QueryInput, network: str, db: Session = Depends(get_db), x_workspace_token: Optional[str]=Header(None), authorization: Optional[str]=Header(None)):
    ctx,err=_load(db,network,x_workspace_token,authorization)
    if err: return err
    if not ctx.viewer.is_human or not ctx.viewer.email:
        raise HTTPException(403,'Sign in to view reactions')
    events = EventStore(db, ctx.wid, Service()).get_events(RawEventIds(tuple(body.ids))).values()
    ids = _visible_ids(db, ctx, events)
    with reaction_operations(db, ctx.wid) as operations:
        return success_response(operations.summaries(ids, ctx.viewer.email))

@router.put('/{event_id}')
def set_reaction(event_id: str, body: ReactionInput, network: str, background_tasks: BackgroundTasks, db: Session = Depends(get_db), x_workspace_token: Optional[str]=Header(None), authorization: Optional[str]=Header(None)):
    ctx,err=_load(db,network,x_workspace_token,authorization)
    if err: return err
    try:
        with reaction_operations(db, ctx.wid, viewer=ctx.viewer, schedule=background_tasks.add_task) as operations:
            result = operations.set_reaction(ctx.wid, ctx.viewer, ctx.role, event_id, body.emoji, body.active)
    except ReactionRefused as exc:
        raise HTTPException(exc.status, str(exc)) from None
    return success_response(result)
