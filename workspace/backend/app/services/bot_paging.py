"""Paging for the server's bot tools. A cursor is a position, not authority."""

import base64
import binascii
import hashlib
import json
from dataclasses import dataclass, replace

from app.config import config


CURSOR_ITEM_CHANGED = "This item has changed. Start the read again without a cursor."


class InvalidCursor(ValueError):
    pass


def _scope_key(scope):
    return hashlib.sha256(json.dumps(scope, default=str).encode()).hexdigest()[:16]


def schemas(tools):
    """Apply the same optional argument to the existing read tools."""
    return [
        {**tool, "inputSchema": {**tool["inputSchema"], "properties": {
            **tool["inputSchema"]["properties"],
            "cursor": {"type": "string", "description": "Cursor from the previous result. Keep the other arguments the same."},
        }}}
        for tool in tools
    ]


@dataclass(frozen=True)
class Document:
    text: str


@dataclass(frozen=True)
class Group:
    heading: str
    records: tuple[str, ...]


@dataclass(frozen=True)
class Page:
    scope: str
    offset: int
    position: int
    snapshot: int | None
    continued: bool = False

    @classmethod
    def open(cls, args, *scope, snapshot=None, scope_modes=()):
        """Open a fresh page or decode a continuation at its saved snapshot.

        With `scope_modes`, a cursor may match any candidate mode key. Before
        rendering, call `with_resolved_scope` with the selected mode appended
        to the scope.
        """
        keys = tuple(_scope_key((*scope, mode)) for mode in scope_modes) or (_scope_key(scope),)
        cursor = args.get("cursor")
        if cursor is None:
            return cls(keys[0], 0, 0, snapshot)
        try:
            if not isinstance(cursor, str) or len(cursor) > 160:
                raise ValueError
            version, received, offset, position, timestamp = json.loads(base64.b64decode(cursor, altchars=b"-_", validate=True))
            if (version != 1 or received not in keys or type(offset) is not int or type(position) is not int
                    or not 0 <= offset <= 2**31 - 1 or not 0 <= position <= 2**31 - 1
                    or (timestamp is not None and (type(timestamp) is not int or not 0 <= timestamp <= 2**53 - 1))
                    or (snapshot is None) != (timestamp is None)):
                raise ValueError
        except (TypeError, ValueError, binascii.Error):
            raise InvalidCursor("Invalid cursor for this read. Use the previous result's cursor with the same arguments.") from None
        return cls(received, offset, position, timestamp, continued=True)

    def with_resolved_scope(self, *scope):
        """Require a continuation to keep the mode selected at its original snapshot."""
        key = _scope_key(scope)
        if self.continued and self.scope != key:
            raise InvalidCursor(CURSOR_ITEM_CHANGED)
        return replace(self, scope=key)

    def _footer(self, offset, position, remaining):
        cursor = base64.urlsafe_b64encode(json.dumps([1, self.scope, offset, position, self.snapshot],
                                                      separators=(",", ":")).encode()).decode()
        return f"More: {remaining}.\nCursor: {cursor}"

    def render(self, items, *, header="", remaining="next items", limit=None, reverse=False, keep_first=False, empty=None, tail=""):
        """Render whole records. Only a Document may continue within an item."""
        picked = []
        size = len(header) + bool(header) + len(tail) + bool(tail)
        footer = "No more " + remaining + "."
        for index, item in enumerate(items, self.offset):
            position = self.position if index == self.offset else 0
            if position and not isinstance(item, (Document, Group)):
                raise InvalidCursor(CURSOR_ITEM_CHANGED)
            body = (item.text[position:] if isinstance(item, Document) else
                    "\n".join((item.heading, *item.records[position:])) if isinstance(item, Group) else item)
            next_footer = self._footer(index, position, remaining)
            # Reserve room for the longer continuation when a document can split.
            continuation = ("rest of this room and any later rooms" if isinstance(item, Group) else "rest of this item")
            room = config.BOT_READ_CHARS - size - max(len(next_footer), len(self._footer(index, 2**31 - 1, continuation))) - 1
            if (limit is not None and len(picked) >= limit) or (picked and len(body) > room):
                footer = next_footer
                break
            if isinstance(item, Group) and len(body) > room:
                # Only split an activity room if it cannot fit a page of its own.
                records = [item.heading]
                group_size = len(item.heading) + 1
                for part, record in enumerate(item.records[position:], position):
                    if len(records) > 1 and group_size + len(record) > room:
                        footer = self._footer(index, part, "rest of this room and any later rooms")
                        break
                    records.append(record)
                    group_size += len(record) + 1
                else:
                    picked.append("\n".join(records))
                    size += group_size
                    continue
                picked.append("\n".join(records))
                break
            if isinstance(item, Document) and len(body) > room:
                length = max(1, room)
                picked.append(body[:length])
                footer = self._footer(index, position + length, "rest of this item")
                break
            picked.append(body)
            size += len(body) + 1
        if reverse:
            start = int(keep_first and self.offset == 0)
            picked[start:] = reversed(picked[start:])
        if not picked and empty:
            return empty + "\n" + footer
        return "\n".join([*([header] if header else []), *picked, footer, *([tail] if tail else [])])


def batches(fetch, offset=0, size=32):
    """Fetch a small SQL window at a time; the caller stops after its text budget."""
    while rows := fetch(offset, size):
        yield from rows
        if len(rows) < size:
            return
        offset += len(rows)
