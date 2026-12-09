"""Bind the provider webhook background entry to the bridge driving port."""

from app.business.bridges import BridgePort, BridgedMessage

_operations: BridgePort


def bind_bridges(operations: BridgePort) -> None:
    global _operations
    _operations = operations


def receive_bridge_message(message: BridgedMessage) -> None:
    _operations.receive(message)
