"""Whether a Workspace may open the agent wake-up stream (GET /v1/events/agent-stream)."""

from typing import Protocol

from app.business.agent_lifecycle import Workspaces


class AgentStreamPort(Protocol):
    def may_stream(self, workspace_id: str) -> bool: ...


class AgentStreamGate:
    def __init__(self, workspaces: Workspaces):
        self.workspaces = workspaces

    def may_stream(self, workspace_id: str) -> bool:
        setting = self.workspaces.stream_setting(workspace_id)
        return setting.allowlisted or setting.realtime_stream is True
