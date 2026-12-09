"""Bind the recall driving port to the request session."""

from app.business.access import Principal
from app.business.message_recall import MessageRecallPort, Recalled


_operation: MessageRecallPort


def bind_message_recall(operation: MessageRecallPort, open_scope):
    global _operation, _open_scope
    _operation, _open_scope = operation, open_scope


def recall_message(db, workspace: str, viewer: Principal, message_id: str) -> Recalled:
    with _open_scope(db, workspace, schedule=lambda effect: effect()):
        return _operation.recall_message(viewer, message_id)
