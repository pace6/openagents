"""The Workspace settings, agent facts and event history read by Glance."""

from contextlib import contextmanager
from datetime import datetime, timezone

from sqlalchemy import select

from app.business.glance import GlanceBot
from app.business.hosted_runs import HostedConfigs
from app.database import SessionLocal
from app.infrastructure.glance import bot_answer, bot_capability
from app.infrastructure.postgres.conversations import _message, _scope_state, open_read_scope
from app.models import Channel, PersonalSetting, WorkspaceMember
from app.services.event_store import Channels, Order, RawEventIds, Since

CHOICE = "glance"
OVER = "glance_over"


class PostgresGlanceSettings:
    def _read(self, email, key, field):
        store = _scope_state.get().store
        row = store.db.get(PersonalSetting, (store.workspace_id, email, key))
        return row.value.get(field) if row and isinstance(row.value, dict) else None

    def _save(self, email, key, value):
        store = _scope_state.get().store
        row = store.db.get(PersonalSetting, (store.workspace_id, email, key))
        if row is None:
            store.db.add(PersonalSetting(workspace_id=store.workspace_id, user_email=email, key=key, value=value))
        else:
            row.value, row.updated_at = value, datetime.now(timezone.utc)

    def choice(self, email):
        return self._read(email, CHOICE, "by")

    def save_choice(self, email, by):
        self._save(email, CHOICE, {"by": by})

    def put_away(self, email):
        return self._read(email, OVER, "items")

    def save_put_away(self, email, items):
        self._save(email, OVER, {"items": items})


class PostgresGlanceBots:
    def __init__(self, configs: HostedConfigs, snapshot_target, read_capabilities):
        self.configs = configs
        self.snapshot_target = snapshot_target
        self.read_capabilities = read_capabilities

    def members(self):
        store = _scope_state.get().store
        rows = store.db.execute(select(
            WorkspaceMember.agent_name, WorkspaceMember.display_name, WorkspaceMember.owner_email,
        ).where(
            WorkspaceMember.workspace_id == store.workspace_id, WorkspaceMember.status != "removed",
        ))
        return [GlanceBot(name, label, owner) for name, label, owner in rows]

    def targets(self, names):
        targets = {}
        for name, cfg in self.configs.active(names).items():
            target = self.snapshot_target(cfg)
            if target is not None:
                targets[name] = target
        return targets

    def capability(self, target):
        return bot_capability(target, self.read_capabilities)
    answer = staticmethod(bot_answer)


class PostgresGlanceHistory:
    def rooms(self):
        store = _scope_state.get().store
        return dict(store.db.execute(select(Channel.name, Channel.title).where(
            Channel.workspace_id == store.workspace_id, Channel.status == "active", Channel.service_id.is_(None),
        )).all())

    def recent(self, rooms, since_ms, limit):
        store = _scope_state.get().store
        rows = store.read_messages(Channels(tuple(rooms)), Since(since_ms, limit, Order.NEWEST_BY_TIME))
        return [_message(row) for row in rows]

    def still(self, ids):
        store = _scope_state.get().store
        found = store.get_events(RawEventIds(tuple(ids)))
        return {row.id for row in found.values() if not (row.metadata_ or {}).get("recalled")}


class PostgresGlanceWork:
    @contextmanager
    def reading(self, workspace_id):
        with SessionLocal() as db, open_read_scope(db, workspace_id):
            yield
