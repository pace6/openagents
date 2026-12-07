# -*- coding: utf-8 -*-
"""
Approvals for the bots that run here or reach us over MCP (Pixel Team #41).

OpenAgents' approval system (POST /v1/approvals, the
team's approval policies, the "waiting for you" cards) was reachable only
from the agent-connector, so Pixel Bot, Hermes, Grok Bots and dots never
asked: they said they could not. These are the connector's own two tools,
same names and arguments (packages/agent-connector/src/mcp-server.js), for
/v1/bot-tools (with the run's reference) and the Grok and dot MCP servers.

One difference: they never wait. A pending request answers PENDING at once,
and when a person decides, the resolution message wakes the bot (routers/
approvals._resolve), which then carries on or stops.
"""

TOOLS = [
    {
        "name": "workspace_request_approval",
        "description": (
            "Ask a person for permission BEFORE doing something consequential: spending money or calling "
            "paid APIs, sending email or messages to customers or anyone outside the team, deleting data, "
            "deploying, pushing code, running commands with side effects, or anything irreversible you "
            "are unsure about. Ask instead of refusing. The team's policy decides: it may be approved at "
            "once, blocked, or wait for a person; when it waits, stop and end your turn, and the decision "
            "arrives as a new message in this room, mentioning you."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "reference": {"type": "string", "description": "The reference you were given, exactly as received."},
                "action": {"type": "string", "description": 'Short label of what you want to do, e.g. "Email 38 affected customers".'},
                "kind": {"type": "string", "enum": ["deploy", "spend", "external_send", "repo_read", "repo_write",
                                                    "data_delete", "shell", "other"],
                         "description": "deploy, spend (money or paid APIs), external_send (email or messages "
                                        "leaving the team), repo_read, repo_write, data_delete, shell, other."},
                "details": {"type": "string", "description": "What a reviewer needs to decide: the exact command, recipients, amount or URL."},
                "risk": {"type": "string", "enum": ["low", "medium", "high"], "description": "Your own estimate."},
            },
            "required": ["reference", "action", "kind"],
            "additionalProperties": False,
        },
    },
    {
        "name": "workspace_check_approval",
        "description": "The status of an approval you asked for earlier, by the id workspace_request_approval gave.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "reference": {"type": "string", "description": "The reference you were given, exactly as received."},
                "approval_id": {"type": "string", "description": "The approval id workspace_request_approval returned."},
            },
            "required": ["reference", "approval_id"],
            "additionalProperties": False,
        },
    },
]
NAMES = {t["name"] for t in TOOLS}


def describe(a) -> str:
    """The connector's formatApproval, for a bot that does not wait."""
    if a["resolved_by"] == "policy":
        who = "the team's policy"
    else:
        who, rank = a["resolved_by"] or "someone", a["resolved_by_role"]
        if a["resolved_by"] and rank:
            who = f"{who} ({rank})"
    note = f"\nNote from the approver: {a['note']}" if a["note"] else ""
    action, receipt = a["action"], f"(approval id: {a['id']})"
    if a["status"] == "approved":
        return f'APPROVED: "{action}" was approved by {who}. You may go ahead.{note}\n{receipt}'
    if a["status"] == "rejected":
        return (f'REJECTED: "{action}" was rejected by {who}. Do NOT do it. Say in the room what you would '
                f'have done and ask how to go on.{note}\n{receipt}')
    if a["status"] == "expired":
        return f'EXPIRED: nobody decided on "{action}" in time. Do not go ahead; ask in the room.\n{receipt}'
    role = {"admin": "an admin", "owner": "the team's owner"}.get(a["required_role"] or "", "a person")
    return (f'PENDING: "{action}" is waiting for {role} to approve. Do NOT go ahead. Tell the room you asked, '
            f"then end your turn: the decision arrives as a new message in this room, mentioning you."
            f"\n{receipt}")
