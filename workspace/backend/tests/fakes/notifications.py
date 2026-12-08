from copy import copy
from dataclasses import asdict
from datetime import datetime, timezone
from types import SimpleNamespace

from app.business.access import WorkspaceCredentials
from app.business.notifications import NotificationViewer, SIGNAL_KINDS


CUTOFF = datetime(2026, 12, 1, tzinfo=timezone.utc)
PERSON = "reviewer@test"
VIEWER = NotificationViewer(True, PERSON)
CREDENTIALS = WorkspaceCredentials("workspace-token", None)


class MemoryInbox:
    def __init__(self):
        self.rows = {}
        self.workspaces = {"workspace": SimpleNamespace(id="workspace")}
        self.calls = []
        self.hidden = {("workspace", PERSON): {"private"}}
        self.approval_statuses = {}
        self.before_write = None
        self.wrote = False
        self.fail_write = False
        self.effects = []
        self.pending_effects = []

    def add(self, id, *, workspace_id="workspace", recipient_email=PERSON, kind=None, channel_name="visible",
            status="active", is_read=False, created_at=CUTOFF, action_ref=None,
            title="Deploy finished", message="staging is live", created_by="openagents:alpha",
            priority="normal", thread_id=None, link_url=None, read_at=None):
        self.rows[id] = SimpleNamespace(
            id=id, workspace_id=workspace_id, recipient_email=recipient_email, kind=kind,
            channel_name=channel_name, status=status, is_read=is_read, created_at=created_at,
            read_at=read_at, action_ref=action_ref, title=title, message=message,
            created_by=created_by, priority=priority, thread_id=thread_id, link_url=link_url,
        )
        return self.rows[id]

    def open(self):
        assert self.before_write is None
        self.before_write = {id: copy(row) for id, row in self.rows.items()}
        self.calls.append("open")

    def write(self):
        assert self.before_write is not None
        self.wrote = True

    def commit(self):
        assert self.wrote
        self.wrote = False
        self.before_write = None
        self.calls.append("commit")
        callbacks, self.pending_effects = self.pending_effects, []
        for callback in callbacks:
            callback()

    def rollback(self):
        self.rows = self.before_write
        self.before_write = None
        self.wrote = False
        self.pending_effects.clear()
        self.calls.append("rollback")

    def hidden_rooms(self, workspace, viewer):
        return frozenset(self.hidden.get((workspace, viewer.email), ()))

    def _visible(self, workspace, audience):
        for row in self.rows.values():
            if row.workspace_id != workspace or row.channel_name in audience.hidden_rooms:
                continue
            if audience.recipient is not None and row.recipient_email not in (None, audience.recipient):
                continue
            if audience.signal_recipient is not None:
                if row.recipient_email != audience.signal_recipient:
                    continue
                if row.kind in SIGNAL_KINDS and row.created_at < audience.signal_cutoff:
                    continue
            if audience.kinds and row.kind not in audience.kinds:
                continue
            if not audience.kinds and row.kind in SIGNAL_KINDS:
                continue
            yield row

    def page(self, workspace, query, audience):
        rows = [row for row in self._visible(workspace, audience)
                if (not query.status or row.status == query.status)
                and (query.is_read is None or row.is_read == query.is_read)]
        rows.sort(key=lambda row: row.created_at, reverse=True)
        return rows[query.offset:query.offset + query.limit]

    def unread_count(self, workspace, audience):
        return sum(row.status == "active" and not row.is_read for row in self._visible(workspace, audience))

    def statuses(self, workspace, ids):
        return {
            approval_id: self.approval_statuses[(workspace, approval_id)]
            for approval_id in ids
            if (workspace, approval_id) in self.approval_statuses
        }

    def locate(self, notification_id):
        self.calls.append(("locate", notification_id))
        row = self.rows.get(notification_id)
        return row, self.workspaces.get(row.workspace_id) if row else None

    def allowed(self, workspace, caller, *, minimum_role=None):
        self.calls.append(("authorization", workspace.id, caller))
        return caller == CREDENTIALS

    def insert(self, draft):
        assert self.before_write is not None
        self.calls.append("insert")
        if self.fail_write:
            raise RuntimeError("Notification insert failed")
        row = SimpleNamespace(
            id=f"notice-{len(self.rows) + 1}", **asdict(draft), status="active",
            is_read=False, created_at=CUTOFF, read_at=None,
        )
        self.rows[row.id] = row
        return row

    def schedule(self, push, after_commit):
        assert self.before_write is not None
        self.calls.append("register push")

        def dispatch():
            assert self.before_write is None
            assert push.id in self.rows
            self.effects.append(push)
            self.calls.append("push")

        (after_commit or self.pending_effects.append)(dispatch)

    def mark_all_read(self, workspace, when):
        rows = [row for row in self.rows.values() if row.workspace_id == workspace and row.status == "active"
                and not row.is_read and row.kind not in SIGNAL_KINDS]
        for row in rows:
            self.mark_read(row, when)
        return len(rows)

    def mark_channel_read(self, workspace, recipient, channel, when):
        rows = [row for row in self.rows.values() if (row.workspace_id, row.recipient_email, row.channel_name)
                == (workspace, recipient, channel) and row.kind in SIGNAL_KINDS and not row.is_read]
        for row in rows:
            self.mark_read(row, when)
        return len(rows)

    def mark_read(self, row, when):
        row.is_read, row.read_at = True, when

    def dismiss(self, row):
        row.status = "dismissed"
