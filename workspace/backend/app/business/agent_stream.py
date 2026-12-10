"""Whether a Workspace may open the agent wake-up stream (GET /v1/events/agent-stream)."""

from typing import Protocol

from app.business.agent_lifecycle import Workspaces


class AgentStreamPort(Protocol):
    # [DRIVING-PORT]: AgentStreamPort.may_stream(workspace_id)
    def may_stream(self, workspace_id: str) -> bool:
        """Use case: W1.5.
        Concept: the Workspace's agent wake-up stream.
        Contract: reports whether the Workspace may open the agent wake-up stream: it is on the agent-stream
        allowlist, or its stored `realtime_stream` setting is exactly true; otherwise the agent keeps
        polling. It opens no unit of work.
        Not guaranteed: a fresh answer; the setting may be up to 30 seconds old.
        """


class AgentStreamGate:
    def __init__(self, workspaces: Workspaces):
        self.workspaces = workspaces

    def may_stream(self, workspace_id: str) -> bool:
        setting = self.workspaces.stream_setting(workspace_id)
        return setting.allowlisted or setting.realtime_stream is True
