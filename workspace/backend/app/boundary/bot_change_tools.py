"""File and knowledge tool entries that record changes after their state commits."""

from typing import Optional

from app.boundary.owned_change_recording import record_entry_change, record_file_change
from app.models import Workspace
from app.services import bot_files, bot_knowledge, knowledge_write
from app.services import files_write as fw
from app.services.bot_paging import InvalidCursor


async def call_file_tool(db, name: str, cfg, fields: dict, args: dict, owner_email: Optional[str] = None,
                         images: bool = True) -> dict:
    """One of the tools for the bot `cfg` on the wake `fields`, as an MCP tool result.

    `images`: whether the caller can take an MCP image (Pixel Bot's tool returns text only).
    """
    if name == "workspace_read_file":
        wanted = (bot_files._given(args, "file_id") or "").strip()
        if wanted:
            match = next(((r, n) for r, n in bot_files._files(db, cfg, fields) if r.id == wanted), None)
            if match is not None:
                return bot_files._opened(match[0], match[1], "attached to the message addressed to you", images, args, cfg)
        _, may = bot_files._access(db, cfg, owner_email)
        record = bot_files._record(db, cfg, may, wanted or None, None if wanted else bot_files._given(args, "path"))
        if record is None:
            return bot_files._text(
                "No file with that file_id or path, attached to the message addressed to you "
                "or in Files, that you may read.", error=True,
            )
        return bot_files._opened(record, record.filename, "in Files", images, args, cfg)
    if name == "workspace_list_files":
        try:
            return bot_files.list_files(db, cfg, owner_email, args)
        except InvalidCursor as exc:
            return bot_files._text(str(exc), error=True)

    problem = bot_files._writer(db, cfg, owner_email)
    if problem:
        return bot_files._text(problem, error=True)
    try:
        if name == "workspace_upload_file":
            answer, events = await bot_files.upload(db, cfg, fields, owner_email, args)
        else:
            answer, events = bot_files.manage(db, cfg, owner_email, args)
    except fw.Refused as r:
        db.rollback()
        return bot_files._text(f"Refused: {r.message}", error=True)
    workspace = db.get(Workspace, str(cfg.workspace_id))
    for event in events if workspace is not None else []:
        record_file_change(db, workspace, event, token=workspace.password_hash)
    return bot_files._text(answer)


async def call_knowledge_tool(db, name: str, cfg, owner_email: Optional[str], args: dict) -> dict:
    """One of the tools for the bot `cfg` (a CloudAgentConfig), as an MCP tool result."""
    def text(t: str, error: bool = False) -> dict:
        return {"content": [{"type": "text", "text": t}], "isError": error}
    if name == "workspace_search_knowledge":
        try:
            return text(bot_knowledge.search(db, cfg.workspace_id, cfg.agent_name, owner_email, args.get("query"), args=args))
        except InvalidCursor as exc:
            return text(str(exc), error=True)
    if name == "workspace_read_knowledge":
        try:
            got = bot_knowledge.read(db, cfg.workspace_id, cfg.agent_name, owner_email, args.get("id"), args=args)
        except InvalidCursor as exc:
            return text(str(exc), error=True)
        return text(got) if got is not None else text("No entry with that id that you may read.", error=True)
    try:
        answer, event = bot_knowledge.write(db, name, cfg.workspace_id, cfg.agent_name, owner_email, args)
    except knowledge_write.NulInMarkdown as exc:
        return {**text(exc.message, error=True), "_meta": {"status": exc.status}}
    if event is None:
        return text(answer, error=True)
    workspace = db.get(Workspace, str(cfg.workspace_id))
    if workspace is not None:
        record_entry_change(db, workspace, event, token=workspace.password_hash)
    return text(answer)
