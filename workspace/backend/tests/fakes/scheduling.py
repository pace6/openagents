"""Memory ports for scheduling tests."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone

from app.business.conversations import AppendedMessage
from app.business.routines import QueueHistory
from app.business.scheduling import TimerCancellation


class RecordingRoomMessageStaging:
    def __init__(self):
        self.messages = []

    async def stage_message(self, message):
        self.messages.append(message)
        return AppendedMessage(message, ())


class MemoryWork:
    def __init__(self):
        self.commits = 0
        self.changed = False

    def open(self):
        self.changed = False

    def write(self):
        self.changed = True

    def commit(self):
        assert self.changed
        self.commits += 1


class MemoryTimers:
    def __init__(self, timers=(), workspace="ws", clock=None):
        self.workspace = workspace
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.rows = {timer.id: timer for timer in timers}

    def cancellation_target(self, timer_id):
        timer = self.rows.get(timer_id)
        return TimerCancellation(timer.id, timer.workspace, timer.status) if timer else None

    def get(self, timer_id):
        timer = self.rows.get(timer_id)
        return timer if timer is not None and timer.workspace == self.workspace else None

    def add(self, timer):
        self.rows[timer.id] = replace(timer, created_at=self.clock())

    def active(self, channel):
        timers = (timer for timer in self.rows.values() if timer.workspace == self.workspace
                  and timer.status == "active" and (not channel or timer.channel == channel))
        return sorted(timers, key=lambda timer: timer.fires_at)

    def due(self, now):
        return [timer for timer in self.rows.values() if timer.status == "active" and timer.fires_at <= now][:50]

    def set_status(self, timer, status):
        row = self.rows[timer.id]
        assert row.workspace == timer.workspace
        self.rows[timer.id] = replace(row, status=status)


class MemoryMessages:
    def __init__(self):
        self.posts = []

    def workspace(self, workspace):
        if workspace == "missing":
            return None
        self.loaded = workspace
        return self

    def event_write_allowed(self):
        return self.loaded != "refused"

    async def stage(self, chat):
        assert self.loaded == chat.workspace
        self.posts.append(chat)


class MemoryQueue:
    def __init__(self, work, now, *, claim=True, last_fire=None, answered=False, history=QueueHistory((), ())):
        self.work = work
        self.now = now
        self.claim = claim
        self.last = last_fire
        self.has_answer = answered
        self.history = history
        self.stamped = []

    def claim_due(self, routine_id, now, next_fire):
        assert (routine_id, now, next_fire) == ("routine", self.now, self.now + timedelta(minutes=10))
        return self.claim

    def latest_fire(self, workspace, room):
        assert (workspace, room, self.work.commits) == ("ws", "routines:agent-alpha", 1)
        return self.last

    def answered(self, workspace, room, agent, after):
        assert (agent, after) == ("agent-alpha", self.last)
        return self.has_answer

    def recent_runs(self, workspace, room, agent):
        return self.history

    def stamp_fire(self, routine_id, when):
        self.stamped.append((routine_id, when))
