"""Bots that bring their own routines: pairing, the bot's own token, its declared routines and their runs.

A bot outside the Workspace (Erawan OPS first) runs routines in its own system. It pairs with a
one-time code a member makes, holds a token of its own, tells the Workspace which routines it has
and reports each run. The Workspace never fires them. What a routine does and when are the bot's;
whether the team takes it, and the room it reports to, are the team's. A run's message is posted in
that room as the bot and addresses nobody, so it wakes no other agent.
"""

from __future__ import annotations

import hashlib
import re
import secrets
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import Callable, Protocol

from app.business.agent_names import MAX_DISPLAY_NAME_LENGTH, agent_name_problem, has_unsafe_chars


PAIRING_TTL = timedelta(minutes=30)
TOKEN_PREFIX = "pbt_"
RUN_STATUSES = frozenset({"ok", "failed", "missed"})
MAX_ROUTINES = 50
MAX_TEXT = 2000
MAX_MESSAGE = 20000
RUNS_KEPT = 20
MAX_NOTICES = 50
SENT_KEPT = 20
_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_CODE_LEN = 8
_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")
_CRON_FIELD = re.compile(r"^[0-9*/,\-A-Za-z?LW#]+$")
# A code made to connect a bot source (Erawan, first): redeemed at /v1/bot-sources/redeem, never by a bot.
SOURCE_PURPOSE = "source"
MAX_SOURCE_NAME = 80
SOURCE_RUNS = frozenset({"cloud", "local"})


class BotRoutineRejected(ValueError):
    def __init__(self, status: int, message: str, code: str | None = None, agent_name: str | None = None,
                 keep: bool = False):
        super().__init__(message)
        self.status = status
        self.code = code
        # The bot a refusal is about, for a caller that shows it (wrong_bot: the one the code reconnects).
        self.agent_name = agent_name
        # True: what was saved before the refusal stays (a routine put back to waiting).
        self.keep = keep


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def normalize_code(code: str | None) -> str:
    return "".join(ch for ch in (code or "").upper() if ch.isalnum())


def format_code(code: str) -> str:
    return f"{code[:4]}-{code[4:]}" if len(code) == _CODE_LEN else code


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def is_bot_token(token: str | None) -> bool:
    return bool(token) and str(token).startswith(TOKEN_PREFIX)


# ── what the store keeps ────────────────────────────────────────────────────

@dataclass(frozen=True)
class PairingCode:
    code: str
    workspace: str
    created_by: str
    expires_at: datetime
    room: str | None = None
    reconnect_agent: str | None = None
    redeemed_at: datetime | None = None
    agent_name: str | None = None
    purpose: str | None = None


@dataclass(frozen=True)
class BotSource:
    """A place a team brings bots from (Erawan, first): it lists its bots and pairs the ones the team ticks."""
    id: str
    workspace: str
    name: str
    root_url: str
    created_by: str
    created_at: datetime | None = None
    revoked_at: datetime | None = None


@dataclass(frozen=True)
class BotLink:
    workspace: str
    agent_name: str
    owner_email: str
    display_name: str
    first_room: str | None = None
    created_at: datetime | None = None
    revoked_at: datetime | None = None


@dataclass(frozen=True)
class BotRoutine:
    workspace: str
    agent_name: str
    key: str
    name: str
    what: str
    cron: str
    timezone: str
    next_at: datetime | None
    enabled: bool = True
    taken: bool = False
    decided_at: datetime | None = None
    room: str | None = None
    retired_at: datetime | None = None


@dataclass(frozen=True)
class BotRun:
    id: str
    workspace: str
    agent_name: str
    routine_key: str
    run_id: str
    due_at: datetime
    status: str
    summary: str = ""
    started_at: datetime | None = None
    finished_at: datetime | None = None
    message_id: str | None = None


@dataclass(frozen=True)
class BotNotice:
    """A kind of message the bot sends when something happens (idea/bot-notices.html): what it is and whether it
    is loud are the bot's; taken and where it goes (a room, or a person's direct message) are the team's."""
    workspace: str
    agent_name: str
    key: str
    name: str
    what: str = ""
    loud: bool = False
    taken: bool = True
    room: str | None = None
    decided_at: datetime | None = None
    retired_at: datetime | None = None


@dataclass(frozen=True)
class BotNoticeSent:
    """One message the bot sent under a notice, kept so the team sees the latest few."""
    id: str
    workspace: str
    agent_name: str
    notice_key: str
    ref: str
    summary: str
    message_id: str
    sent_at: datetime


@dataclass(frozen=True)
class RoomName:
    name: str
    title: str


# ── what callers send ───────────────────────────────────────────────────────

@dataclass(frozen=True)
class MintCode:
    room: str | None = None
    reconnect: str | None = None
    # A code that connects a bot source rather than pairing a bot.
    source: bool = False


@dataclass(frozen=True)
class SourceRedeem:
    code: str
    name: str
    root_url: str
    key: str


@dataclass(frozen=True)
class Redeem:
    code: str
    agent_name: str
    display_name: str
    # The key the Workspace calls the bot with when people @mention it (Erawan OPS: eops_…), so the bot
    # answers in rooms like one added with that key. None: it only reports its routines.
    answer_key: str | None = None


@dataclass(frozen=True)
class DeclaredRoutine:
    key: str
    name: str
    what: str
    cron: str
    timezone: str
    next_at: datetime | None
    enabled: bool = True


@dataclass(frozen=True)
class DeclaredNotice:
    key: str
    name: str
    what: str = ""
    loud: bool = False


@dataclass(frozen=True)
class ReportedRun:
    routine: str
    run_id: str
    due_at: datetime
    status: str
    summary: str = ""
    started_at: datetime | None = None
    finished_at: datetime | None = None
    message: str | None = None


@dataclass(frozen=True)
class BotMessage:
    """A message the bot sends of its own accord, not a routine's report (founder, 2026-12-14: a paired bot
    sends messages, to a room it chose or by default to whoever paired it)."""
    text: str
    # A room the bot is in; None: the direct message of the person who paired it.
    room: str | None = None
    # The bot's own id for it: the same ref sent again posts nothing new.
    ref: str | None = None
    # A notice the bot declared: the message goes where the team chose for it, not to room.
    notice: str | None = None
    # A line for the notice's latest list; None: the text's first line.
    summary: str | None = None


@dataclass(frozen=True)
class SentMessage:
    message_id: str
    room: str
    notice: str | None = None


@dataclass(frozen=True)
class TeamChoice:
    taken: bool | None = None
    room: str | None = None
    # True: the routine reports to the chooser's own direct message with the bot, not a room (founder
    # 2026-12-11, idea/routine-dm.html design B). False with a room moves it back to that room.
    dm: bool | None = None


@dataclass(frozen=True)
class Member:
    """A signed-in person of the Workspace, and whether they administer it."""
    workspace: str
    email: str
    admin: bool


# ── what comes back ─────────────────────────────────────────────────────────

@dataclass(frozen=True)
class MintedCode:
    code: str
    expires_at: datetime


@dataclass(frozen=True)
class CodeStatus:
    redeemed: bool
    expired: bool
    agent_name: str | None
    display_name: str | None


@dataclass(frozen=True)
class Redeemed:
    token: str
    link: BotLink
    room: RoomName | None


@dataclass(frozen=True)
class BotSelf:
    link: BotLink
    rooms: list[RoomName]
    routines: list[BotRoutine]
    notices: list[BotNotice] = field(default_factory=list)


@dataclass(frozen=True)
class SourceBot:
    """One of a source's bots, as the source tells it: never stored, asked each time."""
    agent_name: str
    display_name: str
    what: str = ""
    runs: str = "cloud"
    online: bool = True
    answers: bool = False


@dataclass(frozen=True)
class PairPlan:
    """What the router hands the source once the code is committed; code None: the bot is linked already."""
    source: BotSource
    key: str
    agent_name: str
    code: str | None


class SourceDoorError(Exception):
    """A source refused or could not be reached; message is fit to show."""

    def __init__(self, status: int, message: str, code: str | None = None):
        super().__init__(message)
        self.status = status
        self.code = code


@dataclass(frozen=True)
class TeamBot:
    link: BotLink
    routines: list[tuple[BotRoutine, BotRun | None]] = field(default_factory=list)
    notices: list[tuple[BotNotice, BotNoticeSent | None]] = field(default_factory=list)


# ── ports ───────────────────────────────────────────────────────────────────

class BotRoutineStore(Protocol):
    # [DRIVEN-PORT]: BotRoutineStore.add_code(code)
    def add_code(self, code: PairingCode) -> None:
        """Concept: a bot's pairing code. Contract: stages the code. The caller owns commit."""

    # [DRIVEN-PORT]: BotRoutineStore.code(code, lock)
    def code(self, code: str, lock: bool = False) -> PairingCode | None:
        """Concept: a bot's pairing code. Contract: returns the code by its normalized form; with lock,
        locks its row until commit."""

    # [DRIVEN-PORT]: BotRoutineStore.redeem_code(code, agent_name, at)
    def redeem_code(self, code: str, agent_name: str, at: datetime) -> None:
        """Concept: a bot's pairing code. Contract: stages the code as redeemed by agent_name."""

    # [DRIVEN-PORT]: BotRoutineStore.link(workspace, agent_name)
    def link(self, workspace: str, agent_name: str) -> BotLink | None:
        """Concept: a paired bot. Contract: returns the link, revoked or not."""

    # [DRIVEN-PORT]: BotRoutineStore.link_by_token(token_hash)
    def link_by_token(self, token_hash: str) -> BotLink | None:
        """Concept: a paired bot. Contract: returns the link whose token hashes to token_hash."""

    # [DRIVEN-PORT]: BotRoutineStore.links(workspace)
    def links(self, workspace: str) -> list[BotLink]:
        """Concept: a paired bot. Contract: returns the Workspace's links, revoked ones included."""

    # [DRIVEN-PORT]: BotRoutineStore.save_link(link, token_hash)
    def save_link(self, link: BotLink, token_hash: str) -> None:
        """Concept: a paired bot. Contract: stages the link with a new token, replacing an earlier one of
        the same bot (its token stops working) and clearing a revocation. The caller owns commit."""

    # [DRIVEN-PORT]: BotRoutineStore.revoke_link(workspace, agent_name, at)
    def revoke_link(self, workspace: str, agent_name: str, at: datetime) -> None:
        """Concept: a paired bot. Contract: stages the link as revoked. The caller owns commit."""

    # [DRIVEN-PORT]: BotRoutineStore.add_source(source, key)
    def add_source(self, source: BotSource, key: str) -> None:
        """Concept: a bot source. Contract: stages the source with the key the Workspace calls it with,
        revoking an earlier live source of the Workspace at the same root. The caller owns commit."""

    # [DRIVEN-PORT]: BotRoutineStore.source(workspace, source_id)
    def source(self, workspace: str, source_id: str) -> tuple[BotSource, str] | None:
        """Concept: a bot source. Contract: returns a live source of the Workspace and its key."""

    # [DRIVEN-PORT]: BotRoutineStore.sources(workspace)
    def sources(self, workspace: str) -> list[BotSource]:
        """Concept: a bot source. Contract: returns the Workspace's live sources, oldest first."""

    # [DRIVEN-PORT]: BotRoutineStore.revoke_source(workspace, source_id, at)
    def revoke_source(self, workspace: str, source_id: str, at: datetime) -> None:
        """Concept: a bot source. Contract: stages the source as revoked; its key is no longer used."""

    # [DRIVEN-PORT]: BotRoutineStore.routines(workspace, agent_name)
    def routines(self, workspace: str, agent_name: str | None = None) -> list[BotRoutine]:
        """Concept: a bot's declared routine. Contract: returns the routines not retired, of one bot or of
        every bot in the Workspace."""

    # [DRIVEN-PORT]: BotRoutineStore.all_routines(workspace, agent_name)
    def all_routines(self, workspace: str, agent_name: str) -> list[BotRoutine]:
        """Concept: a bot's declared routine. Contract: returns the bot's routines, retired ones too."""

    # [DRIVEN-PORT]: BotRoutineStore.save_routine(routine)
    def save_routine(self, routine: BotRoutine) -> None:
        """Concept: a bot's declared routine. Contract: stages the routine, inserting or replacing it by
        Workspace, bot and key. The caller owns commit."""

    # [DRIVEN-PORT]: BotRoutineStore.run(workspace, agent_name, run_id)
    def run(self, workspace: str, agent_name: str, run_id: str) -> BotRun | None:
        """Concept: a run a bot reported. Contract: returns the run by the bot's own id."""

    # [DRIVEN-PORT]: BotRoutineStore.save_run(run)
    def save_run(self, run: BotRun) -> None:
        """Concept: a run a bot reported. Contract: stages the run, inserting or replacing it by id."""

    # [DRIVEN-PORT]: BotRoutineStore.runs(workspace, agent_name, key, limit)
    def runs(self, workspace: str, agent_name: str, key: str, limit: int) -> list[BotRun]:
        """Concept: a run a bot reported. Contract: returns the routine's latest runs, newest first."""

    # [DRIVEN-PORT]: BotRoutineStore.trim_runs(workspace, agent_name, key, keep)
    def trim_runs(self, workspace: str, agent_name: str, key: str, keep: int) -> None:
        """Concept: a run a bot reported. Contract: stages the removal of all but the latest keep runs."""

    # [DRIVEN-PORT]: BotRoutineStore.notices(workspace, agent_name)
    def notices(self, workspace: str, agent_name: str | None = None) -> list[BotNotice]:
        """Concept: a bot's declared notice. Contract: returns the notices not retired, of one bot or of every
        bot in the Workspace, in the order the bot declared them."""

    # [DRIVEN-PORT]: BotRoutineStore.all_notices(workspace, agent_name)
    def all_notices(self, workspace: str, agent_name: str) -> list[BotNotice]:
        """Concept: a bot's declared notice. Contract: returns the bot's notices, retired ones too."""

    # [DRIVEN-PORT]: BotRoutineStore.save_notice(notice, position)
    def save_notice(self, notice: BotNotice, position: int | None = None) -> None:
        """Concept: a bot's declared notice. Contract: stages the notice, inserting or replacing it by
        Workspace, bot and key; position, when given, is its place in the bot's list. The caller owns commit."""

    # [DRIVEN-PORT]: BotRoutineStore.sent(workspace, agent_name, key, limit)
    def sent(self, workspace: str, agent_name: str, key: str, limit: int) -> list[BotNoticeSent]:
        """Concept: a message sent under a notice. Contract: returns the notice's latest, newest first."""

    # [DRIVEN-PORT]: BotRoutineStore.sent_by_ref(workspace, agent_name, ref)
    def sent_by_ref(self, workspace: str, agent_name: str, ref: str) -> BotNoticeSent | None:
        """Concept: a message sent under a notice. Contract: returns the one the bot sent with this ref."""

    # [DRIVEN-PORT]: BotRoutineStore.add_sent(sent, keep)
    def add_sent(self, sent: BotNoticeSent, keep: int) -> None:
        """Concept: a message sent under a notice. Contract: stages it and the removal of all but the
        notice's latest keep. The caller owns commit."""


class BotWorkspace(Protocol):
    # [DRIVEN-PORT]: BotWorkspace.room(workspace, room)
    def room(self, workspace: str, room: str) -> RoomName | None:
        """Concept: a room a bot may report to. Contract: returns the active room by its name, None when
        the Workspace has none."""

    # [DRIVEN-PORT]: BotWorkspace.agent_taken(workspace, agent_name)
    def agent_taken(self, workspace: str, agent_name: str) -> bool:
        """Concept: an agent in the Workspace. Contract: whether the name belongs to an agent already."""

    # [DRIVEN-PORT]: BotWorkspace.agent_owner(workspace, agent_name)
    def agent_owner(self, workspace: str, agent_name: str) -> str | None:
        """Concept: an agent in the Workspace. Contract: the email of whoever owns the agent, "" for an agent
        nobody owns, None when the Workspace has no such agent."""

    # [DRIVEN-PORT]: BotWorkspace.joined_after(workspace, agent_name, at)
    def joined_after(self, workspace: str, agent_name: str, at: datetime) -> bool:
        """Concept: an agent in the Workspace. Contract: whether the agent there now joined, or went to another
        owner, after that time; False when the Workspace has no such agent."""

    # [DRIVEN-PORT]: BotWorkspace.add_bot(workspace, agent_name, display_name, owner_email, *, anew_at)
    def add_bot(self, workspace: str, agent_name: str, display_name: str, owner_email: str, *,
                anew_at: datetime | None = None) -> None:
        """Concept: an agent in the Workspace. Contract: stages the bot as an agent of the Workspace owned
        by owner_email, or updates the display name of one that is there. A new bot counts as joining
        now, and with `anew_at` one that is there as joining then; its own direct messages start there. The caller owns commit."""

    # [DRIVEN-PORT]: BotWorkspace.set_online(workspace, agent_name, online)
    def set_online(self, workspace: str, agent_name: str, online: bool) -> None:
        """Concept: an agent in the Workspace. Contract: stages whether the paired bot shows online, and so
        whether a room's turn may go to it. The caller owns commit."""

    # [DRIVEN-PORT]: BotWorkspace.set_answering(workspace, agent_name, key, active)
    def set_answering(self, workspace: str, agent_name: str, key: str | None, active: bool) -> None:
        """Concept: an agent answering in rooms. Contract: with a key, stages the bot as an agent the
        Workspace calls with that key when people @mention it, the same as one added with the key, and turns
        that on. Without a key, turns the answering it already has on or off (active), and leaves an agent
        that never had any as it is. The caller owns commit."""

    # [DRIVEN-PORT]: BotWorkspace.join_room(workspace, agent_name, room)
    def join_room(self, workspace: str, agent_name: str, room: str) -> None:
        """Concept: a room's members. Contract: stages the bot as a member of the room unless it is one."""

    # [DRIVEN-PORT]: BotWorkspace.bot_rooms(workspace, agent_name)
    def bot_rooms(self, workspace: str, agent_name: str) -> list[RoomName]:
        """Concept: a room's members. Contract: returns the active rooms the bot is a member of."""

    # [DRIVEN-PORT]: BotWorkspace.is_member(workspace, email)
    def is_member(self, workspace: str, email: str) -> bool:
        """Concept: membership in the Workspace. Contract: whether the person is a current member."""


class BotReportPoster(Protocol):
    # [DRIVEN-PORT]: BotReportPoster.post(workspace, agent_name, room, text, run_id)
    async def post(self, workspace: str, agent_name: str, room: str, text: str, run_id: str) -> str:
        """Concept: a message in a room. Contract: stages the text as the bot's message in the room,
        addressed to no agent so it wakes none, and returns its id. A retry with the same run_id returns
        the message already saved. The caller owns commit."""


class BotSourceDoor(Protocol):
    # [DRIVEN-PORT]: BotSourceDoor.bots(root_url, key)
    def bots(self, root_url: str, key: str) -> list[SourceBot]:
        """Concept: a bot source. Contract: asks GET {root}/bots with the key; raises SourceDoorError when
        the root is not a public https address, the source refuses the key or cannot be reached."""

    # [DRIVEN-PORT]: BotSourceDoor.pair(root_url, key, agent_name, code)
    def pair(self, root_url: str, key: str, agent_name: str, code: str) -> bool:
        """Concept: a bot source. Contract: hands the source a pairing code for one of its bots
        (POST {root}/bots/{agent_name}/pair); True once the bot redeemed it, False when the source will
        redeem it later (202); raises SourceDoorError with the source's own message otherwise."""


class BotRoutinePort(Protocol):
    # [DRIVING-PORT]: BotRoutinePort.mint_code(member, request)
    def mint_code(self, member: Member, request: MintCode) -> MintedCode:
        """Concept: a bot's pairing code.
        Contract: makes a one-time code for 30 minutes. It may name a room the bot joins first; none is
        needed. For reconnect it names a linked bot, or an agent already in the Workspace, which only its
        owner or an admin may ask.
        The caller owns commit.
        """

    # [DRIVING-PORT]: BotRoutinePort.redeem_source(request)
    def redeem_source(self, request: SourceRedeem) -> BotSource:
        """Concept: a bot source.
        Contract: the code (one made for a source) is the credential. It checks the source answers its
        list with the key it sent, then keeps the source and its key. The caller owns commit."""

    # [DRIVING-PORT]: BotRoutinePort.sources(member)
    def sources(self, member: Member) -> list[BotSource]:
        """Concept: a bot source. Contract: the Workspace's live sources."""

    # [DRIVING-PORT]: BotRoutinePort.source_bots(member, source_id)
    def source_bots(self, member: Member, source_id: str) -> list[SourceBot]:
        """Concept: a bot source. Contract: the source's bots as it tells them now."""

    # [DRIVING-PORT]: BotRoutinePort.plan_pair(member, source_id, agent_name)
    def plan_pair(self, member: Member, source_id: str, agent_name: str) -> PairPlan:
        """Concept: a bot source.
        Contract: a code for one of the source's bots, made by the member (a reconnect code for an
        agent already in the Workspace), for the caller to commit and then hand over with
        pair_through; no code when the bot is linked already. The caller owns commit."""

    # [DRIVING-PORT]: BotRoutinePort.pair_through(plan)
    def pair_through(self, plan: PairPlan) -> bool:
        """Concept: a bot source. Contract: hands the committed code to the source; True once paired."""

    # [DRIVING-PORT]: BotRoutinePort.disconnect_source(member, source_id)
    def disconnect_source(self, member: Member, source_id: str) -> None:
        """Concept: a bot source.
        Contract: stops using the source's key; its bots stay linked. Whoever connected it, or an
        admin, may. The caller owns commit."""

    # [DRIVING-PORT]: BotRoutinePort.code_status(member, code)
    def code_status(self, member: Member, code: str) -> CodeStatus:
        """Concept: a bot's pairing code.
        Contract: whether the code was redeemed and by which bot; only the member who made it may read it.
        """

    # [DRIVING-PORT]: BotRoutinePort.redeem(request)
    def redeem(self, request: Redeem) -> Redeemed:
        """Concept: a paired bot.
        Contract: the code is the credential. It refuses a code used, expired or unknown, and a name that
        belongs to another agent unless the code reconnects that bot or the bot was disconnected. It adds the bot to the Workspace (and
        to the code's room when it names one), links it with a new token (an earlier token of the bot stops working) and
        returns the token once. The caller owns commit.
        """

    # [DRIVING-PORT]: BotRoutinePort.bot(token)
    def bot(self, token: str | None) -> BotLink:
        """Concept: a paired bot. Contract: the link the token belongs to; 401 for none or a revoked one."""

    # [DRIVING-PORT]: BotRoutinePort.me(link)
    def me(self, link: BotLink) -> BotSelf:
        """Concept: a paired bot. Contract: the link, its rooms and its routines as the team chose them."""

    # [DRIVING-PORT]: BotRoutinePort.unlink(link)
    def unlink(self, link: BotLink) -> None:
        """Concept: a paired bot. Contract: revokes the link; its messages stay. The caller owns commit."""

    # [DRIVING-PORT]: BotRoutinePort.declare(link, routines)
    def declare(self, link: BotLink, routines: list[DeclaredRoutine]) -> list[BotRoutine]:
        """Concept: a bot's declared routine.
        Contract: the bot's full list replaces the last one: a routine left out is retired, one that comes
        back keeps the team's choice. A routine declared when the bot paired is taken into the first room;
        one declared later waits for the team. Returns the routines as the team chose them. The caller owns
        commit.
        """

    # [DRIVING-PORT]: BotRoutinePort.report(link, run)
    async def report(self, link: BotLink, run: ReportedRun) -> BotRun:
        """Concept: a run a bot reported.
        Contract: refuses a routine the bot did not declare (404) or the team did not take (409
        not_taken). Saves the run once per run id; a message is posted in the routine's room as the bot,
        once. Keeps the latest 20 runs of the routine. The caller owns commit.
        """

    # [DRIVING-PORT]: BotRoutinePort.message(link, message)
    async def message(self, link: BotLink, message: BotMessage) -> SentMessage:
        """Concept: a message the bot sends of its own accord.
        Contract: posts the text as the bot, addressed to no agent, in a room the bot is a member of (403
        not_in_room otherwise) or, with no room, in the direct message of the person who paired it. Under a
        notice it goes where the team chose instead: 404 unknown_notice for one the bot did not declare, 409
        not_taken for one the team left; one going to a person who left, or a room the bot is no longer in,
        goes back to whoever connected the bot and shows as new. Once per ref. The caller owns commit.
        """

    # [DRIVING-PORT]: BotRoutinePort.declare_notices(link, notices)
    def declare_notices(self, link: BotLink, notices: list[DeclaredNotice]) -> list[BotNotice]:
        """Concept: a bot's declared notice.
        Contract: the bot's full list replaces the last one: a notice left out is retired, one that comes back
        keeps the team's choice. A new notice is taken at once into the direct message of whoever connected
        the bot, and shows as new until somebody chooses for it. The caller owns commit.
        """

    # [DRIVING-PORT]: BotRoutinePort.choose_notice(member, agent_name, key, choice)
    def choose_notice(self, member: Member, agent_name: str, key: str, choice: TeamChoice) -> BotNotice:
        """Concept: a bot's declared notice.
        Contract: takes or leaves the notice, or sends it to another room the Workspace has (the bot joins
        it) or to the chooser's direct message with the bot. Only the link's owner or an admin may. The caller
        owns commit.
        """

    # [DRIVING-PORT]: BotRoutinePort.sent(member, agent_name, key, limit)
    def sent(self, member: Member, agent_name: str, key: str, limit: int) -> list[BotNoticeSent]:
        """Concept: a message sent under a notice. Contract: the notice's latest, newest first."""

    # [DRIVING-PORT]: BotRoutinePort.team_bots(member)
    def team_bots(self, member: Member) -> list[TeamBot]:
        """Concept: a bot's declared routine.
        Contract: the Workspace's linked bots, revoked ones too, each with its routines and their latest run.
        """

    # [DRIVING-PORT]: BotRoutinePort.choose(member, agent_name, key, choice)
    def choose(self, member: Member, agent_name: str, key: str, choice: TeamChoice) -> BotRoutine:
        """Concept: a bot's declared routine.
        Contract: takes or leaves the routine, or moves it to another room the Workspace has; the bot joins
        that room. Only the link's owner or an admin may. The caller owns commit.
        """

    # [DRIVING-PORT]: BotRoutinePort.runs(member, agent_name, key, limit)
    def runs(self, member: Member, agent_name: str, key: str, limit: int) -> list[BotRun]:
        """Concept: a run a bot reported. Contract: the routine's latest runs, newest first."""

    # [DRIVING-PORT]: BotRoutinePort.disconnect(member, agent_name)
    def disconnect(self, member: Member, agent_name: str) -> None:
        """Concept: a paired bot. Contract: revokes the link; only its owner or an admin may. The caller
        owns commit."""


# ── the operations ──────────────────────────────────────────────────────────

def dm_report_key(email: str, agent_name: str) -> str:
    """Where a routine reporting to a person's direct message with the bot is kept, as its room."""
    return "dm:" + ",".join(sorted((f"human:{email.strip().lower()}", f"openagents:{agent_name}")))


def dm_person(room: str | None) -> str | None:
    """The person a routine reports to in a direct message, or None for a room."""
    if not room or not room.startswith("dm:"):
        return None
    person = next((side for side in room[3:].split(",") if side.startswith("human:")), None)
    return person[len("human:"):] if person else None


def _summary(text: str) -> str:
    return next((line.strip() for line in text.splitlines() if line.strip()), "")[:200]


def _waiting(routine: BotRoutine) -> BotRoutine:
    """A routine back to waiting for the team: nobody has taken it."""
    return replace(routine, taken=False, room=None, decided_at=None)


def _code() -> str:
    return "".join(secrets.choice(_CODE_ALPHABET) for _ in range(_CODE_LEN))


def _token() -> str:
    return TOKEN_PREFIX + secrets.token_urlsafe(32)


def _text(value: str | None, limit: int = MAX_TEXT) -> str:
    text = (value or "").strip()
    if has_unsafe_chars(text.replace("\n", " ")):
        raise BotRoutineRejected(400, "text has control characters")
    return text[:limit]


def _cron(value: str) -> str:
    parts = (value or "").split()
    if len(parts) != 5 or not all(_CRON_FIELD.match(p) for p in parts):
        raise BotRoutineRejected(400, f"cron must have five fields: {value!r}")
    return " ".join(parts)


class BotRoutineOperations:
    def __init__(self, store: BotRoutineStore, workspace: BotWorkspace, poster: BotReportPoster,
                 clock: Callable[[], datetime] = _now, make_code: Callable[[], str] = _code,
                 make_token: Callable[[], str] = _token, make_id: Callable[[], str] | None = None,
                 answer_check: Callable[[str], str | None] | None = None, door: BotSourceDoor | None = None):
        self.store = store
        # The door to bot sources; None: this Workspace connects none.
        self.door = door
        # Whether the bot's own door takes its answer key: None when it does, otherwise why not.
        self.answer_check = answer_check or (lambda key: "this Workspace cannot call a bot back")
        self.workspace = workspace
        self.poster = poster
        self.clock = clock
        self.make_code = make_code
        self.make_token = make_token
        self.make_id = make_id or (lambda: secrets.token_hex(16))

    # team side

    def mint_code(self, member: Member, request: MintCode) -> MintedCode:
        if request.source:
            if request.reconnect or request.room:
                raise BotRoutineRejected(400, "a code for a bot source names no bot and no room")
            now = self.clock()
            code = self.make_code()
            self.store.add_code(PairingCode(code, member.workspace, member.email, now + PAIRING_TTL,
                                            purpose=SOURCE_PURPOSE))
            return MintedCode(format_code(code), now + PAIRING_TTL)
        if request.reconnect:
            link = self.store.link(member.workspace, request.reconnect)
            if link is not None:
                self._may_change(member, link)
            else:
                # An agent here before bots were linked (Erawan OPS as a cloud agent) pairs by reconnecting.
                owner = self.workspace.agent_owner(member.workspace, request.reconnect)
                if owner is None:
                    raise BotRoutineRejected(404, "no such bot")
                if not (member.admin or member.email == owner):
                    raise BotRoutineRejected(403, "only whoever added this bot, or an admin, may reconnect it")
        # A bot joins the team like any bot: no room until somebody adds it to one or takes a routine
        # into one. A room is still taken from a caller that names one (older clients).
        if request.room and self.workspace.room(member.workspace, request.room) is None:
            raise BotRoutineRejected(400, "no such room")
        room = request.room or None
        now = self.clock()
        code = self.make_code()
        self.store.add_code(PairingCode(code, member.workspace, member.email, now + PAIRING_TTL, room,
                                        request.reconnect or None))
        return MintedCode(format_code(code), now + PAIRING_TTL)

    def code_status(self, member: Member, code: str) -> CodeStatus:
        found = self.store.code(normalize_code(code))
        if found is None or found.workspace != member.workspace or found.created_by != member.email:
            raise BotRoutineRejected(404, "no such code")
        link = self.store.link(member.workspace, found.agent_name) if found.agent_name else None
        return CodeStatus(found.redeemed_at is not None, _aware(found.expires_at) < self.clock(),
                          found.agent_name, link.display_name if link else None)

    def _live(self, link: BotLink) -> bool:
        # An agent removed from the Workspace (by any of its doors) takes its link with it, even though the
        # removal does not know about bot links: the link stays on record, so pairing again finds it.
        return link.revoked_at is None and self.workspace.agent_taken(link.workspace, link.agent_name)

    def team_bots(self, member: Member) -> list[TeamBot]:
        bots = []
        for link in self.store.links(member.workspace):
            if link.revoked_at is None and not self._live(link):
                continue
            rows = []
            for routine in self.store.routines(member.workspace, link.agent_name):
                person = dm_person(routine.room)
                if person is not None and not self.workspace.is_member(member.workspace, person):
                    routine = _waiting(routine)  # its person left: it waits until the bot next reports, then saved
                latest = self.store.runs(member.workspace, link.agent_name, routine.key, 1)
                rows.append((routine, latest[0] if latest else None))
            notices = []
            for notice in self.store.notices(member.workspace, link.agent_name):
                notice = self._deliverable(link, notice)  # shown where it would go now; saved on its next send
                latest = self.store.sent(member.workspace, link.agent_name, notice.key, 1)
                notices.append((notice, latest[0] if latest else None))
            bots.append(TeamBot(link, rows, notices))
        return bots

    def _deliverable(self, link: BotLink, notice: BotNotice) -> BotNotice:
        """The notice as it can be delivered: one whose person left, or whose room the bot is no longer in,
        goes back to whoever connected the bot, and waits for the team's choice again."""
        if not notice.taken or not notice.room:
            return notice
        person = dm_person(notice.room)
        if person is not None:
            if self.workspace.is_member(link.workspace, person):
                return notice
        elif notice.room in {r.name for r in self.workspace.bot_rooms(link.workspace, link.agent_name)}:
            return notice
        return replace(notice, room=dm_report_key(link.owner_email, link.agent_name), decided_at=None)

    def choose_notice(self, member: Member, agent_name: str, key: str, choice: TeamChoice) -> BotNotice:
        link = self.store.link(member.workspace, agent_name)
        if link is None:
            raise BotRoutineRejected(404, "no such bot")
        self._may_change(member, link)
        notice = next((n for n in self.store.notices(member.workspace, agent_name) if n.key == key), None)
        if notice is None:
            raise BotRoutineRejected(404, "no such notice")
        room = notice.room
        if choice.dm:
            if not member.email:
                raise BotRoutineRejected(400, "only a person has a direct message to send to")
            room = dm_report_key(member.email, agent_name)
        elif choice.room is not None:
            if self.workspace.room(member.workspace, choice.room) is None:
                raise BotRoutineRejected(400, "no such room")
            room = choice.room
        taken = notice.taken if choice.taken is None else choice.taken
        if taken and not room:
            room = dm_report_key(link.owner_email, agent_name)
        if taken and dm_person(room) is None:
            self.workspace.join_room(member.workspace, agent_name, room)
        changed = replace(notice, taken=taken, room=room, decided_at=self.clock())
        self.store.save_notice(changed)
        return changed

    def sent(self, member: Member, agent_name: str, key: str, limit: int) -> list[BotNoticeSent]:
        if self.store.link(member.workspace, agent_name) is None:
            raise BotRoutineRejected(404, "no such bot")
        return self.store.sent(member.workspace, agent_name, key, max(1, min(limit, SENT_KEPT)))

    def choose(self, member: Member, agent_name: str, key: str, choice: TeamChoice) -> BotRoutine:
        link = self.store.link(member.workspace, agent_name)
        if link is None:
            raise BotRoutineRejected(404, "no such bot")
        self._may_change(member, link)
        routine = next((r for r in self.store.routines(member.workspace, agent_name) if r.key == key), None)
        if routine is None:
            raise BotRoutineRejected(404, "no such routine")
        room = routine.room
        if choice.dm:
            if not member.email:
                raise BotRoutineRejected(400, "only a person has a direct message to report to")
            room = dm_report_key(member.email, agent_name)
        elif choice.room is not None:
            if self.workspace.room(member.workspace, choice.room) is None:
                raise BotRoutineRejected(400, "no such room")
            room = choice.room
        taken = routine.taken if choice.taken is None else choice.taken
        if taken and not room:
            room = link.first_room
            if not room:
                raise BotRoutineRejected(400, "pick the room it reports to")
        if taken and room and dm_person(room) is None:
            self.workspace.join_room(member.workspace, agent_name, room)
        changed = replace(routine, taken=taken, room=room, decided_at=self.clock())
        self.store.save_routine(changed)
        return changed

    def runs(self, member: Member, agent_name: str, key: str, limit: int) -> list[BotRun]:
        if self.store.link(member.workspace, agent_name) is None:
            raise BotRoutineRejected(404, "no such bot")
        return self.store.runs(member.workspace, agent_name, key, max(1, min(limit, RUNS_KEPT)))

    def disconnect(self, member: Member, agent_name: str) -> None:
        link = self.store.link(member.workspace, agent_name)
        if link is None:
            raise BotRoutineRejected(404, "no such bot")
        self._may_change(member, link)
        if link.revoked_at is None:
            self.store.revoke_link(member.workspace, agent_name, self.clock())
            self._stop(member.workspace, agent_name)

    def _may_change(self, member: Member, link: BotLink) -> None:
        if not (member.admin or member.email == link.owner_email):
            raise BotRoutineRejected(403, "only whoever connected this bot, or an admin, may change it")

    # bot sources

    def redeem_source(self, request: SourceRedeem) -> BotSource:
        code = self._usable_code(request.code, SOURCE_PURPOSE)
        name = _text(request.name, MAX_SOURCE_NAME)
        root = (request.root_url or "").strip().rstrip("/")
        key = (request.key or "").strip()
        if not name or not root or not key or len(key) > 4096:
            raise BotRoutineRejected(400, "a source sends its name, root_url and key", "invalid_source")
        if self.door is None:
            raise BotRoutineRejected(400, "this Workspace connects no bot source", "source_refused")
        try:
            self.door.bots(root, key)
        except SourceDoorError as exc:
            raise BotRoutineRejected(400, f"the source's list did not answer with this key: {exc}",
                                     "source_refused")
        now = self.clock()
        source = BotSource(self.make_id(), code.workspace, name, root, code.created_by, now)
        self.store.add_source(source, key)
        self.store.redeem_code(code.code, name, now)
        return source

    def sources(self, member: Member) -> list[BotSource]:
        return self.store.sources(member.workspace)

    def _source(self, member: Member, source_id: str) -> tuple[BotSource, str]:
        found = self.store.source(member.workspace, source_id)
        if found is None or self.door is None:
            raise BotRoutineRejected(404, "no such bot source")
        return found

    def source_bots(self, member: Member, source_id: str) -> list[SourceBot]:
        source, key = self._source(member, source_id)
        try:
            return self.door.bots(source.root_url, key)
        except SourceDoorError as exc:
            raise BotRoutineRejected(502, f"{source.name} did not answer: {exc}", exc.code or "source_unreachable")

    def plan_pair(self, member: Member, source_id: str, agent_name: str) -> PairPlan:
        source, key = self._source(member, source_id)
        problem = agent_name_problem(agent_name or "")
        if problem:
            raise BotRoutineRejected(400, f"invalid agent name: {problem}", "invalid_name")
        link = self.store.link(member.workspace, agent_name)
        if link is not None and self._live(link):
            return PairPlan(source, key, agent_name, None)
        # An agent here under that name that is not linked (added by key, or by a connector) is paired by
        # reconnecting, so it keeps its kind; a disconnected link pairs again with an ordinary code.
        reconnect = None
        if link is None and self.workspace.agent_taken(member.workspace, agent_name):
            reconnect = agent_name
        minted = self.mint_code(member, MintCode(reconnect=reconnect))
        return PairPlan(source, key, agent_name, minted.code)

    def pair_through(self, plan: PairPlan) -> bool:
        if plan.code is None:
            return True
        try:
            return self.door.pair(plan.source.root_url, plan.key, plan.agent_name, plan.code)
        except SourceDoorError as exc:
            raise BotRoutineRejected(exc.status if 400 <= exc.status < 500 else 502, str(exc),
                                     exc.code or "pair_refused", agent_name=plan.agent_name)

    def disconnect_source(self, member: Member, source_id: str) -> None:
        found = self.store.source(member.workspace, source_id)
        if found is None:
            raise BotRoutineRejected(404, "no such bot source")
        if not (member.admin or member.email == found[0].created_by):
            raise BotRoutineRejected(403, "only whoever connected this source, or an admin, may disconnect it")
        self.store.revoke_source(member.workspace, source_id, self.clock())

    # bot side

    def _usable_code(self, given: str, purpose: str | None) -> PairingCode:
        code = self.store.code(normalize_code(given), lock=True)
        if code is None or code.purpose != purpose:
            raise BotRoutineRejected(404, "invalid pairing code", "invalid_code")
        if code.redeemed_at is not None:
            raise BotRoutineRejected(409, "pairing code already used", "used_code")
        if _aware(code.expires_at) < self.clock():
            raise BotRoutineRejected(410, "pairing code expired", "expired_code")
        if not self.workspace.is_member(code.workspace, code.created_by):
            raise BotRoutineRejected(403, "whoever made this code is no longer a member", "owner_gone")
        return code

    def redeem(self, request: Redeem) -> Redeemed:
        code = self._usable_code(request.code, None)
        now = self.clock()
        name = (request.agent_name or "").strip()
        problem = agent_name_problem(name)
        if problem:
            raise BotRoutineRejected(400, f"invalid agent name: {problem}", "invalid_name")
        display = _text(request.display_name, MAX_DISPLAY_NAME_LENGTH) or name
        earlier = self.store.link(code.workspace, name)
        if code.reconnect_agent:
            if name != code.reconnect_agent:
                raise BotRoutineRejected(409, f"this code reconnects {code.reconnect_agent} only", "wrong_bot",
                                         agent_name=code.reconnect_agent)
            owner = earlier.owner_email if earlier else code.created_by
            first_room = earlier.first_room if earlier and earlier.first_room else code.room
        else:
            # A bot that was disconnected pairs again with an ordinary code; a live one reconnects from its page.
            mine = earlier is not None and not self._live(earlier)
            if (earlier is not None and not mine) or (not mine and self.workspace.agent_taken(code.workspace, name)):
                raise BotRoutineRejected(409, "another agent has this name; reconnect it with a code made on its page",
                                         "name_taken")
            owner, first_room = code.created_by, code.room
        answer_key = (request.answer_key or "").strip() or None
        if answer_key:
            problem = self.answer_check(answer_key)
            if problem:
                raise BotRoutineRejected(400, f"the bot's answer key was refused: {problem}", "answer_key_refused")
        anew = self._another_owners(code, earlier, name, owner)
        self.workspace.add_bot(code.workspace, name, display, owner, anew_at=now if anew else None)
        self.workspace.set_answering(code.workspace, name, answer_key, True)
        self.workspace.set_online(code.workspace, name, True)
        if first_room:
            self.workspace.join_room(code.workspace, name, first_room)
        token = self.make_token()
        link = BotLink(code.workspace, name, owner, display, first_room, now)
        self.store.save_link(link, token_hash(token))
        self.store.redeem_code(code.code, name, now)
        return Redeemed(token, link, self.workspace.room(code.workspace, first_room) if first_room else None)

    def _another_owners(self, code: PairingCode, earlier: BotLink | None, name: str, owner: str) -> bool:
        """Whether the name was another owner's bot until now: its direct messages are not this bot's. The
        agent's own owner may differ for good from the link's (add_bot keeps it), so it counts only without a
        link, or when the agent changed hands after the link was made."""
        differs = self.workspace.agent_owner(code.workspace, name) not in (None, owner)
        if earlier is None:
            return differs
        if code.reconnect_agent:
            return False
        return earlier.owner_email != owner or (
            differs and self.workspace.joined_after(code.workspace, name, earlier.created_at))

    def bot(self, token: str | None) -> BotLink:
        link = self.store.link_by_token(token_hash(token)) if is_bot_token(token) else None
        if link is None:
            raise BotRoutineRejected(401, "unknown bot token", "unknown_token")
        if not self._live(link) or not self.workspace.is_member(link.workspace, link.owner_email):
            raise BotRoutineRejected(401, "this connection was revoked", "revoked")
        return link

    def me(self, link: BotLink) -> BotSelf:
        return BotSelf(link, self.workspace.bot_rooms(link.workspace, link.agent_name),
                       self.store.routines(link.workspace, link.agent_name),
                       [self._deliverable(link, n) for n in self.store.notices(link.workspace, link.agent_name)])

    def unlink(self, link: BotLink) -> None:
        self.store.revoke_link(link.workspace, link.agent_name, self.clock())
        self._stop(link.workspace, link.agent_name)

    def _stop(self, workspace: str, agent_name: str) -> None:
        # A disconnected bot neither reports nor answers; its messages stay.
        self.workspace.set_answering(workspace, agent_name, None, False)
        self.workspace.set_online(workspace, agent_name, False)

    def declare(self, link: BotLink, routines: list[DeclaredRoutine]) -> list[BotRoutine]:
        if len(routines) > MAX_ROUTINES:
            raise BotRoutineRejected(400, f"at most {MAX_ROUTINES} routines")
        keys = [r.key for r in routines]
        if len(set(keys)) != len(keys) or not all(_KEY.match(k or "") for k in keys):
            raise BotRoutineRejected(400, "each routine needs its own key: letters, digits, . _ : -")
        now = self.clock()
        known = {r.key: r for r in self.store.all_routines(link.workspace, link.agent_name)}
        # Declared at pairing: nothing was declared before, so the team took them when it paired.
        first = not known
        out = []
        for r in routines:
            before = known.get(r.key)
            routine = BotRoutine(
                link.workspace, link.agent_name, r.key, _text(r.name, 200) or r.key, _text(r.what), _cron(r.cron),
                _text(r.timezone, 64) or "UTC", r.next_at, r.enabled,
                taken=before.taken if before else (first and link.first_room is not None),
                decided_at=before.decided_at if before else (now if first and link.first_room else None),
                room=before.room if before else link.first_room,
                retired_at=None,
            )
            self.store.save_routine(routine)
            out.append(routine)
        for key, before in known.items():
            if key not in keys and before.retired_at is None:
                self.store.save_routine(replace(before, retired_at=now))
        if first and link.first_room and out:
            self.workspace.join_room(link.workspace, link.agent_name, link.first_room)
        return out

    def declare_notices(self, link: BotLink, notices: list[DeclaredNotice]) -> list[BotNotice]:
        if len(notices) > MAX_NOTICES:
            raise BotRoutineRejected(400, f"at most {MAX_NOTICES} notices")
        keys = [n.key for n in notices]
        if len(set(keys)) != len(keys) or not all(_KEY.match(k or "") for k in keys):
            raise BotRoutineRejected(400, "each notice needs its own key: letters, digits, . _ : -")
        now = self.clock()
        known = {n.key: n for n in self.store.all_notices(link.workspace, link.agent_name)}
        out = []
        for position, n in enumerate(notices):
            before = known.get(n.key)
            notice = BotNotice(
                link.workspace, link.agent_name, n.key, _text(n.name, 200) or n.key, _text(n.what), bool(n.loud),
                # New: it reaches whoever connected the bot at once, and shows as new until the team chooses.
                taken=before.taken if before else True,
                room=before.room if before else dm_report_key(link.owner_email, link.agent_name),
                decided_at=before.decided_at if before else None,
                retired_at=None,
            )
            self.store.save_notice(notice, position)
            out.append(notice)
        for key, before in known.items():
            if key not in keys and before.retired_at is None:
                self.store.save_notice(replace(before, retired_at=now))
        return out

    async def report(self, link: BotLink, run: ReportedRun) -> BotRun:
        if run.status not in RUN_STATUSES:
            raise BotRoutineRejected(400, "status is ok, failed or missed")
        if not (run.run_id or "").strip() or len(run.run_id) > 128:
            raise BotRoutineRejected(400, "run_id is required")
        routine = next((r for r in self.store.routines(link.workspace, link.agent_name) if r.key == run.routine), None)
        if routine is None:
            raise BotRoutineRejected(404, "no such routine; declare it first", "unknown_routine")
        if not routine.taken or not routine.room:
            raise BotRoutineRejected(409, "this workspace did not take this routine", "not_taken")
        person = dm_person(routine.room)
        if person is not None and not self.workspace.is_member(link.workspace, person):
            # Whoever it reported to left the team: the routine waits for the team again.
            self.store.save_routine(_waiting(routine))
            raise BotRoutineRejected(409, "this workspace did not take this routine", "not_taken", keep=True)
        saved = self.store.run(link.workspace, link.agent_name, run.run_id)
        message_id = saved.message_id if saved else None
        text = (run.message or "").strip()
        if text and message_id is None:
            message_id = await self.poster.post(link.workspace, link.agent_name, routine.room, text[:MAX_MESSAGE],
                                                f"{run.routine}:{run.run_id}")
        stored = BotRun(saved.id if saved else self.make_id(), link.workspace, link.agent_name, routine.key,
                        run.run_id, run.due_at, run.status, _text(run.summary, 500), run.started_at,
                        run.finished_at, message_id)
        self.store.save_run(stored)
        self.store.trim_runs(link.workspace, link.agent_name, routine.key, RUNS_KEPT)
        return stored

    async def message(self, link: BotLink, message: BotMessage) -> SentMessage:
        text = (message.text or "").strip()
        if not text:
            raise BotRoutineRejected(400, "text is required")
        ref = (message.ref or "").strip() or self.make_id()
        if len(ref) > 128:
            raise BotRoutineRejected(400, "ref is at most 128 characters")
        notice_key = (message.notice or "").strip()
        if notice_key:
            return await self._notice(link, message, notice_key, text, ref)
        room = (message.room or "").strip()
        if room:
            # Only where people brought it: a bot does not walk into a room on its own.
            if room not in {r.name for r in self.workspace.bot_rooms(link.workspace, link.agent_name)}:
                raise BotRoutineRejected(403, "the bot is not a member of that room", "not_in_room")
        else:
            room = dm_report_key(link.owner_email, link.agent_name)
        message_id = await self.poster.post(link.workspace, link.agent_name, room, text[:MAX_MESSAGE],
                                            f"message:{ref}")
        return SentMessage(message_id, room)

    async def _notice(self, link: BotLink, message: BotMessage, key: str, text: str, ref: str) -> SentMessage:
        if (message.room or "").strip():
            raise BotRoutineRejected(400, "a notice goes where the team chose: send no room with it")
        notice = next((n for n in self.store.notices(link.workspace, link.agent_name) if n.key == key), None)
        if notice is None:
            raise BotRoutineRejected(404, "no such notice; declare it first", "unknown_notice")
        if not notice.taken:
            raise BotRoutineRejected(409, "this workspace does not take this notice", "not_taken")
        earlier = self.store.sent_by_ref(link.workspace, link.agent_name, ref)
        if earlier is not None:
            return SentMessage(earlier.message_id, notice.room, key)
        deliverable = self._deliverable(link, notice)
        if deliverable != notice:
            self.store.save_notice(deliverable)
        message_id = await self.poster.post(link.workspace, link.agent_name, deliverable.room, text[:MAX_MESSAGE],
                                            f"message:{ref}")
        summary = _text(message.summary, 200) if message.summary else _summary(text)
        self.store.add_sent(BotNoticeSent(self.make_id(), link.workspace, link.agent_name, key, ref, summary,
                                          message_id, self.clock()), SENT_KEPT)
        return SentMessage(message_id, deliverable.room, key)
