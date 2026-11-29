# -*- coding: utf-8 -*-
"""
Approvals for the bots that run here or reach us over MCP (Pixel Team #41).

OpenAgents' approval system (services/approvals.py: POST /v1/approvals, the
team's approval policies, the "waiting for you" cards) was reachable only
from the agent-connector, so Pixel Bot, Hermes, Grok Bots and dots never
asked: they said they could not. These are the connector's own two tools,
same names and arguments (packages/agent-connector/src/mcp-server.js), for
/v1/bot-tools (with the run's reference) and the Grok and dot MCP servers.

One difference: they never wait. A pending request answers PENDING at once,
and when a person decides, the resolution message wakes the bot (routers/
approvals._resolve), which then carries on or stops.
"""

from typing import Optional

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


def _text(t: str, error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": t}], "isError": error}


def describe(a) -> str:
    """The connector's formatApproval, for a bot that does not wait."""
    if a.resolved_by == "policy":
        who = "the team's policy"
    else:
        who = f"{a.resolved_by}{f' ({a.resolved_by_role})' if a.resolved_by_role else ''}" if a.resolved_by else "someone"
    note = f"\nNote from the approver: {a.note}" if a.note else ""
    if a.status == "approved":
        return f'APPROVED: "{a.action}" was approved by {who}. You may go ahead.{note}\n(approval id: {a.id})'
    if a.status == "rejected":
        return (f'REJECTED: "{a.action}" was rejected by {who}. Do NOT do it. Say in the room what you would '
                f'have done and ask how to go on.{note}\n(approval id: {a.id})')
    if a.status == "expired":
        return f'EXPIRED: nobody decided on "{a.action}" in time. Do not go ahead; ask in the room.\n(approval id: {a.id})'
    role = {"admin": "an admin", "owner": "the team's owner"}.get(a.required_role or "", "a person")
    return (f'PENDING: "{a.action}" is waiting for {role} to approve. Do NOT go ahead. Tell the room you asked, '
            f"then end your turn: the decision arrives as a new message in this room, mentioning you."
            f"\n(approval id: {a.id})")


def _requester(fields: dict) -> Optional[str]:
    s = fields.get("s") if isinstance(fields.get("s"), str) else ""
    return s[len("human:"):].lower() if s.startswith("human:") and "@" in s else None


def call(db, name: str, cfg, fields: dict, args: dict) -> dict:
    """One of the two tools for the bot `cfg`, in the room the reference names."""
    from app.models import ApprovalRequest, Workspace
    from app.services import approvals as svc

    channel = fields.get("c") if isinstance(fields.get("c"), str) else ""
    if name == "workspace_check_approval":
        wanted = str(args.get("approval_id") or "").strip()
        a = db.get(ApprovalRequest, wanted) if wanted else None
        if a is None or str(a.workspace_id) != str(cfg.workspace_id) or a.requested_by != cfg.agent_name:
            return _text("No approval with that id that you asked for.", error=True)
        return _text(describe(a))

    if not channel.startswith("channel/"):
        return _text("Approvals are asked for in a room, not in a direct chat: ask the person here instead.", error=True)
    kind = str(args.get("kind") or "other").strip().lower()
    if kind not in svc.ALL_KINDS:
        return _text(f"kind is one of {', '.join(svc.ALL_KINDS)}.", error=True)
    action = str(args.get("action") or "").strip()
    if not action:
        return _text("Say in action what you want to do.", error=True)
    risk = str(args.get("risk") or "").strip().lower() or None
    workspace = db.get(Workspace, str(cfg.workspace_id))
    a = svc.create_request(
        db, workspace,
        channel_name=channel[len("channel/"):],
        agent=cfg.agent_name,
        kind=kind,
        action=action[:500],
        details=(str(args.get("details") or "").strip()[:8000] or None),
        risk=risk if risk in ("low", "medium", "high") else None,
        requester_email=_requester(fields),
    )
    db.commit()
    return _text(describe(a))


def wakes_on_decision(db, a) -> bool:
    """True when the decided request is a cloud bot's own ask (not a sharing,
    public-link or service request, which have their own follow-ups)."""
    from sqlalchemy import select

    from app.models import CloudAgentConfig
    if a.kind not in ("deploy", "spend", "external_send", "repo_read", "repo_write", "data_delete", "shell", "other"):
        return False
    if a.status not in ("approved", "rejected"):
        return False
    return db.execute(select(CloudAgentConfig.id).where(
        CloudAgentConfig.workspace_id == str(a.workspace_id),
        CloudAgentConfig.agent_name == a.requested_by,
        CloudAgentConfig.status == "active",
    )).first() is not None
