"""Fakes of the hosted-run ports (business/driven_ports.py, business/hosted_runs.py), writing each call to one log."""

from app.business.hosted_run import Completed


class Work:
    def __init__(self, log):
        self.log = log

    def rollback(self):
        self.log.append("rollback")


class Configs:
    def __init__(self, configs):
        self.configs = configs

    def active(self, agent_names):
        return {name: self.configs[name] for name in agent_names if name in self.configs}


class Runners:
    def __init__(self, log, outcome=Completed(), run_id=None):
        self.log, self.outcome, self.run_id = log, outcome, run_id

    async def run(self, config, item, on_started, on_finished):
        self.log.append("run")
        if self.run_id is not None:
            await on_started(self.run_id)
            on_finished()
        return self.outcome

    async def poll(self, config, record):
        self.log.append("poll")
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


class Presence:
    def __init__(self, log):
        self.log = log

    def mark(self, agent, room, busy):
        self.log.append(("busy" if busy else "idle", agent, room))

    def clear(self):
        self.log.append("clear")


class Records:
    def __init__(self, log, stale=()):
        self.log, self.stale = log, list(stale)

    async def started(self, record):
        self.log.append(("started", record))

    def finished(self, record):
        self.log.append(("finished", record.trigger_id))

    def claim_stale(self, limit):
        self.log.append(("claim", limit))
        return self.stale


class Errors:
    def __init__(self, log):
        self.log = log

    async def post(self, item, agent, text):
        self.log.append(("post", agent, text))

    async def post_unconfirmed(self, item, agent, text):
        self.log.append(("post-unconfirmed", agent, text))


class Workspaces:
    def resolve_busy_room(self, name, agent):
        return None if name == "gone" else name
