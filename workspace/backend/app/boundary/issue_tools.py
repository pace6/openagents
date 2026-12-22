"""Map the existing bot issue tool arguments and receipts to the Issues port."""

from app.boundary.issues import issue_discussions, issue_operations
from app.business.issues import (
    STATUSES, TEAM_BOARD, TEAM_NAME, BotIssueChange, BotIssueDraft, CatalogBoard, IssueFilter, IssueListQuery, IssueRejected,
    parse_bot_issue_number,
)
from app.services.bot_paging import Document, InvalidCursor, Page, batches
from app.services.cloud_agent import speaker_label

from app.services.bot_issues import tool_text


def _string(args, key):
    value = args.get(key)
    return value.strip() if isinstance(value, str) else ""


def _label(source, name, empty="user"):
    if source and source.startswith("human:"):
        return speaker_label(source, {"sender_display_name": name})
    return name or (source or "").partition(":")[2] or empty


def _board_names(operations):
    return {board.id: board.name for board in operations.board_catalog()}


def _plain_boards(boards):
    return "Boards: " + "; ".join([TEAM_NAME, *boards.values()])


def _board_page(operations, workspace, args):
    page = Page.open(args, "boards", workspace)
    rows = [f"{TEAM_NAME} (id team)"] + [f"{name} (id {id_})" for id_, name in _board_names(operations).items()]
    return tool_text(page.render(rows[page.offset:], header="Boards:"))


def _list(operations, workspace, args, asker):
    boards = _board_names(operations)
    board_name = _string(args, "board")
    board = None
    if board_name:
        if board_name.casefold() in (TEAM_NAME.casefold(), TEAM_BOARD):
            board = CatalogBoard(None)
        else:
            board_id = next((i for i, n in boards.items() if board_name == i or n.casefold() == board_name.casefold()), None)
            if board_id is None:
                return tool_text(f'No board is named "{board_name}". {_plain_boards(boards)}', error=True)
            board = CatalogBoard(board_id)
    status = _string(args, "status").lower() or "active"
    if status not in (*STATUSES, "active", "all"):
        return tool_text("status is one of active, open, in_progress, paused, verifying, closed, all.", error=True)
    wanted = _string(args, "assignee")
    assignees = ()
    if wanted and wanted.casefold() != "none":
        person = asker.removeprefix("human:") if wanted.casefold() == "asker" else wanted.removeprefix("human:")
        address = f"human:{person.lower()}" if "@" in person else operations.person_address(person)
        if address is None:
            return tool_text(f'"{wanted}" is not a person. Use "asker", a team member\'s id (workspace_list_people) '
                             'or email, or "none".', error=True)
        assignees = (address,)
    filters = IssueFilter(board, status if status in STATUSES else None, status == "active",
                          assignees, unassigned=wanted.casefold() == "none")
    limit = args.get("limit")
    limit = max(1, limit) if type(limit) is int else 20
    page = Page.open(args, "issues", workspace, board_name, status, wanted, asker, limit)
    total = operations.count_issues(filters)
    rows = batches(lambda offset, size: operations.search_issues(
        IssueListQuery(filters, offset, size, bot_order=True)
    ).issues, page.offset)
    lines = (
        f"#{i.number} {i.title} | {i.status} | {boards.get(i.board_id, TEAM_NAME)} | "
        f"{_label(i.assignee, i.assignee_name, 'no one')} | "
        f"updated {i.updated_at.strftime('%Y-%m-%d') if i.updated_at else '-'}"
        for i in rows
    )
    return tool_text(page.render(lines, header=f"Issues ({status}), {total} matching, most recently updated first.",
                                 limit=limit, empty="No issues match."))


def _read(operations, workspace, args):
    number = parse_bot_issue_number(args.get("number"))
    if number is None:
        return tool_text("Name the issue by its number (12 for #12).", error=True)
    try:
        issue = operations.read_issue_record(number)
    except IssueRejected:
        return tool_text(f"There is no issue #{number}. List the issues to find its number.", error=True)
    page = Page.open(args, "issue", workspace, issue.id)
    boards = _board_names(operations)
    head = (
        f"#{issue.number} {issue.title} | {issue.status} | {boards.get(issue.board_id, TEAM_NAME)} | "
        f"{_label(issue.assignee, issue.assignee_name, 'no one')} | "
        f"opened by {_label(issue.created_by, issue.created_by_name)}"
    )

    def items():
        if not page.offset:
            yield Document(issue.description or "(no description)")
        for comment in batches(lambda offset, size: operations.stored_comments(issue, offset, size), max(0, page.offset - 1)):
            when = comment.created_at.strftime("%Y-%m-%d %H:%M") if comment.created_at else "-"
            author = _label(comment.author, comment.author_name)
            handle = f"@{comment.author.removeprefix('openagents:')}, " if comment.author.startswith("openagents:") else ""
            yield f"- {author} ({handle}{when}, id {comment.id}): {comment.content or ''}"

    return tool_text(page.render(items(), header=head, remaining="older issue comments", reverse=True, keep_first=True))


def _create(operations, agent, room, args, asker):
    draft = BotIssueDraft(_string(args, "title"), _string(args, "description"), _string(args, "board"),
                          _string(args, "assignee"), args.get("create_board") is True, room.removeprefix("channel/"))
    made = operations.bot_open_issue(agent, asker, draft)
    issue = made.issue
    where = f'on the new board "{made.board_name}"' if made.made_board else f'on "{made.board_name}"'
    given = f", given to {made.assignee_name}" if made.assignee_name else ""
    return tool_text(f'Opened issue #{issue.number} "{issue.title}" {where}{given}, linked to this thread. Say #{issue.number} in your reply.')


def _update(operations, agent, args, asker):
    change = BotIssueChange(_string(args, "title"), _string(args, "description"), _string(args, "status").lower(),
                            _string(args, "board"), _string(args, "assignee"), args.get("create_board") is True)
    result = operations.bot_update_issue(agent, asker, args.get("number"), change)
    if not result.changes:
        return tool_text(f"#{result.number} already is that way; nothing changed.")
    return tool_text(f'#{result.number} "{result.title}": ' + ", ".join(result.changes) + f". Say #{result.number} in your reply.")


def call_issue_tool(db, workspace_id, agent, name, args, *, room="", asker="", network_entry=False):
    """A bot's issue tool. The create tool links the room from the run's context, or the name the network
    entry supplies, when that room exists, without checking the bot's membership of it; its receipt says
    it linked to the thread even when the context was a DM or the room was absent. A refusal returns a tool
    error; the signed run entry returns one too for an invalid or expired reference or a removed agent.
    """
    workspace = str(workspace_id)
    if name == "workspace_comment_issue":
        with issue_discussions(db, workspace) as operations:
            try:
                issue = operations.bot_comment(args.get("number"), agent, _string(args, "text"))
            except IssueRejected as exc:
                return tool_text(str(exc), error=True)
        return tool_text(f'Commented on #{issue.number} "{issue.title}". Say #{issue.number} in your reply.')
    with issue_operations(db, workspace) as operations:
        try:
            if name == "workspace_list_boards":
                return (tool_text(_plain_boards(_board_names(operations))) if network_entry
                        else _board_page(operations, workspace, args))
            if name == "workspace_list_issues":
                return _list(operations, workspace, args, asker)
            if name == "workspace_read_issue":
                return _read(operations, workspace, args)
            if name == "workspace_update_issue":
                return _update(operations, agent, args, asker)
            return _create(operations, agent, room, args, asker)
        except (InvalidCursor, IssueRejected) as exc:
            return tool_text(str(exc), error=True)
