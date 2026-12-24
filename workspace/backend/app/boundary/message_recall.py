"""Bind the driving ports that take a message back to the request session."""

from app.business.access import Principal
from app.business.message_recall import MessageRecallPort
from app.business.message_withdrawal import Recalled
from app.business.use_cases.delete_bot_message import DeleteBotMessagePort


_operation: MessageRecallPort
_deletion: DeleteBotMessagePort


def bind_message_recall(operation: MessageRecallPort, deletion: DeleteBotMessagePort, open_scope):
    global _operation, _deletion, _open_scope
    _operation, _deletion, _open_scope = operation, deletion, open_scope


def recall_message(db, workspace: str, viewer: Principal, message_id: str) -> Recalled:
    with _open_scope(db, workspace, schedule=lambda effect: effect()):
        return _operation.recall_message(viewer, message_id)


def delete_bot_message(db, workspace: str, viewer: Principal, message_id: str) -> Recalled:
    with _open_scope(db, workspace, schedule=lambda effect: effect()):
        return _deletion.delete_bot_message(viewer, message_id)
