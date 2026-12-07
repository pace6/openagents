"""Translate approval and policy HTTP requests into Approval operations."""

from typing import cast

from fastapi import APIRouter, BackgroundTasks, Depends, Header, Path, Query
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.access import verify_workspace_access
from app.boundary.approvals import approval_caller, approval_operations
from app.business.approvals import ActionApproval, ApprovalDecision, ApprovalQuery, DecisionKind
from app.business.approval_policy import KINDS, WORKSPACE_SCOPE, ActionKind, ApprovalRefused, PolicyRule as ApprovalPolicyRule
from app.database import get_db
from app.response import ResponseCode, json_response, success_response
from app.routers.network import _resolve_workspace, _verify_workspace_access
from app.services.visibility import caller_email

router = APIRouter(prefix="/v1", tags=["Approvals"])


class CreateApprovalRequest(BaseModel):
    network: str
    channel: str
    kind: str = "other"
    action: str | None = None
    details: str | None = None
    risk: str | None = None
    source: str | None = None
    assignee_email: str | None = None
    requester_email: str | None = None


class ResolveApprovalRequest(BaseModel):
    network: str
    note: str | None = None


class PolicyRule(BaseModel):
    kind: str
    policy: str
    description: str | None = None
    approver_email: str | None = None


class UpdatePolicyRequest(BaseModel):
    network: str
    channel: str | None = None
    rules: list[PolicyRule]


def _load(db, network, token, authorization):
    workspace = _resolve_workspace(db, network)
    if workspace is None:
        return None, json_response(ResponseCode.NOT_FOUND, "Network not found")
    if not _verify_workspace_access(workspace, token, authorization):
        return None, json_response(ResponseCode.UNAUTHORIZED, "Invalid credentials")
    return workspace, None


@router.post("/approvals")
def create_approval(
    body: CreateApprovalRequest,
    db: Session = Depends(get_db),
    x_workspace_token: str | None = Header(None),
    authorization: str | None = Header(None),
):
    workspace, error = _load(db, body.network, x_workspace_token, authorization)
    if error:
        return error
    kind = (body.kind or "other").strip().lower()
    if kind not in KINDS:
        return json_response(ResponseCode.BAD_REQUEST, "Unsupported approval kind")
    if not body.action or not body.action.strip():
        return json_response(ResponseCode.BAD_REQUEST, "action is required")
    if not body.channel or not body.channel.strip():
        return json_response(ResponseCode.BAD_REQUEST, "channel is required")
    agent = (body.source or "").strip().removeprefix("openagents:") or "unknown"
    request = ActionApproval(
        body.channel.strip(), agent, cast(ActionKind, kind), body.action, body.details,
        (body.risk or "").lower() or None, body.assignee_email, body.requester_email,
    )
    with approval_operations(db, workspace.id) as operations:
        return success_response(operations.request_approval(workspace, request))


@router.get("/approvals")
def list_approvals(
    network: str = Query(...),
    status: str | None = Query(None, description="pending | approved | rejected | expired"),
    channel: str | None = Query(None),
    kind: str | None = Query(None, description="deploy | …"),
    assignee: str | None = Query(None, description='"me" (signed-in caller) or an email'),
    limit: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_db),
    x_workspace_token: str | None = Header(None),
    authorization: str | None = Header(None),
):
    workspace, error = _load(db, network, x_workspace_token, authorization)
    if error:
        return error
    who = assignee.strip().lower() if assignee else None
    if who == "me":
        who = caller_email(db, authorization)
        if not who:
            return json_response(ResponseCode.FORBIDDEN, "Sign in to list approvals assigned to you")
    query = ApprovalQuery(status, channel, kind.strip().lower() if kind else None, who, limit)
    with approval_operations(db, workspace.id) as operations:
        return success_response(operations.list_approvals(str(workspace.id), query))


@router.get("/approvals/{approval_id}")
def get_approval(
    approval_id: str = Path(...),
    network: str = Query(...),
    db: Session = Depends(get_db),
    x_workspace_token: str | None = Header(None),
    authorization: str | None = Header(None),
):
    workspace, error = _load(db, network, x_workspace_token, authorization)
    if error:
        return error
    with approval_operations(db, workspace.id) as operations:
        try:
            return success_response(operations.read_approval(str(workspace.id), approval_id))
        except ApprovalRefused as exc:
            return json_response(exc.status, str(exc))


def _resolve(approval_id, body, kind, db, token, authorization, background_tasks=None):
    workspace, error = _load(db, body.network, token, authorization)
    if error:
        return error
    caller = approval_caller(token, authorization)
    with approval_operations(db, workspace.id) as operations:
        try:
            receipt = operations.decide_approval(workspace, approval_id, caller, ApprovalDecision(kind, body.note))
        except ApprovalRefused as exc:
            return json_response(exc.status, str(exc))
    if background_tasks is not None and (event := receipt.wake) is not None:
        from app.services.cloud_agent import invoke_cloud_agents

        background_tasks.add_task(invoke_cloud_agents, str(workspace.id), {
            "id": event.id, "type": event.type, "source": event.source, "target": event.target,
            "payload": event.payload, "metadata": event.metadata, "timestamp": event.timestamp,
        })
    return success_response(receipt.approval)


@router.post("/approvals/{approval_id}/approve")
def approve_approval(
    body: ResolveApprovalRequest,
    background_tasks: BackgroundTasks,
    approval_id: str = Path(...),
    db: Session = Depends(get_db, scope="function"),
    x_workspace_token: str | None = Header(None),
    authorization: str | None = Header(None),
):
    return _resolve(approval_id, body, DecisionKind.APPROVE, db, x_workspace_token, authorization, background_tasks)


@router.post("/approvals/{approval_id}/reject")
def reject_approval(
    body: ResolveApprovalRequest,
    approval_id: str = Path(...),
    db: Session = Depends(get_db, scope="function"),
    x_workspace_token: str | None = Header(None),
    authorization: str | None = Header(None),
):
    return _resolve(approval_id, body, DecisionKind.REJECT, db, x_workspace_token, authorization)


@router.get("/approval-policy")
def get_policy(
    network: str = Query(...),
    channel: str | None = Query(None, description="Channel to resolve for; omit for the workspace default"),
    db: Session = Depends(get_db),
    x_workspace_token: str | None = Header(None),
    authorization: str | None = Header(None),
):
    workspace, error = _load(db, network, x_workspace_token, authorization)
    if error:
        return error
    with approval_operations(db, workspace.id) as operations:
        return success_response(operations.read_policy(str(workspace.id), channel or WORKSPACE_SCOPE))


@router.put("/approval-policy")
def put_policy(
    body: UpdatePolicyRequest,
    db: Session = Depends(get_db),
    x_workspace_token: str | None = Header(None),
    authorization: str | None = Header(None),
):
    workspace = _resolve_workspace(db, body.network)
    if workspace is None:
        return json_response(ResponseCode.NOT_FOUND, "Network not found")
    if not verify_workspace_access(workspace, x_workspace_token, authorization, db=db, min_role="admin"):
        return json_response(ResponseCode.FORBIDDEN, "Admin role required")
    caller = approval_caller(x_workspace_token, authorization)
    scope = (body.channel or "").strip() or WORKSPACE_SCOPE
    rules = [ApprovalPolicyRule(rule.kind, rule.policy, rule.description, rule.approver_email) for rule in body.rules]
    with approval_operations(db, workspace.id) as operations:
        try:
            return success_response(operations.replace_policy(str(workspace.id), scope, rules, caller))
        except ApprovalRefused as exc:
            return json_response(exc.status, str(exc))
