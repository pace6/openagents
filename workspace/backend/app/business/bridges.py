"""Select and stage messages crossing a chat-platform bridge."""

import json
import logging
import re
from contextlib import AbstractContextManager, ExitStack
from dataclasses import dataclass, field
from typing import Optional, Protocol

from app.business.conversations import AppendedMessage, UnitOfWork
from app.business.shared_facts import Agents

logger = logging.getLogger("app.services.integrations")

CHANNEL_PREFIX = "ext-"
THREAD_SEPARATOR = "~"


@dataclass(frozen=True)
class NamedSender:
    name: str
    title: str


@dataclass(frozen=True)
class SlackSender:
    bot_token: str = field(repr=False)
    user_id: str
    channel_id: str
    channel_type: str | None


@dataclass(frozen=True)
class LarkSender:
    open_id: str
    chat_id: str
    chat_type: str | None


@dataclass(frozen=True)
class BridgedMessage:
    binding_id: str
    conversation: str
    sender: NamedSender | SlackSender | LarkSender
    text: str
    provider_facts: dict
    topic_title: str | None = None


@dataclass(frozen=True)
class RelayMessage:
    workspace_id: str
    type: str | None
    source: str | None
    target: str | None
    payload: dict | None
    metadata: dict | None


@dataclass(frozen=True)
class BridgeBinding:
    id: str
    platform: str
    default_agent: str | None
    domain: str | None


@dataclass(frozen=True)
class PlatformBinding:
    id: str
    platform: str
    bot_token: str = field(repr=False)
    config: dict


@dataclass(frozen=True)
class BridgePost:
    room: str
    source: str
    text: str
    integration: dict


class BridgePostRejected(ValueError):
    """Room staging refused the post and supplied its reason."""


class BridgePort(Protocol):
    # [DRIVING-PORT]: BridgePort.receive(message)
    def receive(self, message: BridgedMessage) -> None:
        """Use case: G6.1.
        Concept: a chat message a person sent through Slack, Telegram or Lark.
        Contract: resolves the sender's name, then, in the ingest session, reads the active binding with
        its live Workspace, reuses the room mapped to the chat or topic or stages a new one with the
        binding's default agent as master and participant (never the built-in assistant), with the shared
        Workspace credential, stages the message as a room post, commits the room and the post together
        and runs the effects of the post, while the ingest session is open: poll-cache invalidation, feed
        publication, hosted work and workflow advancement, in that order. It records the
        binding's result on its own session after the ingest session closes. It does nothing for an empty
        text, a sender whose name cannot be resolved and a binding that is not active. A Room refusal rolls
        back and is recorded as the binding's error; any other failure is logged and recorded, not raised.
        Not guaranteed: that an effect after the commit succeeds.
        """

    # [DRIVING-PORT]: BridgePort.relay(message)
    def relay(self, message: RelayMessage) -> None:
        """Use case: G6.2.
        Concept: a saved room reply relayed to the chat platform.
        Contract: sends a saved room reply to the chat platform its room is bridged to, and records the
        result on the binding. It takes only a posted chat message with text, from a person or an agent, in
        a bridged room, that did not come in through an integration; anything else is left out. It closes
        its binding read session before sending to the chat or topic, and records the result separately. A
        failed
        send is logged and recorded as the binding's error; the committed post stays in the room. The
        integrations service (app/services/integrations.py) calls it after a post commits. It opens no unit
        of work.
        Not guaranteed: that the platform received the message.
        """


class Bindings(Protocol):
    # [DRIVEN-PORT]: Bindings.binding(binding_id)
    def binding(self, binding_id: str) -> BridgeBinding | None:
        """Concept: chat-platform bindings.
        Contract: reads an active binding with its live Workspace for receiving, in the ingest session, or
        None when the binding is not active or its Workspace is missing or deleted.
        Not guaranteed: a binding remaining active after it is read.
        """

    # [DRIVEN-PORT]: Bindings.for_room(workspace_id, room)
    def for_room(self, workspace_id: str, room: str) -> tuple[PlatformBinding, str] | None:
        """Concept: chat-platform bindings.
        Contract: reads the active bridge binding for a mapped room in the Workspace, with the key of its
        chat or topic, and releases the read session before delivering; None when the room is not mapped.
        Not guaranteed: a binding remaining active after it is read.
        """

    # [DRIVEN-PORT]: Bindings.record_result(binding_id, error)
    def record_result(self, binding_id: str, error: str | None) -> None:
        """Concept: chat-platform bindings.
        Contract: records the event time and last error on its own session.
        """


class BridgeRooms(Protocol):
    # [DRIVEN-PORT]: BridgeRooms.room(name)
    def room(self, name: str) -> bool:
        """Concept: rooms mapped to a platform chat or topic.
        Contract: reports whether the Workspace already has that room name, in any status.
        """

    # [DRIVEN-PORT]: BridgeRooms.provision(name, title, master)
    def provision(self, name: str, title: str, master: str | None) -> None:
        """Concept: rooms mapped to a platform chat or topic.
        Contract: stages and flushes the supplied room name, title and master, and attaches the master as a
        member, in the receive transaction.
        Not guaranteed: a room committed before the post.
        """


class BridgePosts(Protocol):
    # [DRIVEN-PORT]: BridgePosts.stage(post)
    def stage(self, post: BridgePost) -> AppendedMessage:
        """Concept: a platform message as a Room post.
        Contract: stages the post with the loaded Workspace's shared credential and the existing Room
        stage, in the receive transaction. It returns the recorded post and notices, or raises the Room
        refusal as a rejected post.
        Not guaranteed: a commit or delivery.
        """


class BridgeEffects(Protocol):
    # [DRIVEN-PORT]: BridgeEffects.after_post(message)
    def after_post(self, message: AppendedMessage) -> None:
        """Concept: effects of a committed incoming post.
        Contract: tries poll cache, feed, hosted run and workflow, separately and in order, while the
        ingest session is open. A failure of one is not raised and does not stop the next.
        Not guaranteed: receipt by a feed subscriber or completion by an agent.
        """


class BridgePlatforms(Protocol):
    # [DRIVEN-PORT]: BridgePlatforms.display_name(binding_id, sender)
    def display_name(self, binding_id: str, sender: SlackSender | LarkSender) -> str | None:
        """Concept: provider name lookup and chat delivery.
        Contract: reads the sender's name using the platform's cached lookup. Slack uses the receiving
        credential. Lark reads and releases the binding before the lookup and returns None for a missing
        binding.
        """

    # [DRIVEN-PORT]: BridgePlatforms.send(binding, conversation, sender, text, *, is_agent)
    def send(self, binding: PlatformBinding, conversation: tuple[str, str | None],
             sender: str, text: str, *, is_agent: bool) -> None:
        """Concept: provider name lookup and chat delivery.
        Contract: uses the resolved binding to deliver the text to the supplied chat or topic.
        Not guaranteed: a provider receiving a message on timeout.
        """


class BridgeWork(Protocol):
    # [DRIVEN-PORT]: BridgeWork.session()
    def session(self) -> AbstractContextManager[None]:
        """Concept: the receive worker's session.
        Contract: opens and closes the session used for the binding, room, stage and post-commit effects.
        Not guaranteed: a commit merely from closing the session.
        """


def conversation_key(chat_id: str, thread_root: Optional[str] = None) -> str:
    return f"{chat_id}{THREAD_SEPARATOR}{thread_root}" if thread_root else chat_id


def split_conversation_key(key: str) -> tuple[str, Optional[str]]:
    """(chat id, thread root id or None) — the inverse of :func:`conversation_key`."""
    chat_id, _, root = (key or "").partition(THREAD_SEPARATOR)
    return chat_id, root or None


def channel_name_for(binding: BridgeBinding, external_chat_id: str) -> str:
    """Deterministic workspace channel name for one external conversation."""
    return f"{CHANNEL_PREFIX}{binding.platform}-{str(binding.id)[:8]}-{external_chat_id}"


def parse_channel_name(name: str) -> Optional[tuple[str, str, str]]:
    """Inverse of :func:`channel_name_for` → (platform, binding8, chat_id)."""
    if not name.startswith(CHANNEL_PREFIX):
        return None
    parts = name[len(CHANNEL_PREFIX):].split("-", 2)
    if len(parts) != 3 or not all(parts[:2]):
        return None
    return parts[0], parts[1], parts[2]


def _slug(text: str) -> str:
    """Human-source slug: 'Jane Doe' → 'jane-doe' (mention-safe charset)."""
    slug = re.sub(r"[^\w\-]+", "-", (text or "").strip()).strip("-").lower()
    return slug[:48] or "user"


def _display_name(source: str) -> Optional[str]:
    """'openagents:coder' → 'coder'; 'human:jane' → 'jane'; system → None."""
    if source.startswith("openagents:"):
        return source[len("openagents:"):]
    if source.startswith("human:"):
        return source[len("human:"):]
    return None


SLACK_MENTION = re.compile(r"<@([A-Z0-9]+)(?:\|[^>]*)?>")


def clean_slack_text(text: str, bot_user_id: Optional[str]) -> str:
    """Strip the bot's own mention; keep other mentions readable."""
    def repl(m):
        return "" if bot_user_id and m.group(1) == bot_user_id else f"@{m.group(1)}"
    cleaned = SLACK_MENTION.sub(repl, text or "")
    # <https://url|label> → label, <https://url> → url
    cleaned = re.sub(r"<(https?://[^>|]+)\|([^>]+)>", r"\2", cleaned)
    cleaned = re.sub(r"<(https?://[^>]+)>", r"\1", cleaned)
    return cleaned.strip()


def topic_title(text: str) -> str:
    line = " ".join((text or "").split())
    return line if len(line) <= 60 else line[:59] + "…"


def lark_text_from_message(message: dict, bot_open_id: Optional[str]) -> str:
    """Extract plain text; swap @_user_N placeholders for readable @names and
    drop the bot's own mention (it's routing noise once bridged)."""
    try:
        text = json.loads(message.get("content") or "{}").get("text") or ""
    except Exception:
        return ""
    for mention in message.get("mentions") or []:
        key = mention.get("key")
        if not key:
            continue
        mention_open_id = ((mention.get("id") or {}).get("open_id"))
        if bot_open_id and mention_open_id == bot_open_id:
            replacement = ""
        else:
            replacement = f"@{mention.get('name') or 'user'}"
        text = text.replace(key, replacement)
    return text.strip()


def parse_telegram(binding_id: str, chat_id, chat: dict, sender: dict, text: str) -> BridgedMessage:
    name = sender.get("username") or sender.get("first_name") or "user"
    return BridgedMessage(
        binding_id, str(chat_id), NamedSender(name, chat.get("title") or name),
        text, {"telegramUserId": sender.get("id")},
    )


def parse_slack(binding_id: str, bot_token: str, bot_user_id: str | None,
                event: dict) -> BridgedMessage | None:
    text = clean_slack_text(event.get("text", ""), bot_user_id)
    if not text:
        return None
    channel_id = event.get("channel")
    channel_type = event.get("channel_type")
    user_id = event.get("user") or "unknown"
    root = event.get("thread_ts") or event.get("ts")
    return BridgedMessage(
        binding_id, conversation_key(channel_id, root), SlackSender(bot_token, user_id, channel_id, channel_type),
        text, {"slackUserId": user_id, "slackChannelType": channel_type, "slackThreadTs": root},
        topic_title(text) if root else None,
    )


def parse_lark(binding_id: str, bot_open_id: str | None, sender_open_id: str | None,
               message: dict) -> BridgedMessage | None:
    text = lark_text_from_message(message, bot_open_id)
    if not text:
        return None
    chat_id = message.get("chat_id")
    chat_type = message.get("chat_type")
    open_id = sender_open_id or "unknown"
    root = message.get("root_id") or message.get("message_id")
    return BridgedMessage(
        binding_id, conversation_key(chat_id, root), LarkSender(open_id, chat_id, chat_type),
        text, {"larkOpenId": open_id, "larkChatType": chat_type, "larkRootId": root},
        topic_title(text) if root else None,
    )


def _room_title(binding: BridgeBinding, title: str) -> str:
    if binding.platform == "slack":
        label = "Slack"
    elif binding.platform == "lark":
        label = "Feishu" if binding.domain == "feishu" else "Lark"
    else:
        label = "Telegram"
    return f"{label}: {title}" if title else f"{label} chat"


class Bridges:
    def __init__(self, bindings: Bindings, rooms: BridgeRooms, posts: BridgePosts, effects: BridgeEffects,
                 platforms: BridgePlatforms, sessions: BridgeWork, work: UnitOfWork, agents: Agents):
        self.bindings = bindings
        self.rooms = rooms
        self.posts = posts
        self.effects = effects
        self.platforms = platforms
        self.sessions = sessions
        self.work = work
        self.agents = agents

    def _sender(self, message: BridgedMessage) -> NamedSender | None:
        sender = message.sender
        if isinstance(sender, NamedSender):
            return sender
        name = self.platforms.display_name(message.binding_id, sender)
        if name is None:
            return None
        if message.topic_title is not None:
            return NamedSender(name, message.topic_title)
        if isinstance(sender, SlackSender):
            return NamedSender(name, name if sender.channel_type == "im" else f"#{sender.channel_id}")
        return NamedSender(name, name if sender.chat_type == "p2p" else f"Group {sender.chat_id[-6:]}")

    def receive(self, message: BridgedMessage) -> None:
        sender = self._sender(message)
        if sender is None or not (message.text or "").strip():
            return
        error = None
        ingest = ExitStack()
        ingest.enter_context(self.sessions.session())
        try:
            binding = self.bindings.binding(message.binding_id)
            if binding is None:
                return
            name = channel_name_for(binding, message.conversation)
            if not self.rooms.room(name):
                master = binding.default_agent
                if master == "yumi" and self.agents.builtin_assistant():
                    master = None
                self.rooms.provision(name, _room_title(binding, sender.title), master)

            try:
                posted = self.posts.stage(BridgePost(
                    name, f"human:{binding.platform}-{_slug(sender.name)}", message.text,
                    {"binding_id": binding.id, "platform": binding.platform, "chat_id": message.conversation,
                     **message.provider_facts},
                ))
            except BridgePostRejected as exc:
                logger.warning("integrations: inbound event rejected: %s", exc)
                error = f"event rejected: {exc}"
                self.work.rollback()
                return
            self.work.write()
            self.work.commit()
            self.effects.after_post(posted)
        except Exception as exc:
            logger.exception("integrations: inbound ingest failed for %s", message.binding_id)
            error = str(exc)
        finally:
            ingest.close()
            self.bindings.record_result(message.binding_id, error)

    def relay(self, message: RelayMessage) -> None:
        if message.type != "workspace.message.posted":
            return
        payload = message.payload or {}
        if (payload.get("message_type") or "chat") != "chat":
            return
        target = str(message.target or "")
        if not target.startswith("channel/" + CHANNEL_PREFIX):
            return
        if (message.metadata or {}).get("integration"):
            return
        source = str(message.source or "")
        sender = _display_name(source)
        if sender is None:
            return
        text = str(payload.get("content") or "").strip()
        if not text:
            return

        resolved = self.bindings.for_room(message.workspace_id, target[len("channel/"):])
        if resolved is None:
            return
        binding, key = resolved
        conversation = split_conversation_key(key)
        error = None
        try:
            self.platforms.send(binding, conversation, sender, text,
                                is_agent=source.startswith("openagents:"))
        except Exception as exc:
            logger.exception("integrations: relay to %s failed", binding.platform)
            error = str(exc)
        self.bindings.record_result(binding.id, error)
