"""Bind the HTTP and legacy background entries to the bridge driving port."""

from app.business.bridges import BridgePort, BridgedMessage, RelayMessage

_operations: BridgePort


def bind_bridges(operations: BridgePort) -> None:
    global _operations
    _operations = operations


def receive_bridge_message(message: BridgedMessage) -> None:
    _operations.receive(message)


def relay_bridge_event(workspace_id: str, event: dict) -> None:
    _operations.relay(RelayMessage(
        workspace_id, event.get("type"), event.get("source"), event.get("target"),
        event.get("payload"), event.get("metadata"),
    ))
