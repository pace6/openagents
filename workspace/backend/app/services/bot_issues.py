# -*- coding: utf-8 -*-
"""
Issues for the bots that reach us over MCP (Grok Bot, ChatGPT dots): see the
boards, make a board, open an issue. Founder, 2026-11-27: "bot able to create
Issue, given Board (can create if no board available)". A bot also reads one
issue in full, comments on it and rewrites its description (Pixel Team #47).

An issue a bot opens is the bot's (created_by openagents:<name>) and is linked
to the thread the bot was called in, so it shows there. A board a bot makes
belongs to the bot's owner, the person who may rename or delete it, as if
they had made it. The board is named; an unknown name makes it, when the
call asks to. "Team issues", the workspace's own board, is always there.
An issue may go to a person of the team: the one who called the bot
("asker", the wake's source) or one named by email, told as the web tells
an assignee.

Like the thread tools, each call carries the wake's reference, so the tools
only act as the bot a wake was meant for, in the thread it was called in.

Bots the workspace runs (Hermes, Pixel Bot) call none of our MCP servers: each
run carries a reference of its own and a note saying how to use it, and the
bot posts it to /v1/bot-tools (routers/bot_tools.py). Agents through the
connector call the same tools with their machine token, naming the thread.
Founder, 2026-11-27: "ทำ 1", every kind of bot opens issues.
"""

import time
import uuid
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import func, select

from app.models import Channel, CloudAgentConfig, Issue, IssueBoard, Workspace, WorkspaceMember

TEAM_NAME = "Team issues"

TOOLS = [
    {
        "name": "workspace_list_boards",
        "description": "The team's issue boards, by name. \"Team issues\" is always there.",
        "inputSchema": {
            "type": "object",
            "properties": {"reference": {"type": "string", "description": "The wake payload's reference, exactly as received."}},
            "required": ["reference"],
            "additionalProperties": False,
        },
    },
    {
        "name": "workspace_list_issues",
        "description": (
            "The team's issues, newest change first: number, title, status, board, who has it. "
            "Open and in-progress ones unless status says otherwise."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "reference": {"type": "string", "description": "The wake payload's reference, exactly as received."},
                "board": {"type": "string", "description": "Only this board's issues, by name."},
                "status": {"type": "string", "enum": ["active", "open", "in_progress", "paused", "verifying", "closed", "all"],
                           "description": "\"active\" (open, in progress and verifying) unless asked otherwise."},
                "assignee": {"type": "string", "description": "\"asker\" for the person who called you, a team member's email, or \"none\" for no one."},
                "limit": {"type": "integer", "description": "How many, 20 unless asked; at most 50."},
            },
            "required": ["reference"],
            "additionalProperties": False,
        },
    },
    {
        "name": "workspace_update_issue",
        "description": (
            "Change an issue by its number: close or reopen it (status), move it to another board, "
            "give it to someone, or rename it. Say what changed and the issue's number in your reply."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "reference": {"type": "string", "description": "The wake payload's reference, exactly as received."},
                "number": {"type": "integer", "description": "The issue's number (12 for #12)."},
                "status": {"type": "string", "enum": ["open", "in_progress", "paused", "verifying", "closed"]},
                "board": {"type": "string", "description": "Move it to this board, by name (\"Team issues\" for the team's own)."},
                "create_board": {"type": "boolean", "description": "Make the board when no board has this name."},
                "assignee": {"type": "string", "description": "\"asker\" for the person who called you, a team member's email, or \"none\"."},
                "title": {"type": "string", "description": "A new title."},
                "description": {"type": "string", "description": (
                    "A new description, in Markdown. It replaces the whole text: read the issue first "
                    "(workspace_read_issue). To add a finding or a note, comment instead (workspace_comment_issue).")},
            },
            "required": ["reference", "number"],
            "additionalProperties": False,
        },
    },
    {
        "name": "workspace_read_issue",
        "description": "One issue by its number, in full: its title, status, board, who has it, description and comments.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "reference": {"type": "string", "description": "The wake payload's reference, exactly as received."},
                "number": {"type": "integer", "description": "The issue's number (12 for #12)."},
            },
            "required": ["reference", "number"],
            "additionalProperties": False,
        },
    },
    {
        "name": "workspace_comment_issue",
        "description": (
            "Comment on an issue by its number: a finding, a result, a note for whoever works on it. "
            "Its people are told; @name tells a person, but does not hand a bot work. "
            "Say the issue's number in your reply."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "reference": {"type": "string", "description": "The wake payload's reference, exactly as received."},
                "number": {"type": "integer", "description": "The issue's number (12 for #12)."},
                "text": {"type": "string", "description": "The comment, in Markdown."},
            },
            "required": ["reference", "number", "text"],
            "additionalProperties": False,
        },
    },
    {
        "name": "workspace_create_issue",
        "description": (
            "Open an issue on a board, linked to this thread. Name the board; with create_board true, "
            "a board of that name is made when there is none. Without a board it goes to \"Team issues\". "
            "Say the issue's number in your reply (#12)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "reference": {"type": "string", "description": "The wake payload's reference, exactly as received."},
                "title": {"type": "string", "description": "A short title."},
                "description": {"type": "string", "description": "What is to be done, in Markdown."},
                "board": {"type": "string", "description": "The board's name; leave out for \"Team issues\"."},
                "create_board": {"type": "boolean", "description": "Make the board when no board has this name."},
                "assignee": {"type": "string", "description": "Who it goes to: \"asker\" for the person who called you, or a team member's email. Leave out for no one."},
            },
            "required": ["reference", "title"],
            "additionalProperties": False,
        },
    },
]
from app.services.bot_paging import Document, InvalidCursor, Page, batches, schemas

_READ_TOOLS = {"workspace_list_boards", "workspace_list_issues", "workspace_read_issue"}
TOOLS = [schemas([tool])[0] if tool["name"] in _READ_TOOLS else tool for tool in TOOLS]
NAMES = {t["name"] for t in TOOLS}


def _text(t: str, error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": t}], "isError": error}


def _boards(db, workspace_id: str) -> list:
    return list(db.execute(
        select(IssueBoard).where(IssueBoard.workspace_id == str(workspace_id)).order_by(IssueBoard.created_at, IssueBoard.id)
    ).scalars().all())


def list_boards(db, workspace_id: str) -> str:
    names = [TEAM_NAME] + [b.name for b in _boards(db, workspace_id)]
    return "Boards: " + "; ".join(names)


def read_boards(db, workspace_id, args):
    page = Page.open(args, "boards", workspace_id)
    boards = [f"{TEAM_NAME} (id team)"] + [f"{board.name} (id {board.id})" for board in _boards(db, workspace_id)]
    return _text(page.render(boards[page.offset:], header="Boards:"))


_STATUSES = {"open", "in_progress", "paused", "verifying", "closed"}


def list_issues(db, workspace_id: str, args: dict, asker: str = "") -> dict:
    """What the team's people see on the Issues page, as lines a bot can read back."""
    wid = str(workspace_id)
    query = select(Issue).where(Issue.workspace_id == wid)
    boards = {b.id: b.name for b in _boards(db, wid)}
    board_name = args.get("board").strip() if isinstance(args.get("board"), str) else ""
    if board_name:
        if board_name.casefold() in (TEAM_NAME.casefold(), "team"):
            query = query.where(Issue.board_id.is_(None))
        else:
            board_id = next((i for i, n in boards.items() if board_name == i or n.casefold() == board_name.casefold()), None)
            if board_id is None:
                return _text(f'No board is named "{board_name}". {list_boards(db, wid)}', error=True)
            query = query.where(Issue.board_id == board_id)
    status = args.get("status") if isinstance(args.get("status"), str) else ""
    status = status.strip().lower() or "active"
    if status == "active":
        from app.routers.issues import ACTIVE_STATUSES
        query = query.where(Issue.status.in_(ACTIVE_STATUSES))
    elif status in _STATUSES:
        query = query.where(Issue.status == status)
    elif status != "all":
        return _text('status is one of active, open, in_progress, paused, verifying, closed, all.', error=True)
    wanted = args.get("assignee").strip() if isinstance(args.get("assignee"), str) else ""
    if wanted.casefold() == "none":
        query = query.where((Issue.assignee.is_(None)) | (Issue.assignee == ""))
    elif wanted:
        email = asker.removeprefix("human:") if wanted.casefold() == "asker" else wanted.removeprefix("human:")
        if "@" not in email:
            return _text(f'"{wanted}" is not a person. Use "asker", a team member\'s email, or "none".', error=True)
        query = query.where(func.lower(Issue.assignee) == f"human:{email.lower()}")
    limit = args.get("limit")
    limit = max(1, limit) if type(limit) is int else 20
    try:
        page = Page.open(args, "issues", wid, board_name, status, wanted, asker, limit)
    except InvalidCursor as exc:
        return _text(str(exc), error=True)
    total = db.execute(select(func.count()).select_from(query.subquery())).scalar() or 0
    query = query.order_by(Issue.updated_at.desc(), Issue.id.desc())
    rows = batches(lambda offset, size: db.scalars(query.offset(offset).limit(size)).all(), page.offset)
    lines = (
        f"#{i.number} {i.title} | {i.status} | {boards.get(i.board_id, TEAM_NAME)} | "
        f"{_person_label(i.assignee, i.assignee_name, 'no one')} | "
        f"updated {i.updated_at.strftime('%Y-%m-%d') if i.updated_at else '-'}"
        for i in rows
    )
    return _text(page.render(lines, header=f"Issues ({status}), {total} matching, most recently updated first.",
                             limit=limit, empty="No issues match."))


def _numbered(db, workspace_id: str, args: dict, lock: bool = False):
    """The issue `args["number"]` names (12, "12" or "#12"), or the error to answer with."""
    number = args.get("number")
    if isinstance(number, str) and number.strip().lstrip("#").isdigit():
        number = int(number.strip().lstrip("#"))
    if not isinstance(number, int) or isinstance(number, bool):
        return None, _text("Name the issue by its number (12 for #12).", error=True)
    query = select(Issue).where(Issue.workspace_id == str(workspace_id), Issue.number == number)
    issue = db.execute(query.with_for_update() if lock else query).scalar_one_or_none()
    if issue is None:
        return None, _text(f"There is no issue #{number}. List the issues to find its number.", error=True)
    return issue, None


def _shown(db, workspace_id: str, agent_name: str) -> str:
    member = db.get(WorkspaceMember, (str(workspace_id), agent_name))
    return member.display_name if member and member.display_name else agent_name


def update_issue(db, workspace_id: str, agent_name: str, args: dict, asker: str = "") -> dict:
    """What a person may change on the Issues page (routers/issues.update_issue), asked of the bot.

    Status, board, title and description, as anyone in the team may; who has
    it, only when the bot or the person who asked it opened the issue or has
    it now, the rule the page keeps. Each change is written on the issue as
    the page writes it, and its people are told of a new status or assignee.
    """
    from fastapi import HTTPException

    from app.routers.issues import (
        TEAM_BOARD, _add_comment, _change_status, _lock_card_order, _resolve_assignee,
        _share_workspace_key, _signal_people, _snippet_of,
    )

    wid = str(workspace_id)
    board_name = args.get("board").strip() if isinstance(args.get("board"), str) else ""
    _share_workspace_key(db, wid)
    board_id, board_label, create_board = None, TEAM_NAME, False
    if board_name:
        if board_name.casefold() not in (TEAM_NAME.casefold(), "team"):
            board = next((b for b in _boards(db, wid) if b.name.casefold() == board_name.casefold()), None)
            if board is None and args.get("create_board") is not True:
                return _text(f'No board is named "{board_name}". List the boards, or call again with create_board true.', error=True)
            create_board = board is None
            board_id, board_label = (str(uuid.uuid4()), board_name[:120]) if create_board else (board.id, board.name)
        _lock_card_order(db, wid, board_id or TEAM_BOARD)
        if board_id and not create_board:
            # The name was resolved before waiting. Re-read the destination and
            # hold its FK key before locking the issue, including with v52 deletes.
            board_label = db.scalar(select(IssueBoard.name).where(
                IssueBoard.workspace_id == wid, IssueBoard.id == board_id
            ).with_for_update(read=True, key_share=True))
            if board_label is None:
                return _text(f'The board "{board_name}" was deleted. List the boards again.', error=True)
    issue, error = _numbered(db, wid, args, lock=True)
    if issue is None:
        return error
    number = issue.number
    workspace = db.get(Workspace, wid)
    actor = f"openagents:{agent_name}"
    shown = _shown(db, wid, agent_name)
    changed = []

    status = args.get("status").strip().lower() if isinstance(args.get("status"), str) else ""
    if status and status not in _STATUSES:
        return _text("status is one of open, in_progress, paused, verifying, closed.", error=True)

    wanted = args.get("assignee").strip() if isinstance(args.get("assignee"), str) else ""
    new_assignee = new_name = None
    if wanted:
        asked_by = asker.lower() if asker.startswith("human:") else ""
        allowed = {actor, asked_by} - {""}
        if not allowed & {(issue.created_by or "").lower(), (issue.assignee or "").lower()}:
            return _text(f"Only whoever opened #{number} or has it now may give it to someone else.", error=True)
        if wanted.casefold() != "none":
            email = asker.removeprefix("human:") if wanted.casefold() == "asker" else wanted.removeprefix("human:")
            try:
                new_assignee, new_name = _resolve_assignee(db, workspace, actor, f"human:{email}") if "@" in email else (None, None)
            except HTTPException:
                new_assignee = None
            if not new_assignee:
                return _text(f'"{wanted}" is not a person of this team. Use "asker", a team member\'s email, or "none".', error=True)

    if board_name:
        if create_board:
            owner = _owner_of(db, wid, agent_name)
            db.add(IssueBoard(id=board_id, workspace_id=wid, name=board_label,
                              created_by=f"human:{owner}" if owner else actor))
            db.flush()
        if board_id != issue.board_id:
            issue.move_to_board(board_id)
            _add_comment(db, issue, actor, f"moved this issue to {board_label}", "activity", author_name=shown)
            changed.append(f'moved to "{board_label}"')

    if wanted and new_assignee != issue.assignee:
        if new_assignee:
            roster = {p["source"]: p for p in issue.participants or []}
            roster[new_assignee] = {"source": new_assignee, "name": new_name}
            issue.participants = list(roster.values())
        issue.assignee, issue.assignee_name = new_assignee, new_name
        _add_comment(db, issue, actor, f"assigned this issue to {new_name}" if new_name else "removed the assignment",
                     "activity", author_name=shown)
        if new_assignee:
            _signal_people(db, workspace, issue, actor, {new_assignee.removeprefix("human:")}, "issue",
                           f"{shown} assigned you {issue.title}", _snippet_of(issue.description))
        changed.append(f"given to {new_name}" if new_name else "given to no one")

    title = args.get("title").strip() if isinstance(args.get("title"), str) else ""
    if title and title != issue.title:
        issue.title = title[:240]
        changed.append(f'renamed "{issue.title}"')

    # As the page saves it (routers/issues.update_issue): no entry of its own on the issue.
    description = args.get("description").strip() if isinstance(args.get("description"), str) else ""
    if description and description != (issue.description or ""):
        issue.description = description[:50000]
        changed.append("description rewritten")

    if status and status != issue.status:
        changed.append(f"{issue.status} → {status}")
        _change_status(db, workspace, issue, actor, shown, status)

    if not changed:
        db.rollback()
        return _text(f"#{number} already is that way; nothing changed.")
    issue.updated_at = datetime.now(timezone.utc)
    db.commit()
    return _text(f"#{number} \"{issue.title}\": " + ", ".join(changed) + f". Say #{number} in your reply.")


# What the bot reads back of one issue: the comments people wrote, not each
# status change, and only the issue's own; replies in the threads linked to it
# keep those threads' visibility (routers/issues.get_issue).
_READ_KINDS = ("comment", "result")


def _person_label(source: str | None, display_name: str | None, empty: str = "user") -> str:
    if source and source.startswith("human:"):
        from app.services.cloud_agent import speaker_label

        return speaker_label(source, {"sender_display_name": display_name})
    return display_name or (source or "").partition(":")[2] or empty


def read_issue(db, workspace_id: str, args: dict) -> dict:
    from app.models import IssueComment

    wid = str(workspace_id)
    issue, error = _numbered(db, wid, args)
    if issue is None:
        return error
    try:
        page = Page.open(args, "issue", wid, issue.id)
    except InvalidCursor as exc:
        return _text(str(exc), error=True)
    boards = {b.id: b.name for b in _boards(db, wid)}
    query = select(IssueComment).where(IssueComment.issue_id == issue.id, IssueComment.kind.in_(_READ_KINDS))
    query = query.order_by(IssueComment.created_at.desc(), IssueComment.id.desc())
    head = (
        f"#{issue.number} {issue.title} | {issue.status} | {boards.get(issue.board_id, TEAM_NAME)} | "
        f"{_person_label(issue.assignee, issue.assignee_name, 'no one')} | "
        f"opened by {_person_label(issue.created_by, issue.created_by_name)}"
    )
    def items():
        if not page.offset:
            yield Document(issue.description or "(no description)")
        comments = batches(lambda offset, size: db.scalars(query.offset(offset).limit(size)).all(), max(0, page.offset - 1))
        for c in comments:
            when = c.created_at.strftime("%Y-%m-%d %H:%M") if c.created_at else "-"
            author = _person_label(c.author, c.author_name)
            handle = f"@{c.author.removeprefix('openagents:')}, " if c.author.startswith("openagents:") else ""
            yield f"- {author} ({handle}{when}, id {c.id}): {c.content or ''}"
    try:
        return _text(page.render(items(), header=head, remaining="older issue comments", reverse=True, keep_first=True))
    except InvalidCursor as exc:
        return _text(str(exc), error=True)


def comment_issue(db, workspace_id: str, agent_name: str, args: dict) -> dict:
    """A comment on an issue, as a person writes one on the Issues page (routers/issues.add_comment).

    Its people and those @mentioned are told as of a person's comment. An
    @bot in it hands that bot no work: only a person's comment does.
    """
    from app.routers.issues import _add_comment, _notify_issue_activity

    wid = str(workspace_id)
    text = args.get("text").strip() if isinstance(args.get("text"), str) else ""
    if not text:
        return _text("A comment needs text.", error=True)
    issue, error = _numbered(db, wid, args, lock=True)
    if issue is None:
        return error
    actor, shown = f"openagents:{agent_name}", _shown(db, wid, agent_name)
    _add_comment(db, issue, actor, text[:50000], "comment", author_name=shown)
    _notify_issue_activity(db, db.get(Workspace, wid), issue, actor, shown, text, "commented on")
    db.commit()
    return _text(f"Commented on #{issue.number} \"{issue.title}\". Say #{issue.number} in your reply.")


def _owner_of(db, workspace_id: str, agent_name: str) -> Optional[str]:
    m = db.get(WorkspaceMember, (str(workspace_id), agent_name))
    return (m.owner_email or "").strip().lower() or None if m else None


def create_issue(db, workspace_id: str, agent_name: str, channel_target: str, args: dict, asker: str = "") -> dict:
    from fastapi import HTTPException

    from app.routers.issues import _link_thread, _resolve_assignee, _signal_people, _snippet_of

    title = (args.get("title") or "").strip() if isinstance(args.get("title"), str) else ""
    if not title:
        return _text("An issue needs a title.", error=True)
    description = (args.get("description") or "").strip() if isinstance(args.get("description"), str) else ""
    board_name = (args.get("board") or "").strip() if isinstance(args.get("board"), str) else ""
    wid = str(workspace_id)
    workspace = db.get(Workspace, wid)
    actor = f"openagents:{agent_name}"

    wanted = (args.get("assignee") or "").strip() if isinstance(args.get("assignee"), str) else ""
    assignee = assignee_name = None
    if wanted:
        email = asker.removeprefix("human:") if wanted.casefold() == "asker" and asker.startswith("human:") else wanted.removeprefix("human:")
        try:
            assignee, assignee_name = _resolve_assignee(db, workspace, actor, f"human:{email}") if "@" in email else (None, None)
        except HTTPException:
            assignee = None
        if not assignee:
            return _text(f'"{wanted}" is not a person of this team. Use "asker", a team member\'s email, or leave assignee out.', error=True)

    board_id, board_label, made = None, TEAM_NAME, False
    if board_name and board_name.casefold() not in (TEAM_NAME.casefold(), "team"):
        board = next((b for b in _boards(db, wid) if b.name.casefold() == board_name.casefold()), None)
        if board is None:
            if args.get("create_board") is not True:
                return _text(f'No board is named "{board_name}". List the boards, or call again with create_board true.', error=True)
            owner = _owner_of(db, wid, agent_name)
            board = IssueBoard(workspace_id=wid, name=board_name[:120],
                               created_by=f"human:{owner}" if owner else f"openagents:{agent_name}")
            db.add(board)
            db.flush()
            made = True
        board_id, board_label = board.id, board.name

    member = db.get(WorkspaceMember, (wid, agent_name))
    # Consecutive numbers, as the issues API takes them (routers/issues.py).
    db.execute(select(Workspace.id).where(Workspace.id == wid).with_for_update())
    number = (db.execute(select(func.max(Issue.number)).where(Issue.workspace_id == wid)).scalar() or 0) + 1
    shown = member.display_name if member and member.display_name else agent_name
    issue = Issue(
        number=number, board_id=board_id, workspace_id=wid,
        title=title[:240], description=description[:50000],
        created_by=actor, created_by_name=shown, assignee=assignee, assignee_name=assignee_name,
        # On the issue, so "@<bot>" in a comment hands it more work (routers/issues.py).
        participants=[{"source": actor, "name": shown}] + ([{"source": assignee, "name": assignee_name}] if assignee else []),
    )
    db.add(issue)
    db.flush()
    name = (channel_target or "").removeprefix("channel/")
    channel = db.execute(select(Channel).where(Channel.workspace_id == wid, Channel.name == name)).scalar_one_or_none() if name else None
    if channel is not None:
        _link_thread(db, issue, channel)
    if assignee:
        _signal_people(db, workspace, issue, actor, {assignee.removeprefix("human:")}, "issue",
                       f"{shown} assigned you {issue.title}", _snippet_of(issue.description))
    issue.updated_at = datetime.now(timezone.utc)
    db.commit()
    where = f'on the new board "{board_label}"' if made else f'on "{board_label}"'
    given = f", given to {assignee_name}" if assignee else ""
    return _text(f"Opened issue #{issue.number} \"{issue.title}\" {where}{given}, linked to this thread. Say #{issue.number} in your reply.")


def call(db, name: str, cfg, fields: dict, args: dict) -> dict:
    """One of the tools for the bot `cfg` (a CloudAgentConfig) on the thread a wake named."""
    if name == "workspace_list_boards":
        try:
            return read_boards(db, cfg.workspace_id, args)
        except InvalidCursor as exc:
            return _text(str(exc), error=True)
    if name == "workspace_list_issues":
        return list_issues(db, cfg.workspace_id, args, fields.get("s") or "")
    if name == "workspace_update_issue":
        return update_issue(db, cfg.workspace_id, cfg.agent_name, args, fields.get("s") or "")
    if name == "workspace_read_issue":
        return read_issue(db, cfg.workspace_id, args)
    if name == "workspace_comment_issue":
        return comment_issue(db, cfg.workspace_id, cfg.agent_name, args)
    return create_issue(db, cfg.workspace_id, cfg.agent_name, fields.get("c") or "", args, fields.get("s") or "")


# ---------------------------------------------------------------------------
# A run's own reference (Hermes, Pixel Bot)
# ---------------------------------------------------------------------------

RUN_PURPOSE = "workspace-run"
# As long as a run may take (hermes_agent._RUN_TIMEOUT), and a little more.
RUN_AGE = 35 * 60
BOT_TOOLS_PATH = "/v1/bot-tools"


def run_reference(cfg, channel_target: str, source: str, event_id: Optional[str] = None, depth: int = 0) -> str:
    """What a run of the bot `cfg` in this thread, for this message, may use the tools with.

    The message (`e`) and the run's depth (`d`) let workspace_post_reply over
    /v1/mcp/bot answer that message as the run's own answer would."""
    from app.services.grokbot_agent import _sign
    fields = {"a": cfg.id, "c": channel_target, "s": source or "", "t": int(time.time())}
    if event_id:
        fields["e"] = str(event_id)
    if depth:
        fields["d"] = int(depth)
    return _sign(RUN_PURPOSE, fields)


def mcp_note() -> str:
    """The lines a run carries when its bot reaches us over /v1/mcp/bot (routers/bot_mcp.py)."""
    return (
        "[Workspace tools] Your MCP server \"workspace\" acts for this message in this room. "
        "workspace_post_reply posts your answer here, with text and files (file_ids or paths in Files): "
        "once you post with it, your final answer is not posted again, so put everything in that post. "
        "The team's Files: workspace_list_files, workspace_read_file, workspace_upload_file (when asked to "
        "save a file there, or to send one: upload it, then attach the file_id to workspace_post_reply) and "
        "workspace_manage_files. A file you make on your computer reaches neither this room nor Files by "
        "itself: it is in Files once workspace_upload_file answers Saved with a file_id, and in the room once "
        "your post carries it, so never say you sent or attached a file before that, and never ask the person "
        "to find or drag it, since they cannot reach your computer. Rooms: workspace_room_activity, "
        "workspace_read_room, workspace_search_rooms; they show only rooms the person asking may see "
        "themselves, so never tell a room about another room's private messages. The knowledge base: "
        "workspace_search_knowledge, workspace_read_knowledge, and when asked to write something down, "
        "workspace_create_knowledge or workspace_update_knowledge (workspace_delete_knowledge only when asked). "
        "Issues: workspace_list_boards, workspace_list_issues, workspace_create_issue, workspace_update_issue, "
        "workspace_read_issue, workspace_comment_issue; say an issue's number (#12) in your reply. Before "
        "anything consequential (spending, sending anything outside the team, deleting, deploying, running "
        "commands) ask instead of refusing: workspace_request_approval; if it answers PENDING, tell the room "
        "you asked and end your turn. Never curl or script the Workspace's URL: use these tools."
    )


def run_note(reference: str, tool_only: bool = False) -> str:
    """The lines a run's input carries: how to open an issue from this message.

    `tool_only`: the bot has a workspace_issue tool and its computer cannot
    reach the URL (Pixel Bot). Told how to POST it as well, it wrote scripts
    to the URL and waited out their timeouts instead of calling the tool
    (2026-11-27), so it is told the tool alone.
    """
    from app.config import config
    url = f"{config.PUBLIC_API_BASE.rstrip('/')}{BOT_TOOLS_PATH}"
    if tool_only:
        return (
            "[Workspace issues] Your workspace_issue tool is the only way to this Workspace's issues: call it "
            "with url " + url + " and reference " + reference + ". Never curl, fetch or script that URL; your "
            'computer cannot reach it. tool "workspace_list_issues" lists the issues (board, status '
            'active|open|in_progress|paused|verifying|closed|all, assignee asker|<email>|none, limit); '
            '"workspace_create_issue" opens one (title, description, board, create_board, assignee "asker"); '
            '"workspace_update_issue" changes one by number (status open|in_progress|paused|verifying|closed to close or '
            'reopen it, board and create_board to move it, assignee, title, description, which replaces the whole '
            'text); "workspace_read_issue" (number) reads one in full; "workspace_comment_issue" (number, text) '
            'adds a finding or a note to one; "workspace_list_boards" names the boards. Say an issue\'s number '
            "(#12) in your reply. These six are all there is (no deleting: close it instead): for anything else "
            "about issues, say so. "
            "The same workspace_issue tool, url and reference also reach the rooms you are in: "
            'tool "workspace_room_activity" (hours, default 24) for what was said lately in each of them, '
            'for "what went on today" or "which rooms did you talk in"; "workspace_read_room" (room) for '
            'one room in full; "workspace_search_rooms" (query) for where something was said. And the '
            'team\'s knowledge base: "workspace_search_knowledge" (query), "workspace_read_knowledge" (id), '
            'and when asked to write something down for the team, "workspace_create_knowledge" (title, content, '
            'folder, create_folder true to make a folder that is not there yet, description; everyone in the '
            'workspace reads it), "workspace_update_knowledge" (id, and the '
            'title, content, folder or description that change; content replaces the whole text, so read it '
            'first) and "workspace_delete_knowledge" (id, only when asked to). '
            'And the team\'s Files: "workspace_list_files" (folder, recursive, or trash true for the trash), '
            '"workspace_read_file" (file_id or path; a text file\'s text) and, when asked to, '
            '"workspace_upload_file" (folder, create_folder true to make a folder that is not there yet, name, '
            'and one of text, base64 or url; visibility public or private, else the room\'s people see it) and '
            '"workspace_manage_files" (action create_folder, move, trash or restore; path or file_id, to for '
            'move, trash_id for restore). Nothing in Files is deleted for good: trash, which restore undoes. '
            "A file you make on your computer reaches neither this room nor Files by itself (your answer is text "
            "only): it is in Files once workspace_upload_file answers Saved with a file_id, so say where it is "
            "then, and never say you sent or attached a file before that. A file you cannot give as text, base64 "
            "or url (a video, anything over a few kilobytes) cannot get there yet: say so plainly, and never ask "
            "the person to find or drag it, since they cannot reach your computer. "
            "They show only rooms the person asking may see themselves; never tell a room about another "
            "room's private messages. Before anything consequential (spending, sending anything outside "
            'the team, deleting, deploying, running commands) ask instead of refusing: tool '
            '"workspace_request_approval" (action, kind deploy|spend|external_send|repo_read|repo_write|'
            'data_delete|shell|other, details, risk); if it answers PENDING, tell the room you asked and end '
            'your turn, the decision comes back as a message mentioning you; "workspace_check_approval" '
            "(approval_id) reads one. Give a tool's arguments in args, for example "
            '{"tool": "workspace_room_activity", "args": {"hours": 24}}. '
            "The reference works for this message only."
        )
    return (
        "[Workspace issues] When asked to file work as an issue: with a workspace_issue tool, call it with url "
        + url + " and reference " + reference + "; otherwise POST " + url + " with JSON "
        '{"reference": "' + reference + '", "tool": "workspace_create_issue", "args": {"title": "...", '
        '"description": "...", "board": "<board name, optional>", "create_board": false, "assignee": "asker"}}. '
        'tool "workspace_list_boards" (args {}) names the boards. "assignee": "asker" gives it to the person '
        "who asked you; leave it out for no one. Say the issue's number (#12) in your reply. "
        'To see the issues, tool "workspace_list_issues" (args {"board": "<optional>", "status": "active|open|'
        'in_progress|paused|verifying|closed|all", "assignee": "asker|<email>|none", "limit": 20}). '
        'To change one, tool "workspace_update_issue" (args {"number": 12, "status": "closed", "board": "...", '
        '"assignee": "...", "title": "...", "description": "..."}, only what changes; a description replaces '
        'the whole text). To read one in full, tool "workspace_read_issue" (args {"number": 12}); to add a '
        'finding or a note, tool "workspace_comment_issue" (args {"number": 12, "text": "..."}). '
        "These six tools are all there is (no deleting: close it instead): for anything else about issues, "
        "say so instead of trying another way. "
        "The reference works for this message only."
    )


def call_with_reference(db, reference: str, name: str, args: dict) -> dict:
    """A tool for the run a reference names, if it is fresh and its bot is still in the team."""
    from app.services.grokbot_agent import _unsign
    fields = _unsign(RUN_PURPOSE, reference if isinstance(reference, str) else "", RUN_AGE)
    from app.services import bot_approvals, bot_files, bot_knowledge, bot_rooms
    if not fields or not isinstance(fields.get("c"), str) or name not in (
            NAMES | bot_rooms.NAMES | bot_knowledge.NAMES | bot_approvals.NAMES | bot_files.NAMES):
        return _text("This reference has expired or the tool is unknown. Ask again in the thread.", error=True)
    cfg = db.get(CloudAgentConfig, fields.get("a"))
    member = db.get(WorkspaceMember, (str(cfg.workspace_id), cfg.agent_name)) if cfg else None
    if cfg is None or member is None or member.status == "removed":
        return _text("This bot is no longer in the team.", error=True)
    args = args if isinstance(args, dict) else {}
    if name in bot_rooms.NAMES:
        return bot_rooms.call(db, name, cfg, fields, args)
    if name in bot_approvals.NAMES:
        return bot_approvals.call(db, name, cfg, fields, args)
    if name in bot_knowledge.NAMES:
        # Run from a threadpool route (app/routers/bot_tools.py), so it may own an event loop.
        import asyncio
        return asyncio.run(bot_knowledge.call(db, name, cfg, member.owner_email, args))
    if name in bot_files.NAMES:
        import asyncio
        # The answer reaches the bot as text only, so a photo is not sent as an image.
        return asyncio.run(bot_files.call(db, name, cfg, fields, args, member.owner_email, images=False))
    return call(db, name, cfg, fields, args)

