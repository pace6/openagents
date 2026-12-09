"""Human message reactions. One added on a bot's message wakes that bot (services/bot_reactions.py)."""
from typing import Optional
from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException
from pydantic import BaseModel, Field, field_validator
from pydantic_core import PydanticCustomError
from sqlalchemy import select
from sqlalchemy.orm import Session
from app.business.reactions import ReactionChange, plan_reaction, wakes_reaction_author
from app.database import get_db
from app.models import MessageReaction, Channel
from app.routers.sharing import _load
from app.services.access_model import can_view_channel
from app.services.emoji_catalog import emoji_groups, reaction_emoji
from app.response import success_response
from app.services.event_store import EventStore, RawEventIds, RowConsistency, Service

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


def _is_reactable(ctx, event):
    # People react to people's messages and to bots' answers (Pixel Team's
    # long press). One on a bot's answer wakes that bot (set_reaction).
    return (
        event is not None
        and event.network_id == ctx.wid
        and event.type == "workspace.message.posted"
        and event.source.startswith(("human:", "openagents:"))
        and (event.payload or {}).get("message_type", "chat") == "chat"
    )


def _visible_ids(db, ctx, events):
    events = [event for event in events if _is_reactable(ctx, event)]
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


def _summary(db, ids, email):
    # Who gave each emoji, in the order they gave it (Pixel Team shows their
    # faces; founder, 2026-11-27: "it doesn't say who"). Only people who may
    # read the message see this, as they see who wrote in it.
    result={key:[] for key in ids}
    rows=db.execute(select(MessageReaction).where(MessageReaction.event_id.in_(ids))
                    .order_by(MessageReaction.created_at, MessageReaction.user_email)).scalars()
    grouped={}
    for row in rows:
        item=grouped.setdefault((row.event_id,row.emoji),{'emoji':row.emoji,'count':0,'mine':False,'people':[]})
        item['count']+=1
        item['mine'] |= row.user_email==email
        item['people'].append(row.user_email)
    for (event_id,emoji), item in sorted(grouped.items()):
        result[event_id].append(item)
    return result

@router.post('/query')
def query_reactions(body: QueryInput, network: str, db: Session = Depends(get_db), x_workspace_token: Optional[str]=Header(None), authorization: Optional[str]=Header(None)):
    ctx,err=_load(db,network,x_workspace_token,authorization)
    if err: return err
    if not ctx.viewer.is_human or not ctx.viewer.email:
        raise HTTPException(403,'Sign in to view reactions')
    events = EventStore(db, ctx.wid, Service()).get_events(RawEventIds(tuple(body.ids))).values()
    ids = _visible_ids(db, ctx, events)
    return success_response(_summary(db,ids,ctx.viewer.email))

@router.put('/{event_id}')
def set_reaction(event_id: str, body: ReactionInput, network: str, background_tasks: BackgroundTasks, db: Session = Depends(get_db), x_workspace_token: Optional[str]=Header(None), authorization: Optional[str]=Header(None)):
    ctx,err=_load(db,network,x_workspace_token,authorization)
    if err: return err
    if not ctx.viewer.is_human or not ctx.viewer.email or ctx.role not in ('member','admin','owner'):
        raise HTTPException(403,'Sign in as a workspace member to react')
    # Lock the message so concurrent toggles cannot create duplicate reactions.
    event = EventStore(db, ctx.wid, Service()).get_events(
        RawEventIds((event_id,)), RowConsistency.FOR_UPDATE,
    ).get(event_id)
    if not _visible_ids(db, ctx, [event]):
        raise HTTPException(404,'Message not found')
    key=(event_id,ctx.viewer.email,body.emoji)
    existing=db.get(MessageReaction,key)
    change = plan_reaction(body.active, existing is not None)
    if change is ReactionChange.ADD:
        db.add(MessageReaction(event_id=event_id,user_email=ctx.viewer.email,emoji=body.emoji))
    elif change is ReactionChange.REMOVE:
        db.delete(existing)
    db.commit()
    if change is ReactionChange.ADD and wakes_reaction_author(event.source):
        # The bot learns of it now, as feedback it may answer (Pixel Team #21).
        from app.services.bot_reactions import wake
        background_tasks.add_task(wake, str(ctx.wid), event_id, ctx.viewer.email, body.emoji)
    return success_response(_summary(db,[event_id],ctx.viewer.email)[event_id])
