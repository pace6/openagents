"""Thread-local collaboration settings, stored as an auditable settings event.

Uses the existing events table and index; no migration or workspace-agent edits.
Only this service's authorized endpoint writes these records.
"""
import time
import uuid
from app.models import EventRecord
from app.services.event_store import (
    Channel as EventChannel,
    EventMatch,
    EventStore,
    Latest,
    Order,
    Projection,
    Service,
)

EVENT_TYPE = 'workspace.thread.collaboration.updated'


def settings(db, workspace_id, channel_name):
    event = next(iter(EventStore(db, str(workspace_id), Service()).read_events(
        EventChannel(channel_name), Latest(1), EventMatch(type=EVENT_TYPE),
    )), None)
    return dict((event.payload or {}).get('agents') or {}) if event else {}


def save(db, workspace_id, channel_name, agent, instructions, review_after, actor):
    latest = next(iter(EventStore(db, str(workspace_id), Service()).read_events(
        EventChannel(channel_name), Latest(1, Order.NEWEST_BY_TIME), EventMatch(type=EVENT_TYPE), Projection.TIMESTAMP,
    )), 0)
    timestamp = max(time.time_ns() // 1_000_000, latest + 1)
    value = settings(db, workspace_id, channel_name)
    value[agent] = {'instructions': instructions, 'review_after': review_after}
    db.add(EventRecord(id=str(uuid.uuid4()), network_id=str(workspace_id), type=EVENT_TYPE,
        source=f'human:{actor}', target=f'channel/{channel_name}', visibility='channel',
        payload={'agents': value}, metadata_={'target_agents': ['__no_response__']}, timestamp=timestamp))
    return value


def instruction_blocks(db, workspace_id, channel_name, targets):
    values = settings(db, workspace_id, channel_name)
    result = {}
    for agent in targets:
        setting = values.get(agent) or {}
        text = str(setting.get('instructions') or '').strip()
        review_after = setting.get('review_after')
        if review_after:
            text += f'\nReview outputs from {review_after}. Report findings and required corrections in this thread.'
        if text.strip():
            result[agent] = text.strip()
    return result


def instructions_for(db, workspace_id, channel_target, agent) -> str:
    """The room's own instructions for one bot, as a block for a run's input or a
    thread's text; "" when there are none, outside a room, or with the feature off.
    The chat path gets them in its system prompt (cloud_agent); the bots that run
    elsewhere (Pixel Bot, Hermes, Grok Bot, dots) get this block (Pixel Team #35)."""
    from app.config import config
    if not config.THREAD_COLLABORATION_ENABLED or not (channel_target or '').startswith('channel/'):
        return ''
    try:
        text = instruction_blocks(db, workspace_id, channel_target[len('channel/'):], [agent]).get(agent, '')
    except Exception:
        return ''
    if not text:
        return ''
    return ("Instructions for you in this room, set in the room's settings by the people who run it. "
            "Follow them here, unless the person asking says otherwise:\n" + text[:10000])


def apply_instructions(event, context):
    from app.config import config
    if event is None or event.type != 'workspace.message.posted':
        return
    event.metadata.pop('thread_agent_instructions', None)
    if not (event.target or '').startswith('channel/'):
        return
    targets = event.metadata.get('target_agents') or []
    if targets:
        blocks = instruction_blocks(context.extra['db'], context.extra['workspace'].id,
            event.target[len('channel/'):], targets) if config.THREAD_COLLABORATION_ENABLED else {}
        handoff = event.metadata.get('orchestration') or {}
        if handoff.get('action') == 'next' and handoff.get('agent') in targets:
            name = handoff['agent']
            blocks[name] = (blocks.get(name, '') + '\nNext task for this request: ' + handoff['task']).strip()
        event.metadata['thread_agent_instructions'] = blocks
