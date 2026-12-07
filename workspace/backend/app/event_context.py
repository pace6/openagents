"""Request data shared by Workspace event entries and their existing helpers."""


class EventContext:
    def __init__(self, network_id: str, agent_address: str = "", **extra: object):
        self.network_id = network_id
        self.agent_address = agent_address
        self.extra = extra
