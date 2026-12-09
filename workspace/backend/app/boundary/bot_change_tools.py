"""File and knowledge tool entries that record changes after their state commits."""

from typing import Optional

from app.boundary.bot_resource_access import opened_message_files
from app.boundary.files import BotListing, EventRecorder, bot_read, file_writes
from app.boundary.knowledge import knowledge_writes, read_knowledge_tool, search_knowledge_tool
from app.business.file_writes import BotChange, BotUpload, BotWake, NoFileWrites
from app.business.files import AgentReader, FileRejected
from app.business.knowledge_writes import EntryEdit, NulInMarkdown, Refused
from app.business.owned_changes import EntryChangeKind
from app.models import Workspace
from app.services import bot_files
from app.services.bot_paging import InvalidCursor
from app.services.bot_tool_io import string_arg, text_result


def _wake(fields: dict) -> BotWake:
    """The room the bot was woken in (None for a one-to-one chat) and who wrote to it."""
    target = fields.get("c") or ""
    return BotWake(target.removeprefix("channel/") if target.startswith("channel/") else None,
                   str(fields.get("s") or ""))


def _upload(args: dict) -> BotUpload:
    return BotUpload(string_arg(args, "folder") or "", args.get("create_folder") is True, string_arg(args, "name"),
                     string_arg(args, "text"), string_arg(args, "base64"), string_arg(args, "url"),
                     string_arg(args, "content_type"), string_arg(args, "visibility"))


def _change(args: dict) -> BotChange:
    return BotChange(string_arg(args, "action"), string_arg(args, "path") or "", string_arg(args, "file_id"),
                     string_arg(args, "to") or "", args.get("create_folder") is True,
                     string_arg(args, "trash_id") or "")


async def call_file_tool(db, name: str, cfg, fields: dict, args: dict, owner_email: Optional[str] = None,
                         images: bool = True) -> dict:
    """One of the tools for the bot `cfg` on the wake `fields`, as an MCP tool result.

    `images`: whether the caller can take an MCP image (Pixel Bot's tool returns text only).
    """
    wid = str(cfg.workspace_id)
    if name == "workspace_read_file":
        wanted = (string_arg(args, "file_id") or "").strip()
        if wanted:
            match = next((found for found in opened_message_files(db, cfg, fields) if found.file.id == wanted), None)
            if match is not None:
                return bot_files.open_file(match.file, match.name, "attached to the message addressed to you", images,
                                           args, cfg, content=match.load)
        opened = bot_read(db, wid, cfg.agent_name, owner_email, wanted or None,
                          None if wanted else string_arg(args, "path"))
        if opened is None:
            return text_result(
                "No file with that file_id or path, attached to the message addressed to you "
                "or in Files, that you may read.", error=True,
            )
        return bot_files.open_file(opened.file, opened.file.filename, "in Files", images, args, cfg,
                                   content=opened.load)
    if name == "workspace_list_files":
        try:
            return bot_files.list_files(db, cfg, owner_email, args,
                                        listing=BotListing(db, wid, cfg.agent_name, owner_email))
        except InvalidCursor as exc:
            return text_result(str(exc), error=True)

    try:
        with file_writes(db, wid) as writes:
            if name == "workspace_upload_file":
                uploaded = await writes.bot_upload(cfg.agent_name, owner_email, _wake(fields), _upload(args))
                answer, changes = bot_files.upload_answer(uploaded), uploaded.changes
            else:
                changed = await writes.bot_change(cfg.agent_name, owner_email, _change(args))
                answer, changes = bot_files.change_answer(changed), changed.changes
    except NoFileWrites as exc:
        return text_result(exc.message, error=True)
    except FileRejected as exc:
        return text_result(f"Refused: {exc.message}", error=True)
    workspace = db.get(Workspace, wid)
    if workspace is not None:
        # The shared Workspace credential, read again for each event.
        EventRecorder(db, workspace, None).record(changes)
    return text_result(answer)


async def call_knowledge_tool(db, name: str, cfg, owner_email: Optional[str], args: dict) -> dict:
    """One of the tools for the bot `cfg` (a CloudAgentConfig), as an MCP tool result."""
    if name == "workspace_search_knowledge":
        try:
            return text_result(search_knowledge_tool(db, cfg.workspace_id, cfg.agent_name, owner_email, args))
        except InvalidCursor as exc:
            return text_result(str(exc), error=True)
    if name == "workspace_read_knowledge":
        try:
            got = read_knowledge_tool(db, cfg.workspace_id, cfg.agent_name, owner_email, args)
        except InvalidCursor as exc:
            return text_result(str(exc), error=True)
        return text_result(got) if got is not None else text_result("No entry with that id that you may read.", error=True)
    bot = AgentReader(cfg.agent_name, owner_email)
    try:
        with knowledge_writes(db, bot_workspace=lambda: cfg.workspace_id) as writes:
            workspace_id = str(cfg.workspace_id)
            if name == "workspace_create_knowledge":
                edited = writes.bot_create(
                    workspace_id, bot, (string_arg(args, "title") or "").strip(), string_arg(args, "content"),
                    string_arg(args, "folder") or "", string_arg(args, "description"), args.get("create_folder") is True,
                )
            elif name == "workspace_delete_knowledge":
                edited = writes.bot_delete(workspace_id, bot, args.get("id"))
            else:
                draft = EntryEdit(title=(string_arg(args, "title") or "").strip() or None,
                                  content=string_arg(args, "content"), description=string_arg(args, "description"),
                                  folder=string_arg(args, "folder"))
                edited = writes.bot_edit(workspace_id, bot, args.get("id"), draft, args.get("create_folder") is True)
    except NulInMarkdown as exc:
        return {**text_result(exc.message, error=True), "_meta": {"status": exc.status}}
    except Refused as exc:
        return text_result(exc.message, error=True)
    entry = edited.entry
    if edited.kind is EntryChangeKind.DELETED:
        return text_result(f'Deleted "{entry.title}".')
    if edited.kind is EntryChangeKind.CREATED:
        where = f" in {entry.folder_path}" if entry.folder_path else ""
        return text_result(f'Created "{entry.title}"{where}: id {entry.id}, @knowledge:{entry.slug}.')
    return text_result(f'Updated "{entry.title}": id {entry.id}, @knowledge:{entry.slug}.')
