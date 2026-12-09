"""Translate an agent-stream connection into the stream gate's driving port."""

from app.business.agent_stream import AgentStreamPort


_gate: AgentStreamPort


def bind_agent_stream(gate: AgentStreamPort):
    global _gate
    _gate = gate


def may_stream(workspace_id) -> bool:
    return _gate.may_stream(str(workspace_id))
