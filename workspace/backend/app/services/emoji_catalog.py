"""The Unicode emoji catalogue used by both the reaction API and its pickers."""

from functools import lru_cache
from pathlib import Path
from typing import TypedDict

QUICK_REACTIONS_KEY = "quick_reactions"
_DATA = Path(__file__).resolve().parents[1] / "data" / "unicode-emoji" / "emoji-test.txt"


class EmojiEntry(TypedDict):
    emoji: str
    name: str


class EmojiGroup(TypedDict):
    name: str
    emojis: list[EmojiEntry]


@lru_cache(maxsize=1)
def _load() -> tuple[list[EmojiGroup], dict[str, str]]:
    groups: list[EmojiGroup] = []
    sequences: list[str] = []
    canonical: dict[str, str] = {}
    for line in _DATA.read_text(encoding="utf-8").splitlines():
        if line.startswith("# group: "):
            groups.append({"name": line.removeprefix("# group: "), "emojis": []})
        if not line or line.startswith("#"):
            continue
        fields, _, comment = line.partition("#")
        points, status = fields.split(";")
        emoji = "".join(chr(int(point, 16)) for point in points.split())
        sequences.append(emoji)
        if status.strip() in ("fully-qualified", "component"):
            name = comment.split(None, 2)[2]
            groups[-1]["emojis"].append({"emoji": emoji, "name": name})
            canonical[emoji.replace("\ufe0f", "")] = emoji
    # Unicode lists the forms that omit one or more emoji presentation selectors.
    # They should count toward the same reaction as the fully qualified form.
    return groups, {emoji: canonical.get(emoji.replace("\ufe0f", ""), emoji) for emoji in sequences}


def emoji_groups() -> list[EmojiGroup]:
    return _load()[0]


def reaction_emoji(value: str) -> str:
    emoji = _load()[1].get(value)
    if emoji is None:
        raise ValueError("Choose one emoji")
    return emoji


def quick_reactions(value: object) -> list[str]:
    if not isinstance(value, list) or len(value) != 6 or any(not isinstance(item, str) for item in value):
        raise ValueError("Choose six emoji")
    choices = [reaction_emoji(item) for item in value]
    if len(set(choices)) != len(choices):
        raise ValueError("Choose six different emoji")
    return choices
