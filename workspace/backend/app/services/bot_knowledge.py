# -*- coding: utf-8 -*-
"""
The workspace's knowledge base, for the bots that reach us over MCP (Grok
Bot, ChatGPT dots, and Pixel Bot through its workspace_issue tool): search
and read it through Knowledge operations, and create, edit and delete an entry.

What a bot may read, edit or delete is what the access model says the bot
itself may (app/services/access_model.py: explain), with one narrowing. A bot
other people can call (its owner granted it to the team's everyone group, a
group, people or other agents) reaches only entries open to it on their own:
public ones, ones shared with the bot, and its own. It does not inherit its
owner's private entries, or anyone in the room could have the bot read them
out or change them. A bot only its owner calls inherits the owner's access,
as on the web.

An entry a bot creates is the bot's own and public: everyone in the
workspace reads it. A bot cannot change who sees an entry. The writes go
through app/services/knowledge_write.py, the same checks the REST API makes.
With create_folder, a bot whose owner is a member of the team makes the
folder it names (Pixel Team #67), the same folder a person makes on the web.

Every call carries the wake's reference, so the tools only ever act as the
bot a wake was meant for, while the reference is fresh.
"""

from typing import Optional

from sqlalchemy import or_, select

from app.models import KnowledgeEntry, Workspace
from app.services import knowledge_write
from app.services.bot_paging import schemas

_FOLDER = ("A folder, e.g. \"Pixel Team\" or \"Pixel Team/Notes\"; leave out for none. "
           "An existing folder is found whatever its letter case.")
_CREATE_FOLDER = ("Make the folder, and any folder above it, when none has that name. "
                  "Allowed when your owner may make folders on the web (a team member).")

TOOLS = [
    {
        "name": "workspace_search_knowledge",
        "description": (
            "Search the team's knowledge base (shared documents) for what the message asks about. "
            "Returns the entries you may read: id, title, folder and why they matched."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "reference": {"type": "string", "description": "The wake payload's reference, exactly as received."},
                "query": {"type": "string", "description": "Words to look for; empty lists the most recent entries."},
            },
            "required": ["reference"],
            "additionalProperties": False,
        },
    },
    {
        "name": "workspace_read_knowledge",
        "description": (
            "Read one knowledge base entry in full, by the id workspace_search_knowledge gave, "
            "or by the slug of an @knowledge:<slug> in a message."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "reference": {"type": "string", "description": "The wake payload's reference, exactly as received."},
                "id": {"type": "string", "description": "The entry's id, or its slug."},
            },
            "required": ["reference", "id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "workspace_create_knowledge",
        "description": (
            "Add an entry to the team's knowledge base, when asked to write something down for the team. "
            "Everyone in the workspace can read it. Search first, and edit an entry that already covers it "
            "instead of adding a second one."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "reference": {"type": "string", "description": "The wake payload's reference, exactly as received."},
                "title": {"type": "string", "description": "The entry's title."},
                "content": {"type": "string", "description": "The entry's text, in Markdown."},
                "folder": {"type": "string", "description": _FOLDER},
                "create_folder": {"type": "boolean", "description": _CREATE_FOLDER},
                "description": {"type": "string", "description": "One line on what the entry is for."},
            },
            "required": ["reference", "title", "content"],
            "additionalProperties": False,
        },
    },
    {
        "name": "workspace_update_knowledge",
        "description": (
            "Edit a knowledge base entry, by its id or slug: only the fields given change. Content replaces "
            "the whole text, so read the entry first with workspace_read_knowledge."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "reference": {"type": "string", "description": "The wake payload's reference, exactly as received."},
                "id": {"type": "string", "description": "The entry's id, or its slug."},
                "title": {"type": "string", "description": "A new title."},
                "content": {"type": "string", "description": "The whole new text, in Markdown."},
                "folder": {"type": "string", "description": "A folder to move it to; \"\" for none."},
                "create_folder": {"type": "boolean", "description": _CREATE_FOLDER},
                "description": {"type": "string", "description": "A new one-line description."},
            },
            "required": ["reference", "id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "workspace_delete_knowledge",
        "description": "Delete a knowledge base entry, by its id or slug, only when asked to.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "reference": {"type": "string", "description": "The wake payload's reference, exactly as received."},
                "id": {"type": "string", "description": "The entry's id, or its slug."},
            },
            "required": ["reference", "id"],
            "additionalProperties": False,
        },
    },
]
TOOLS = schemas(TOOLS[:2]) + TOOLS[2:]
NAMES = {t["name"] for t in TOOLS}


def _find(db, workspace_id: str, entry_id) -> Optional[KnowledgeEntry]:
    """The active entry an id, a slug or an @knowledge:<slug> names."""
    if not isinstance(entry_id, str) or not entry_id.strip():
        return None
    key = entry_id.strip().removeprefix("@knowledge:")
    return db.execute(select(KnowledgeEntry).where(
        KnowledgeEntry.workspace_id == str(workspace_id), or_(KnowledgeEntry.id == key, KnowledgeEntry.slug == key),
        KnowledgeEntry.status == "active",
    ).limit(1)).scalars().first()


def _given(args: dict, key: str) -> Optional[str]:
    """A string argument, or None when it is left out or not a string."""
    v = args.get(key)
    return v if isinstance(v, str) else None


def _folder(db, workspace_id: str, owner_email: Optional[str], value: Optional[str], create: bool) -> Optional[str]:
    """The folder path `value` names (None leaves it as it is, "" is none).

    An existing folder is reused whatever its letter case, so a bot never
    adds a second "pixel team" beside "Pixel Team". With `create`, the
    missing folders on the way are added, one by one as the web adds them,
    when the bot's owner may add folders on the web: a member of the team,
    not a viewer or a guest. The caller commits them with the entry.
    """
    if value is None:
        return None
    path = knowledge_write.folder_path(value)
    found = knowledge_write.folder_named(db, workspace_id, path)
    if not path or found:
        return found or ""
    if not create:
        raise knowledge_write.Refused(404, f'Knowledge folder not found: "{path}". Call again with create_folder true to make it.')
    from app.access import _role_for_email, role_at_least
    workspace = db.get(Workspace, workspace_id)
    role = _role_for_email(db, workspace, owner_email) if workspace is not None and owner_email else None
    if not role_at_least(role, "member"):
        raise knowledge_write.Refused(403, "Only a member of the team may make folders, and your owner is not one. "
                                           "Use a folder that exists.")
    made = ""
    for part in path.split("/"):
        want = f"{made}/{part}" if made else part
        made = knowledge_write.folder_named(db, workspace_id, want) or knowledge_write.make_folder(db, workspace_id, want)
    return made


def write(db, name: str, workspace_id: str, agent_name: str, owner_email: Optional[str], args: dict, *, bot, may, revoke_link):
    """Create, edit or delete as the bot: (the answer, the event to emit or None)."""
    wid = str(workspace_id)
    source = f"openagents:{agent_name}"
    create_folder = args.get("create_folder") is True
    try:
        if name == "workspace_create_knowledge":
            title = (_given(args, "title") or "").strip()
            content = _given(args, "content")
            if not title or content is None:
                return "Give the entry a title and its content.", None
            folder = _folder(db, wid, owner_email, _given(args, "folder") or "", create_folder)
            entry, event = knowledge_write.create(
                db, wid, bot, title=title, content=content, folder=folder,
                description=_given(args, "description"), source=source, visibility="public")
            where = f" in {entry.folder_path}" if entry.folder_path else ""
            return f"Created \"{entry.title}\"{where}: id {entry.id}, @knowledge:{entry.slug}.", event
        entry = _find(db, wid, args.get("id"))
        if entry is None or not may(entry, "read"):
            return "No entry with that id that you may read.", None
        act = lambda e: may(e, "act")  # noqa: E731
        if name == "workspace_delete_knowledge":
            event = knowledge_write.delete(db, wid, entry, bot, source=source, may_act=act, revoke_link=revoke_link)
            return f"Deleted \"{entry.title}\".", event
        fields = {k: _given(args, k) for k in ("title", "content", "description", "folder")}
        if fields["title"] is not None:
            fields["title"] = fields["title"].strip() or None
        if all(v is None for v in fields.values()):
            return "Nothing to change: give a title, content, description or folder.", None
        # Only what the bot may act on gets a folder made for it.
        if fields["folder"] and not may(entry, "act"):
            raise knowledge_write.Refused(403, "No access to this knowledge entry")
        fields["folder"] = _folder(db, wid, owner_email, fields["folder"], create_folder)
        event = knowledge_write.update(db, wid, entry, bot, source=source, may_act=act, **fields)
        return f"Updated \"{entry.title}\": id {entry.id}, @knowledge:{entry.slug}.", event
    except knowledge_write.NulInMarkdown:
        db.rollback()
        raise
    except knowledge_write.Refused as r:
        db.rollback()
        return f"Refused: {r.message}", None
