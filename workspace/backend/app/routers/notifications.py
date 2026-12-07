"""Translate the Workspace notification HTTP routes."""

from fastapi import APIRouter, Depends, Header, Path, Query
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.boundary.notifications import notification_operations
from app.business.notifications import NotificationDraft, NotificationQuery, NotificationRefused, NotificationRow, NotificationViewer
from app.database import get_db
from app.response import ResponseCode, json_response, success_response
from app.routers.network import _resolve_workspace, _verify_workspace_access
from app.services.visibility import resolve_viewer

router = APIRouter(prefix="/v1", tags=["Notifications"])


class CreateNotificationRequest(BaseModel):
    network: str
    source: str
    title: str
    message: str
    priority: str | None = "normal"
    channel: str | None = None
    thread_id: str | None = None
    link_url: str | None = None
    reason: str | None = None
    push: bool | None = True


def _serialize_notification(row: NotificationRow, approval_status=None) -> dict:
    return {
        "id": row.id,
        "title": row.title,
        "message": row.message,
        "priority": row.priority,
        "is_read": row.is_read,
        "created_by": row.created_by,
        "channel_name": row.channel_name,
        "thread_id": row.thread_id,
        "link_url": row.link_url,
        "status": row.status,
        "kind": row.kind,
        "action_ref": row.action_ref,
        "approval_status": approval_status,
        "recipient_email": row.recipient_email,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "read_at": row.read_at.isoformat() if row.read_at else None,
    }


def _workspace(db, network, token, authorization):
    workspace = _resolve_workspace(db, network)
    if workspace is None:
        return None, json_response(ResponseCode.NOT_FOUND, "Network not found")
    if not _verify_workspace_access(workspace, token, authorization):
        return None, json_response(ResponseCode.UNAUTHORIZED, "Invalid credentials")
    return workspace, None


def _located(db, notification_id, token, authorization):
    with notification_operations(db) as operations:
        try:
            notification = operations.locate(notification_id)
        except NotificationRefused as exc:
            return None, json_response(exc.status, str(exc))
    if not _verify_workspace_access(notification.workspace, token, authorization):
        return None, json_response(ResponseCode.UNAUTHORIZED, "Invalid credentials")
    return notification, None


@router.post("/notifications")
def create_notification(
    body: CreateNotificationRequest,
    db: Session = Depends(get_db),
    x_workspace_token: str | None = Header(None),
    authorization: str | None = Header(None),
):
    workspace, error = _workspace(db, body.network, x_workspace_token, authorization)
    if error:
        return error
    draft = NotificationDraft(body.source, body.title, body.message, body.priority or "normal",
                              channel_name=body.channel, thread_id=body.thread_id,
                              link_url=body.link_url, reason=body.reason, push=body.push is not False)
    with notification_operations(db, workspace.id) as operations:
        try:
            row = operations.notify(str(workspace.id), draft)
        except NotificationRefused as exc:
            return json_response(exc.status, str(exc))
    return success_response(_serialize_notification(row))


@router.get("/notifications")
def list_notifications(
    network: str = Query(...),
    status: str | None = Query("active"),
    is_read: bool | None = Query(None),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    kinds: str | None = Query(None, description="Comma-separated kinds, e.g. dm,mention (signals)"),
    db: Session = Depends(get_db),
    x_workspace_token: str | None = Header(None),
    authorization: str | None = Header(None),
):
    workspace, error = _workspace(db, network, x_workspace_token, authorization)
    if error:
        return error
    viewer = resolve_viewer(db, workspace, x_workspace_token, authorization)
    query = NotificationQuery(status, is_read, limit, offset,
                              tuple(k.strip().lower() for k in (kinds or "").split(",") if k.strip()))
    with notification_operations(db, workspace.id, viewer=viewer) as operations:
        page = operations.list_notifications(str(workspace.id), NotificationViewer(viewer.is_human, viewer.email), query)
    return success_response({
        "notifications": [_serialize_notification(row, page.approval_statuses.get(row.action_ref)) for row in page.rows],
        "unread_count": page.unread_count,
    })


@router.get("/notifications/{notification_id}")
def get_notification(
    notification_id: str = Path(...),
    db: Session = Depends(get_db),
    x_workspace_token: str | None = Header(None),
    authorization: str | None = Header(None),
):
    notification, error = _located(db, notification_id, x_workspace_token, authorization)
    if error:
        return error
    with notification_operations(db, notification.workspace.id) as operations:
        return success_response(_serialize_notification(operations.read_notification(notification)))


@router.patch("/notifications/{notification_id}/read")
def mark_notification_read(
    notification_id: str = Path(...),
    db: Session = Depends(get_db),
    x_workspace_token: str | None = Header(None),
    authorization: str | None = Header(None),
):
    notification, error = _located(db, notification_id, x_workspace_token, authorization)
    if error:
        return error
    with notification_operations(db, notification.workspace.id) as operations:
        operations.mark_read(notification)
    return success_response({"id": notification.row.id, "is_read": True})


@router.patch("/notifications/read-all")
def mark_all_notifications_read(
    network: str = Query(...),
    db: Session = Depends(get_db),
    x_workspace_token: str | None = Header(None),
    authorization: str | None = Header(None),
):
    workspace, error = _workspace(db, network, x_workspace_token, authorization)
    if error:
        return error
    with notification_operations(db, workspace.id) as operations:
        count = operations.mark_all_read(str(workspace.id))
    return success_response({"updated_count": count})


@router.patch("/notifications/read-channel")
def mark_channel_signals_read(
    network: str = Query(...),
    channel: str = Query(..., min_length=1),
    db: Session = Depends(get_db),
    x_workspace_token: str | None = Header(None),
    authorization: str | None = Header(None),
):
    workspace, error = _workspace(db, network, x_workspace_token, authorization)
    if error:
        return error
    viewer = resolve_viewer(db, workspace, x_workspace_token, authorization)
    with notification_operations(db, workspace.id, viewer=viewer) as operations:
        count = operations.mark_channel_read(str(workspace.id), NotificationViewer(viewer.is_human, viewer.email), channel)
    return success_response({"marked": count})


@router.delete("/notifications/{notification_id}")
def dismiss_notification(
    notification_id: str = Path(...),
    db: Session = Depends(get_db),
    x_workspace_token: str | None = Header(None),
    authorization: str | None = Header(None),
):
    notification, error = _located(db, notification_id, x_workspace_token, authorization)
    if error:
        return error
    with notification_operations(db, notification.workspace.id) as operations:
        operations.dismiss(notification)
    return success_response({"id": notification.row.id, "status": "dismissed"})
