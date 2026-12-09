"""Access facts shared by the Boundary and Business Logic tests."""

from app.access_inputs import Resource
from app.business.access import ConnectionTrust, Explanation, Principal


class MemoryWorkspaceAccess:
    """Credential decisions and person facts supplied to the handler."""

    def __init__(self, workspace):
        self.workspace = workspace
        self.bearer_facts = {}
        self.refused_credentials = set()

    def gate(self, workspace, token, authorization, db, minimum):
        return (token, authorization) not in self.refused_credentials

    def signed_role(self, db, workspace, authorization):
        return self.bearer_facts.get(authorization, (None, None))[0]

    def signed_person(self, db, authorization):
        return self.bearer_facts.get(authorization, (None, None))[1]

    def machine_token(self, db, token):
        return (self.workspace, None) if token == self.workspace.password_hash else (None, None)


class MemoryBrowserExplain:
    """Access driving reads used for the synthetic browser resource."""

    def resolve_principal(self, db, workspace, token, authorization, agent_name=None):
        return Principal("human", email="browser-explainer@issue.test", role="member", workspace_id=workspace.id)

    def load_resource(self, db, workspace_id, kind, resource_id):
        return Resource(kind, resource_id, None, "public")

    def explain(self, db, principal, resource, right, workspace_id):
        return Explanation(True, "public", "Public resource")


class MemoryWorkspaceCredentials:
    """The stored credential facts used by the Workspace gate."""

    def __init__(self, open_without_token=False, *, authoritative_bearer=False, token_matches=False, role=None):
        self._open_without_token = open_without_token
        self._authoritative_bearer = authoritative_bearer
        self._token_matches = token_matches
        self._role = role

    def deleted(self) -> bool:
        return False

    def uses_authoritative_bearer(self) -> bool:
        return self._authoritative_bearer

    def shared_token_matches(self) -> bool:
        return self._token_matches

    def signed_role(self) -> str | None:
        return self._role

    def connection_trust(self) -> ConnectionTrust:
        return ConnectionTrust.MISSING

    def open_without_token(self) -> bool:
        return self._open_without_token


class MemoryResourceRights:
    """Access permission facts for a single resource and caller."""

    def __init__(self, *, owns=False, participant=False):
        self._owns = owns
        self._participant = participant

    def owns_resource(self):
        return self._owns

    def room_participant(self):
        return self._participant

    def grants(self):
        return ()

    def owner_access(self):
        return None

    def personal_room(self):
        return None

    def group_label(self, group):
        raise AssertionError("No group fact was seeded")

    def assistant(self):
        return None

    def shared_in_room(self):
        return False

    def attached_room_access(self):
        return None

    def builtin_assistant(self):
        return False


class MemoryDirectoryAccess:
    """The room and agent lists that Access excludes from Discover."""

    def __init__(self, *, rooms=(), agents=()):
        self._rooms = set(rooms)
        self._agents = set(agents)

    def resolve_principal(self, db, workspace, token, authorization, agent_name=None):
        return Principal("human", email="reader@acme.test", role="member", workspace_id=workspace.id)

    def hidden_agent_names(self, db, workspace_id, viewer, members):
        return self._agents

    def agent_usable_by(self, db, workspace_id, agent_names):
        return {}

    def legacy_agent_visibility(self, usable):
        return "personal"

    def can_start_agent_thread(self, db, workspace_id, viewer, member):
        return False

    def hidden_channel_names(self, db, workspace_id, viewer):
        return self._rooms


class MemoryGroupAccess:
    """The signed viewer's groups and grants receipt."""

    def __init__(self, groups, grants):
        self.groups = groups
        self.grants = grants

    def resolve_principal(self, db, workspace, token, authorization, agent_name=None):
        return Principal("human", email="vic@acme.test", role="viewer", workspace_id=workspace.id)

    def groups_and_grants_for_viewer(self, db, workspace_id, principal):
        return self.groups, self.grants
