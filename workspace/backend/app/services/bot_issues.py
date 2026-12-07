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
from typing import Optional

from sqlalchemy import select

from app.models import CloudAgentConfig, Issue, Workspace, WorkspaceMember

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
from app.services.bot_paging import schemas

_READ_TOOLS = {"workspace_list_boards", "workspace_list_issues", "workspace_read_issue"}
TOOLS = [schemas([tool])[0] if tool["name"] in _READ_TOOLS else tool for tool in TOOLS]
NAMES = {t["name"] for t in TOOLS}


def tool_text(t: str, error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": t}], "isError": error}


def _numbered(db, workspace_id: str, args: dict, lock: bool = False):
    """The issue `args["number"]` names (12, "12" or "#12"), or the error to answer with."""
    number = args.get("number")
    if isinstance(number, str) and number.strip().lstrip("#").isdigit():
        number = int(number.strip().lstrip("#"))
    if not isinstance(number, int) or isinstance(number, bool):
        return None, tool_text("Name the issue by its number (12 for #12).", error=True)
    query = select(Issue).where(Issue.workspace_id == str(workspace_id), Issue.number == number)
    issue = db.execute(query.with_for_update() if lock else query).scalar_one_or_none()
    if issue is None:
        return None, tool_text(f"There is no issue #{number}. List the issues to find its number.", error=True)
    return issue, None


def _shown(db, workspace_id: str, agent_name: str) -> str:
    member = db.get(WorkspaceMember, (str(workspace_id), agent_name))
    return member.display_name if member and member.display_name else agent_name


def comment_issue(db, workspace_id: str, agent_name: str, args: dict) -> dict:
    """A comment on an issue, as a person writes one on the Issues page (routers/issues.add_comment).

    Its people and those @mentioned are told as of a person's comment. An
    @bot in it hands that bot no work: only a person's comment does.
    """
    from app.routers.issues import _add_comment, _notify_issue_activity

    wid = str(workspace_id)
    text = args.get("text").strip() if isinstance(args.get("text"), str) else ""
    if not text:
        return tool_text("A comment needs text.", error=True)
    issue, error = _numbered(db, wid, args, lock=True)
    if issue is None:
        return error
    actor, shown = f"openagents:{agent_name}", _shown(db, wid, agent_name)
    _add_comment(db, issue, actor, text[:50000], "comment", author_name=shown)
    _notify_issue_activity(db, db.get(Workspace, wid), issue, actor, shown, text, "commented on")
    db.commit()
    return tool_text(f"Commented on #{issue.number} \"{issue.title}\". Say #{issue.number} in your reply.")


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
