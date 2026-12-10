"""Bind the provider webhook background entry to the bridge driving port.

The receiving entry verifies the platform credential, handles challenges and deduplication, and queues
admitted text. Slack threads and Lark topics get one Workspace room per root; Telegram uses the chat.
"""

from app.business.bridges import BridgePort, BridgedMessage

_operations: BridgePort


def bind_bridges(operations: BridgePort) -> None:
    global _operations
    _operations = operations


def receive_bridge_message(message: BridgedMessage) -> None:
    _operations.receive(message)
