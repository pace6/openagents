"""Room rules use this port to update room ownership and membership state."""

from typing import Protocol


class Rooms(Protocol):
    def reassign_master(self, removed: str, successor: str | None) -> None: ...
