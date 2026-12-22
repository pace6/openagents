"""Bot tool identity and operations shared by the HTTP and MCP entries."""

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from enum import Enum, auto
from typing import Protocol, TypeVar

from app.business.conversations import UnitOfWork
from app.business.direct_messages import NO_RESPONSE
from app.business.room_routing import has_bots_only_mention
from app.business.shared_facts import Room


@dataclass(frozen=True)
class BotToolActor:
    id: str
    workspace_id: str
    agent_name: str
    owner_email: str | None


@dataclass(frozen=True)
class RunBotMembership:
    actor: BotToolActor
    status: str | None


@dataclass(frozen=True)
class ConnectorBotMembership:
    status: str | None
    node_id: str | None


class ConnectorAccess(Enum):
    ALLOWED = auto()
    MISSING_BOT = auto()
    DIFFERENT_NODE = auto()


class BotChoiceRefused(Enum):
    NO_BOTS = auto()
    UNKNOWN_NAME = auto()
    NAME_REQUIRED = auto()


def choose_owned_bot(names: Sequence[str], wanted: str) -> str | BotChoiceRefused:
    """A free tool call may omit the name only when one bot belongs to the link."""
    if not names:
        return BotChoiceRefused.NO_BOTS
    if wanted:
        return next((name for name in names if name.lower() == wanted), BotChoiceRefused.UNKNOWN_NAME)
    if len(names) == 1:
        return names[0]
    return BotChoiceRefused.NAME_REQUIRED


class BotToolIdentityFacts(Protocol):
    # [DRIVEN-PORT]: BotToolIdentityFacts.run_membership(configuration_id)
    def run_membership(self, configuration_id: str | None) -> RunBotMembership | None:
        """Concept: a bot's membership and the Node it runs on, for a bot tool call.
        Contract: finds the bot configuration and its current member in that Workspace: it returns the bot
        (its configuration, Workspace, name and owner) with its member's status, or None when the
        configuration or its Workspace member is not found. A removed member is returned with its status;
        the operation refuses it. It reads in the operation's unit of work and takes no lock.
        Not guaranteed: that the membership stays as read.
        """

    # [DRIVEN-PORT]: BotToolIdentityFacts.connector_membership(workspace_id, agent_name)
    def connector_membership(self, workspace_id: str, agent_name: str) -> ConnectorBotMembership | None:
        """Concept: a bot's membership and the Node it runs on, for a bot tool call.
        Contract: returns the named member's status and the id of the Node it is bound to, or None when the
        Workspace has no such member. A removed member is returned with its status. No lock.
        Not guaranteed: that the membership or the Node binding stays as read.
        """

    # [DRIVEN-PORT]: BotToolIdentityFacts.node_for_token(workspace_id, token)
    def node_for_token(self, workspace_id: str, token: str) -> str | None:
        """Concept: a bot's membership and the Node it runs on, for a bot tool call.
        Contract: returns the id of the Workspace's Node that holds the token, or None. No lock.
        """


class BotToolAccessPort(Protocol):
    # [DRIVING-PORT]: BotToolAccessPort.resolve_run_bot(configuration_id)
    def resolve_run_bot(self, configuration_id: str | None) -> BotToolActor | None:
        """Use case: R5.4.
        Concept: the bot a hosted run's tool call acts as.
        Contract: in one unit of work, returns the bot of the hosted configuration, or None when the
        configuration or its Workspace member is not found or the member is removed.
        """

    # [DRIVING-PORT]: BotToolAccessPort.connector_access(workspace_id, agent_name, token)
    def connector_access(self, workspace_id: str, agent_name: str, token: str) -> ConnectorAccess:
        """Use case: R5.4.
        Concept: whether a connector's tool call may act as a bot.
        Contract: in one unit of work, answers that the bot is missing when the Workspace has no such member
        or it is removed, that the token belongs to a different Node when the token names a Node of the
        Workspace other than the one the bot is bound to, and otherwise that the call is allowed. A token
        that names no Node of the Workspace is allowed.
        """


class BotToolAccess:
    def __init__(self, work: UnitOfWork, facts: BotToolIdentityFacts):
        self.work = work
        self.facts = facts

    def resolve_run_bot(self, configuration_id: str | None) -> BotToolActor | None:
        return self._read(self._resolve_run_bot, configuration_id)

    def _resolve_run_bot(self, configuration_id: str | None) -> BotToolActor | None:
        member = self.facts.run_membership(configuration_id)
        return member.actor if member is not None and member.status != "removed" else None

    def connector_access(self, workspace_id: str, agent_name: str, token: str) -> ConnectorAccess:
        return self._read(self._connector_access, workspace_id, agent_name, token)

    def _connector_access(self, workspace_id: str, agent_name: str, token: str) -> ConnectorAccess:
        member = self.facts.connector_membership(workspace_id, agent_name)
        if member is None or member.status == "removed":
            return ConnectorAccess.MISSING_BOT
        node = self.facts.node_for_token(workspace_id, token)
        if node is not None and member.node_id != node:
            return ConnectorAccess.DIFFERENT_NODE
        return ConnectorAccess.ALLOWED

    def _read(self, operation, *args):
        self.work.open()
        try:
            result = operation(*args)
            self.work.commit()
            return result
        except Exception:
            self.work.rollback()
            raise


def _bot_prose(text: str) -> str:
    return re.sub(r"```[\s\S]*?```|`[^`\n]*`|(?m:^>.*$)", "", text)


def calls_all_bots(text: str) -> bool:
    """The bot's group address calls the other bots in its room."""
    return has_bots_only_mention(_bot_prose(text))


def bot_tool_mention_targets(members: Iterable[str], sender: str, text: str) -> list[str]:
    """Keep room membership order for exact handles in a bot tool post."""
    candidates = [name for name in members if name not in (sender, NO_RESPONSE)]
    prose = _bot_prose(text)
    if has_bots_only_mention(prose):
        return candidates
    return [name for name in candidates
            if re.search(r"(?<![\w@])@" + re.escape(name) + r"(?![\w@-]|\.[\w-])", prose, re.IGNORECASE)]


@dataclass(frozen=True)
class BotRoomName:
    name: str
    title: str | None


@dataclass(frozen=True)
class MissingRoomName:
    pass


@dataclass(frozen=True)
class AmbiguousRoomTitle:
    names: tuple[str, ...]


@dataclass(frozen=True)
class RoomNotJoined:
    wanted: str


@dataclass(frozen=True)
class BotPeer:
    """Someone a bot may write to directly: a person, by their Workspace id, or a bot, by its @name."""
    id: str
    name: str
    address: str
    bot: bool = False


@dataclass(frozen=True)
class AmbiguousPeerName:
    peers: tuple[BotPeer, ...]


@dataclass(frozen=True)
class UnknownPeer:
    wanted: str


def choose_peer(peers: Sequence[BotPeer], wanted: str) -> BotPeer | AmbiguousPeerName | UnknownPeer:
    """An id names one peer. A name does only when nobody else has it: a message meant for one Mia must not
    reach the other, so the bot is told the ids instead."""
    wanted = wanted.strip()
    key = wanted.removeprefix("@").casefold()
    person = next((peer for peer in peers if not peer.bot and peer.id.casefold() == key), None)
    if person is not None:
        return person
    handle = [peer for peer in peers if peer.bot and peer.id.casefold() == key]
    if wanted.startswith("@") and handle:
        return handle[0]
    found = handle + [peer for peer in peers if peer not in handle and peer.name.casefold() == key]
    if len(found) == 1:
        return found[0]
    return AmbiguousPeerName(tuple(found)) if found else UnknownPeer(wanted)


SelectableRoom = TypeVar("SelectableRoom", bound=BotRoomName | Room)


def choose_posting_room(rooms: Sequence[SelectableRoom], wanted: str) -> (
    SelectableRoom | MissingRoomName | AmbiguousRoomTitle | RoomNotJoined
):
    """Give a room's exact name precedence over its case-insensitive title."""
    wanted = wanted.strip().removeprefix("channel/").lstrip("#").strip()
    if not wanted:
        return MissingRoomName()
    named = next((room for room in rooms if room.name == wanted), None)
    if named is not None:
        return named
    by_title = [room for room in rooms if (room.title or "").strip().lower() == wanted.lower()]
    if len(by_title) == 1:
        return by_title[0]
    if by_title:
        return AmbiguousRoomTitle(tuple(room.name for room in by_title))
    return RoomNotJoined(wanted)
