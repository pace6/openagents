"""Knowledge tool catalogue for signed and hosted bot entries."""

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
