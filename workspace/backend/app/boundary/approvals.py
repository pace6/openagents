"""Approval entry scopes for HTTP and signed bot tools."""

from contextlib import contextmanager
from typing import cast

from app import access
from app.business.access import ApprovalCaller
from app.business.approval_policy import KINDS, RISKS, ActionKind, ApprovalRefused, normalize_email
from app.business.approvals import ActionApproval, ApprovalPort
from app.services.bot_approvals import describe

_operations: ApprovalPort


def bind_approvals(operations: ApprovalPort, open_scope):
    global _operations, _open_scope
    _operations, _open_scope = operations, open_scope


@contextmanager
def approval_operations(db, workspace):
    with _open_scope(db, workspace):
        yield _operations


def approval_caller(token: str | None, authorization: str | None) -> ApprovalCaller:
    bearer = access.extract_bearer(authorization)
    claims = access.verify_identity_claims(bearer) if bearer and not access.repeats_machine_token(token, authorization) else None
    return ApprovalCaller(normalize_email((claims or {}).get("email")), authorization, token)


def call_approval_tool(db, name, cfg, fields, args):
    def text(message, error=False):
        return {"content": [{"type": "text", "text": message}], "isError": error}

    channel = fields.get("c") if isinstance(fields.get("c"), str) else ""
    if name == "workspace_check_approval":
        wanted = str(args.get("approval_id") or "").strip()
        with approval_operations(db, cfg.workspace_id) as operations:
            try:
                approval = operations.read_approval(str(cfg.workspace_id), wanted, cfg.agent_name)
            except ApprovalRefused:
                return text("No approval with that id that you asked for.", error=True)
        return text(describe(approval))
    if not channel.startswith("channel/"):
        return text("Approvals are asked for in a room, not in a direct chat: ask the person here instead.", error=True)
    kind = str(args.get("kind") or "other").strip().lower()
    if kind not in KINDS:
        return text(f"kind is one of {', '.join(KINDS)}.", error=True)
    action = str(args.get("action") or "").strip()
    if not action:
        return text("Say in action what you want to do.", error=True)
    risk = str(args.get("risk") or "").strip().lower() or None
    source = fields.get("s") if isinstance(fields.get("s"), str) else ""
    requester = source.removeprefix("human:").lower() if source.startswith("human:") and "@" in source else None
    request = ActionApproval(
        channel.removeprefix("channel/"), cfg.agent_name, cast(ActionKind, kind), action[:500],
        (str(args.get("details") or "").strip()[:8000] or None), risk if risk in RISKS else None,
        requester_email=requester, include_owner_on_receipt=False,
    )
    with approval_operations(db, cfg.workspace_id) as operations:
        return text(describe(operations.request_approval(str(cfg.workspace_id), request)))
