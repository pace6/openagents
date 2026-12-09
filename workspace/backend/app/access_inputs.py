"""Shared Access request evidence and resource descriptions."""

from contextvars import ContextVar
from typing import Optional

RIGHTS = ("read", "act", "share")
DEFAULT_RIGHTS = ["read", "act"]
RESOURCE_KINDS = ("service", "channel", "agent", "file", "knowledge", "browser_context")
GRANTEE_KINDS = ("human", "agent", "group")
PRINCIPAL_KINDS = ("human", "agent")
BUILTIN_GROUPS = (("everyone", "Everyone"), ("guest", "Guests"))


_request_agent_name: ContextVar[Optional[str]] = ContextVar("request_agent_name", default=None)


def set_request_agent_name(name: Optional[str]):
    """Stash the agent identity of the current request (set by the
    X-Agent-Name middleware in app/main.py). Returns the token to reset."""
    return _request_agent_name.set(_clean_agent_name(name))


def reset_request_agent_name(token) -> None:
    _request_agent_name.reset(token)


def get_request_agent_name() -> Optional[str]:
    return _request_agent_name.get()


def _clean_agent_name(name) -> Optional[str]:
    if not isinstance(name, str):
        return None
    n = name.strip()
    if not n or len(n) > 200 or any(c.isspace() for c in n):
        return None
    return n


class Resource:
    __slots__ = ("kind", "id", "owner", "visibility", "channel_name", "obj")

    def __init__(self, kind: str, id: str, owner: Optional[str], visibility: Optional[str],
                 channel_name: Optional[str] = None, obj=None):
        self.kind = kind
        self.id = id
        self.owner = owner
        self.visibility = visibility
        self.channel_name = channel_name
        self.obj = obj
