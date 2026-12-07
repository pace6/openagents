"""File and knowledge tool entries that record changes after their state commits."""

from typing import Optional

from app.boundary.bot_resource_access import bot_file_access, bot_resource_access, knowledge_reader, message_files
from app.boundary.files import BotListing, bot_read, file_content
from app.boundary.owned_change_recording import record_entry_change, record_file_change
from app.models import Workspace
from app.services import bot_files, bot_knowledge, knowledge_write
from app.services import files_write as fw
from app.services.access_model import role_for_email
from app.services.bot_paging import InvalidCursor
from app.services.bot_tool_io import string_arg, text_result


def _file_write_error(db, cfg, owner_email: Optional[str]) -> Optional[str]:
    """Why the bot may not change Files, or None when it may."""
    owner = (owner_email or "").strip().lower()
    if not owner:
        return "You have no owner in this team, so you cannot change Files."
    workspace = db.get(Workspace, str(cfg.workspace_id))
    if workspace is None or role_for_email(db, workspace, owner) is None:
        return "Your owner is no longer in this team, so you cannot change Files."
    return None


async def call_file_tool(db, name: str, cfg, fields: dict, args: dict, owner_email: Optional[str] = None,
                         images: bool = True) -> dict:
    """One of the tools for the bot `cfg` on the wake `fields`, as an MCP tool result.

    `images`: whether the caller can take an MCP image (Pixel Bot's tool returns text only).
    """
    wid = str(cfg.workspace_id)
    if name == "workspace_read_file":
        wanted = (string_arg(args, "file_id") or "").strip()
        if wanted:
            match = next(((r, n) for r, n in message_files(db, cfg, fields) if r.id == wanted), None)
            if match is not None:
                return bot_files.open_file(match[0], match[1], "attached to the message addressed to you", images,
                                           args, cfg, content=lambda: file_content(db, wid, match[0]))
        record = bot_read(db, wid, cfg.agent_name, owner_email, wanted or None,
                          None if wanted else string_arg(args, "path"))
        if record is None:
            return text_result(
                "No file with that file_id or path, attached to the message addressed to you "
                "or in Files, that you may read.", error=True,
            )
        return bot_files.open_file(record, record.filename, "in Files", images, args, cfg,
                                   content=lambda: file_content(db, wid, record))
    if name == "workspace_list_files":
        try:
            return bot_files.list_files(db, cfg, owner_email, args,
                                        listing=BotListing(db, wid, cfg.agent_name, owner_email))
        except InvalidCursor as exc:
            return text_result(str(exc), error=True)

    problem = _file_write_error(db, cfg, owner_email)
    if problem:
        return text_result(problem, error=True)
    try:
        if name == "workspace_upload_file":
            answer, events = await bot_files.upload(db, cfg, fields, owner_email, args)
        else:
            _, may = bot_file_access(db, cfg, owner_email)
            answer, events = bot_files.manage(db, cfg, args, may=may)
    except fw.Refused as r:
        db.rollback()
        return text_result(f"Refused: {r.message}", error=True)
    workspace = db.get(Workspace, str(cfg.workspace_id))
    for event in events if workspace is not None else []:
        record_file_change(db, workspace, event, token=workspace.password_hash)
    return text_result(answer)


async def call_knowledge_tool(db, name: str, cfg, owner_email: Optional[str], args: dict) -> dict:
    """One of the tools for the bot `cfg` (a CloudAgentConfig), as an MCP tool result."""
    def knowledge_access():
        return bot_resource_access(db, cfg.workspace_id, cfg.agent_name, owner_email)

    if name == "workspace_search_knowledge":
        try:
            may_read = knowledge_reader(db, cfg.workspace_id, cfg.agent_name, owner_email)
            return text_result(bot_knowledge.search(
                db, cfg.workspace_id, cfg.agent_name, owner_email, args.get("query"),
                args=args, may_read=may_read,
            ))
        except InvalidCursor as exc:
            return text_result(str(exc), error=True)
    if name == "workspace_read_knowledge":
        try:
            def may_read(entry):
                return knowledge_reader(db, cfg.workspace_id, cfg.agent_name, owner_email)(entry)

            got = bot_knowledge.read(db, cfg.workspace_id, cfg.agent_name, owner_email, args.get("id"),
                                     args=args, may_read=may_read)
        except InvalidCursor as exc:
            return text_result(str(exc), error=True)
        return text_result(got) if got is not None else text_result("No entry with that id that you may read.", error=True)
    try:
        bot, may = knowledge_access()
        answer, event = bot_knowledge.write(db, name, cfg.workspace_id, cfg.agent_name, owner_email, args,
                                            bot=bot, may=may)
    except knowledge_write.NulInMarkdown as exc:
        return {**text_result(exc.message, error=True), "_meta": {"status": exc.status}}
    if event is None:
        return text_result(answer, error=True)
    workspace = db.get(Workspace, str(cfg.workspace_id))
    if workspace is not None:
        record_entry_change(db, workspace, event, token=workspace.password_hash)
    return text_result(answer)
