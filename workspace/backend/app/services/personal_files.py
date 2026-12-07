"""Default organization only; file ownership and visibility remain independent."""
from urllib.parse import quote
from app.services.thread_activity import reply_requester


def personal_folder(email):
    return f"people/{quote(email.strip().lower(), safe='@')}" if email else None


def default_file_folder(db, workspace_id, viewer, channel_name=None, dm_with=None):
    """Where a file sent with a bare name goes (services/chat_files, pixel-team
    #151): the room's folder for the day, the one-to-one chat's (`dm_with`, the
    other side), else the sender's own; a bot's, the person who asked it."""
    from app.services import chat_files
    if viewer.kind == "human" and viewer.email:
        me, person = f"human:{viewer.email.strip().lower()}", viewer.email
    elif viewer.kind == "agent":
        me, person = f"openagents:{viewer.agent_name}", None
        if channel_name:
            person = reply_requester(db, str(workspace_id), me, f"channel/{channel_name}", {})
        person = person or viewer.owner_email
    else:
        return None
    other = chat_files.dm_address(db, workspace_id, dm_with) if dm_with and not channel_name else None
    return chat_files.default_folder(db, workspace_id, room=channel_name,
                                     dm=(me, other) if other and other != me else None, person=person)
