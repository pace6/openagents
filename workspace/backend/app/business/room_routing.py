"""Decisions shared by the Workspace room routes."""

import re
from collections.abc import Collection, Iterator
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import List, Optional

from markdown_it import MarkdownIt
from markdown_it.rules_block.state_block import StateBlock
from markdown_it.rules_inline.backticks import backtick
from markdown_it.rules_inline.state_inline import StateInline
from markdown_it.token import Token

from app.business.message_identity import human_sender_email


TASK_CHANNEL_PREFIX = "task:"
DEFAULT_TITLES = {"New Thread", "Session 1", None, ""}
_ADDRESS_RE = re.compile(r"@([\w-]+)")
_BOTS_ALL_RE = re.compile(r"(?<![\w.@+-])@all(?![\w@+-]|\.[\w])", re.IGNORECASE)
_BOTS_ONLY_RE = re.compile(r"(?<![\w.@+-])@bots(?![\w@+-]|\.[\w])", re.IGNORECASE)
_BOTS_ONLY_THAI_RE = re.compile(r"(?<![\w.@+-])@บอท(?![A-Za-z0-9_@+-])")


def title_from_message(room, content):
    if room.title_manually_set or room.title not in DEFAULT_TITLES or not content or not content.strip():
        return None
    first_line = content.strip().split("\n")[0]
    title = first_line[:60].rstrip()
    return title + "..." if len(first_line) > 60 else title


def extract_mentions(content: str, known_agents: List[str]) -> List[str]:
    """Parse @agent-name mentions from message text, validated against known agents."""
    if not content or not known_agents:
        return []
    # Match @word patterns (agent names are alphanumeric + hyphens)
    raw_mentions = _ADDRESS_RE.findall(content)
    # Only return mentions that match actual workspace members
    known_set = set(known_agents)
    return [m for m in raw_mentions if m in known_set]


def extract_leading_mention(content: str, known_agents: List[str]) -> Optional[str]:
    """Return the agent name if the message starts with @agent-name, else None."""
    if not content or not known_agents:
        return None
    m = re.match(r"^\s*@([\w-]+)(?![\w@.+-])", content)
    if m and m.group(1) in set(known_agents):
        return m.group(1)
    return None


def fallback_targets(event, channel, mentions: List[str], online_names: set = None) -> List[str]:
    """Determine target agents when LLM router is unavailable.

    Priority: explicit @mentions → master (for human/member msgs) → online
    participant → any participant. When ``online_names`` is provided, an online
    participant is chosen over an offline one so messages aren't stranded on a
    dead agent. An explicit @mention is always honored as-is (the user chose it).
    """
    if mentions:
        return [mentions[0]]
    if channel.master_agent:
        if event.source.startswith("openagents:"):
            sender = event.source[len("openagents:"):]
            # Master's own messages: no self-trigger
            if sender == channel.master_agent:
                return []
        return [channel.master_agent]
    # No master — prefer an online participant, else the first participant.
    participants = [p.agent_name for p in (channel.participants or [])]
    if online_names:
        online_first = [p for p in participants if p in online_names]
        if online_first:
            return [online_first[0]]
    return [participants[0]] if participants else []


def explicit_agent_targets(
    event, content: str, known_agents: List[str], exclude: Optional[set] = None,
) -> Optional[List[str]]:
    """Deterministic targets for an AGENT message that addresses someone
    explicitly; None when it doesn't (caller falls back to the router).

    Two unambiguous forms are honored, so they never depend on the LLM
    router's judgment (which has dropped an explicit "@yumi done" as "stop"
    and woken agents that were merely referred to):
      • metadata.explicit_targets — the sender declares exactly who it is
        handing off to (the built-in assistant derives this from the
        @mentions in its reply; an empty list means "nobody").
      • a LEADING @mention ("@bob can you verify?") — the message opens by
        addressing one agent.
    Self-targets and unknown names are dropped. Names in ``exclude`` are
    dropped too — but the message still counts as explicitly addressed, so
    an agent addressing only an excluded name wakes nobody rather than
    falling through to the router.
    """
    source = event.source or ""
    if not source.startswith("openagents:"):
        return None
    sender = source[len("openagents:"):]
    excluded = exclude or set()
    declared = (event.metadata or {}).get("explicit_targets")
    if isinstance(declared, list):
        known = set(known_agents)
        return [
            t for t in declared
            if isinstance(t, str) and t in known and t != sender and t not in excluded
        ]
    lead = extract_leading_mention(content, known_agents)
    if lead and lead != sender:
        return [] if lead in excluded else [lead]
    return None


def explicit_human_mentions(content, known_agents):
    mentions, _, _ = _prose_mentions(content, known_agents)
    return mentions


def _locate_inline_code(state: StateInline, silent: bool) -> bool:
    start, count = state.pos, len(state.tokens)
    matched = backtick(state, silent)
    if len(state.tokens) > count and state.tokens[-1].type == "code_inline":
        state.tokens[-1].meta["source_span"] = (start, state.pos)
    return matched


_FOOTNOTE_DEFINITION = re.compile(r"\[\^[^\]\r\n]+\]:")
_LEGACY_CODE_SPANS = re.compile(r"```[\s\S]*?```|`[^`]*`")


def _parse_footnote_body(state: StateBlock, start_line: int, end_line: int, silent: bool) -> bool:
    start = state.bMarks[start_line] + state.tShift[start_line]
    label = _FOOTNOTE_DEFINITION.match(state.src, start)
    if label is None or state.is_code_block(start_line):
        return False
    if silent:
        return True

    indent = state.blkIndent + 4
    stop = start_line + 1
    while stop < end_line:
        next_line = state.skipEmptyLines(stop)
        if next_line >= end_line or state.sCount[next_line] < indent:
            break
        stop = next_line + 1

    first_line = state.src[label.end():state.eMarks[start_line]].lstrip(" \t")
    continuation = state.getLines(start_line + 1, stop, indent, False)
    body = StateBlock(first_line + "\n" + continuation, state.md, state.env, state.tokens)
    body.level = state.level + 1
    first_token = len(state.tokens)
    state.md.block.tokenize(body, 0, body.lineMax)
    for token in state.tokens[first_token:]:
        if token.map is not None:
            if token.map[0] == 0 and token.type in ("fence", "code_block"):
                token.meta.setdefault("footnote_body_width", len(first_line))
            token.map = [line + start_line for line in token.map]
    state.line = stop
    return True


_CODE_MARKDOWN = MarkdownIt("commonmark", {"html": False})
_CODE_MARKDOWN.enable("table").enable("strikethrough")
_CODE_MARKDOWN.inline.ruler.at("backticks", _locate_inline_code)
_CODE_MARKDOWN.block.ruler.before("reference", "footnote_body", _parse_footnote_body,
                                {"alt": ["paragraph", "reference"]})


def _table_source(line: str) -> tuple[str, list[int]]:
    # Table cells share a row, and the tokenizer removes the escape before a pipe.
    escapes = {match.start() for match in re.finditer(r"\\(?=\|)", line)}
    columns = [i for i in range(len(line)) if i not in escapes]
    return "".join(line[i] for i in columns), columns


def _inline_code_spans(
    token: Token, source: list[str], line_offsets: list[int], table_rows: dict[int, tuple[str, list[int], int]],
    *, in_cell: bool,
) -> Iterator[tuple[int, int]]:
    spans = iter(child.meta["source_span"] for child in token.children or () if child.type == "code_inline")
    span = next(spans, None)
    if span is None and not in_cell:
        return

    offset = 0
    for row, line in enumerate(token.content.split("\n"), token.map[0]):
        raw_line = source[row]
        end = offset + len(line)
        if in_cell:
            if row not in table_rows:
                cell_source, columns = _table_source(raw_line)
                table_rows[row] = cell_source, columns, 0
            cell_source, columns, cursor = table_rows[row]
            column = cell_source.find(line, cursor)
            if column >= 0:
                table_rows[row] = cell_source, columns, column + len(line)
        else:
            # Container prefixes and virtual indentation are absent from the inline source.
            stripped = line.lstrip(" \t")
            offset = end - len(stripped)
            columns = range(len(raw_line))
            column = raw_line.rfind(stripped)

        while column >= 0 and span is not None and span[0] < end:
            start = max(span[0], offset)
            stop = min(span[1], end)
            if start < stop:
                first = columns[column + start - offset]
                last = columns[column + stop - offset - 1] + 1
                yield line_offsets[row] + first, line_offsets[row] + last
            if span[1] > end:
                break
            span = next(spans, None)
        offset = end + 1


def _renderer_code_spans(content: str) -> Iterator[tuple[int, int]]:
    if not any(marker in content for marker in ("`", "~~~", "    ", "\t")):
        return

    line_breaks = re.compile(r"\r\n?|\n")
    source = line_breaks.split(content.replace("\x00", "\ufffd"))
    line_offsets = [0, *(match.end() for match in line_breaks.finditer(content)), len(content)]
    table_rows: dict[int, tuple[str, list[int], int]] = {}
    tokens = _CODE_MARKDOWN.parse(content)
    for index, token in enumerate(tokens):
        if token.map is None:
            continue
        start, stop = token.map
        if token.type in ("fence", "code_block"):
            width = token.meta.get("footnote_body_width", len(source[start]))
            column = len(source[start]) - width
            yield line_offsets[start] + column, line_offsets[stop]
        elif token.type == "inline":
            in_cell = tokens[index - 1].type in ("th_open", "td_open")
            yield from _inline_code_spans(token, source, line_offsets, table_rows, in_cell=in_cell)


def _prose_mentions(
    content: str, known_agents: list[str], blocked_agents: Collection[str] = (), *, check_groups: bool = False,
) -> tuple[list[str], bool, bool]:
    code = bytearray(len(content))
    for start, stop in _renderer_code_spans(content):
        code[start:stop] = b"\x01" * (stop - start)

    # v81 deletes its spans before matching names. Track the source of each
    # retained character so an address can cross a deleted span as it did at v81.
    parts, offsets, end = [], [], 0
    for match in _LEGACY_CODE_SPANS.finditer(content):
        start, stop = match.span()
        parts.append(content[end:start])
        offsets.extend(range(end, start))
        code[start:stop] = b"\x01" * (stop - start)
        end = stop
    if parts:
        parts.append(content[end:])
        offsets.extend(range(end, len(content)))
    source_indices = offsets if parts else range(len(content))
    mentions = list(dict.fromkeys(
        match[1] for match in _known_agent_matches("".join(parts) if parts else content, known_agents)
        if not any(code[i] for i in source_indices[match.start():match.end()])
    ))

    # Group and denial detection read literal addresses at v81. Check those
    # matches in the same original coordinates, including their code boundaries.
    group = check_groups and any(
        not any(code[match.start():match.end()])
        for pattern in (_BOTS_ALL_RE, _BOTS_ONLY_RE, _BOTS_ONLY_THAI_RE)
        for match in pattern.finditer(content)
    )
    denied = bool(blocked_agents) and any(
        match[1] in blocked_agents and not any(code[match.start():match.end()])
        for match in _ADDRESS_RE.finditer(content)
    )
    return mentions, group, denied


def _known_agent_matches(text: str, known_agents: list[str]) -> Iterator[re.Match[str]]:
    if not known_agents:
        return
    # CJK text need not put spaces around mentions. Match known handles while
    # keeping ASCII email addresses and longer handles out of the match.
    handles = "|".join(re.escape(name) for name in sorted(known_agents, key=len, reverse=True))
    yield from re.finditer(rf"(?<![a-zA-Z0-9_@.+-])@({handles})(?![a-zA-Z0-9_@+-]|\.[a-zA-Z0-9_])", text)


class HumanMentionRule(Enum):
    ANYWHERE = "anywhere"
    LEADING_FIRST = "leading_first"


def human_mention_targets(
    content: str,
    known_agents: list[str],
    room_bot_names: set[str],
    *,
    response_mode: str | None,
    guest: bool,
    blocked_agents: Collection[str],
    people_only: bool,
    mention_rule: HumanMentionRule = HumanMentionRule.ANYWHERE,
) -> list[str] | None:
    """Return targets for a person's post, or None to continue recipient selection."""
    allowed_agents = [name for name in known_agents if name not in blocked_agents]
    if mention_rule is HumanMentionRule.LEADING_FIRST:
        # Issue work and an active workflow step keep the leading-address rule.
        if extract_leading_mention(content, known_agents):
            targets = []
            remaining = content.lstrip()
            while (name := extract_leading_mention(remaining, known_agents)):
                if name not in targets:
                    targets.append(name)
                remaining = re.sub(r"^\s*(?:(?:,|and\b|&)\s*)?(?=@)", "", remaining[len(name) + 1:]).lstrip()
            return targets
        if blocked_agents:
            return []
        text = _LEGACY_CODE_SPANS.sub("", content)
        mentions = list(dict.fromkeys(match[1] for match in _known_agent_matches(text, allowed_agents)))
        group = not guest and (has_bots_all_mention(content) or has_bots_only_mention(content))
        denied = False
    else:
        mentions, group, denied = _prose_mentions(content, allowed_agents, blocked_agents, check_groups=not guest)

    if group:
        mentions = list(dict.fromkeys(mentions + [name for name in allowed_agents if name in room_bot_names]))
    if not mentions and denied:
        return []  # Never redirect a denied explicit request to someone else.

    if mentions or response_mode == "passive":
        return mentions
    if people_only:
        return []
    return None


def named_agent_recipient(content, members, human_names=()):
    """Recognize direct salutations, not incidental references to an agent.

    Full names tolerate spaces in place of hyphens/underscores. A shared alias
    (including a human's name) is ambiguous and must not bypass the router.
    """
    def normalize(name):
        return re.sub(r"[\s_-]+", " ", name.strip()).casefold()

    aliases = {}
    for member in members:
        for name in (member.agent_name, member.display_name):
            if name:
                aliases.setdefault(normalize(name), set()).add(member.agent_name)
    for name in human_names:
        if name:
            aliases.setdefault(normalize(name), set()).add(None)
    matches = set()
    for alias, owners in aliases.items():
        pattern = r"[\s_-]+".join(re.escape(part) for part in alias.split())
        greeting = rf"^\s*(?:hey|hi|hello)\s+{pattern}(?=\s|[,!:?，：！]|$)"
        addressed = rf"^\s*{pattern}(?=\s*[,!:?，：！]|$)"
        if re.search(greeting, content, re.IGNORECASE) or re.search(addressed, content, re.IGNORECASE):
            matches.update(owners)
    return next(iter(matches)) if len(matches) == 1 and None not in matches else None


def has_response_mode(channel) -> bool:
    # Direct chats and dedicated job streams keep their existing execution semantics.
    return not channel.name.startswith(("dm:", "routine:", "routines:", "task:"))


def director_rule(event, channel, mentions: List[str], sender_email: Optional[str]) -> Optional[str]:
    """v1.1 M5 — information vs execution in a directed shared thread.

    One person directs a shared thread (``Channel.director_email``). When a
    DIFFERENT person speaks there:
      • without an @mention → ``"informational"``: the caller asks the router
        whether the message still requests work from a participant (an answer
        to the agent's question, a follow-up). Only a concrete recipient is
        woken, flagged as non-director; otherwise it stays information for
        the record and wakes nobody;
      • with an explicit @mention → still a request to that agent, but flagged
        so the agent can weigh it against the director's instructions
        (returns ``"non_director"``).
    Returns None whenever the rule does not apply: agent/system senders,
    threads without a director, the director themself, a sender we cannot
    identify (legacy token-only clients), Kanban task threads, routine queues
    and DMs. Agent-to-agent routing is untouched.
    """
    if not (event.source or "").startswith("human:") or channel is None:
        return None
    director = (getattr(channel, "director_email", None) or "").strip().lower()
    if not director:
        return None
    name = channel.name or ""
    if name.startswith(TASK_CHANNEL_PREFIX) or name.startswith("routines:") or name.startswith("dm:"):
        return None
    sender = (sender_email or "").strip().lower()
    if not sender or sender == director:
        return None
    return "non_director" if mentions else "informational"


def has_all_mention(content: str) -> bool:
    """Everyone in the room: a standalone @all, @everyone or @ทุกคน, never an
    email address or a longer handle. Thai runs on without spaces, so @ทุกคน
    may be followed by more Thai ("@ทุกคนช่วยดู")."""
    return bool(re.search(r"(?<![\w.@+-])@(?:all|everyone)(?![\w@+-]|\.[\w])", content, re.IGNORECASE)
                or re.search(r"(?<![\w.@+-])@ทุกคน(?![A-Za-z0-9_@+-])", content))


def has_bots_all_mention(content: str) -> bool:
    """@all alone (not @everyone or @ทุกคน): everyone in the room, its bots too (Pixel Team #39)."""
    return bool(_BOTS_ALL_RE.search(content))


def has_bots_only_mention(content: str) -> bool:
    """@bots or @บอท alone: every bot in the room and none of its people
    (Pixel Team #53), so a bot can ask the others to follow up with their
    owners. A person's or a bot's: bot_post.called_room_bots."""
    return bool(_BOTS_ONLY_RE.search(content) or _BOTS_ONLY_THAI_RE.search(content))


_PERSON_MENTION_RE = re.compile(r"(?<![\w.@-])@[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def addresses_people_only(event) -> bool:
    """The message mentions at least one person (web composer's
    `mentioned_humans`, or an `@<email>` token) — callers check separately
    that it mentions no agent."""
    payload = event.payload or {}
    people = payload.get("mentioned_humans")
    if isinstance(people, list) and any(isinstance(x, str) and "@" in x for x in people):
        return True
    content = str(payload.get("content") or "")
    return has_all_mention(content) or bool(_PERSON_MENTION_RE.search(content))


def routing_choice(event, candidates):
    """Persist a pending choice on the original message; no agent is woken."""
    email = human_sender_email(event.payload or {}, event.metadata)
    if candidates and email:
        event.metadata["routing_choice"] = {
            "status": "pending", "requester_email": email.lower(),
            "candidates": list(dict.fromkeys(candidates)),
        }
    event.metadata["routing_decision"] = "ask"
    return []


def has_single_agent_assignment(metadata: dict) -> bool:
    targets = metadata.get("target_agents") or []
    return bool(metadata.get("routing_assignment")) or (len(targets) == 1 and targets[0] != "__no_response__")


def is_routing_agent_online(status: str | None, agent_type: str | None, heartbeat: datetime | None, *,
                            now: datetime, timeout: timedelta) -> bool:
    """Prefer a fresh heartbeat when deciding which agents can take a room turn."""
    if (status or "").lower() != "online":
        return False
    if (agent_type or "").startswith("cloud:"):
        return True
    if heartbeat is None:
        return False
    if heartbeat.tzinfo is None:
        heartbeat = heartbeat.replace(tzinfo=timezone.utc)
    return now - heartbeat <= timeout
