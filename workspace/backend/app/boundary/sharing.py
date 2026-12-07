"""Open Sharing request queries on the caller's database session."""

from contextlib import contextmanager

from app.business.agent_consent import ConsentPort
from app.business.agent_sharing import AgentSharingPort, SharingActor
from app.business.services import ServiceAgreementsPort
from app.business.sharing import RequestAgent, RequestRoom, RoomRequests, SharingMode, SharingProjections, StarterAccessPort


def bind_sharing_reads(open_scope, open_projections):
    global _open_scope, _open_projections
    _open_scope, _open_projections = open_scope, open_projections


def room_request_access(db, workspace, room: RequestRoom | None, agent: RequestAgent | None,
                        email: str | None) -> SharingMode:
    with _open_scope(db, workspace) as reads:
        reads: RoomRequests
        return reads.room_request_access(str(workspace), room, agent, email)


def room_request_access_for_agents(db, workspace, room, agents, requester, people):
    with _open_projections(db, workspace) as projections:
        projections: SharingProjections
        return projections.for_room(room, agents, requester, people)


def shared_agent_names(db, workspace):
    with _open_projections(db, workspace) as projections:
        return projections.shared_agents()


def bind_agent_consent(operations: ConsentPort, open_scope):
    global _consent, _consent_scope
    _consent, _consent_scope = operations, open_scope


@contextmanager
def consent_operations(db, workspace, viewer):
    with _consent_scope(db, workspace, viewer=viewer):
        yield _consent


def bind_starter_access(operations: StarterAccessPort, open_scope):
    global _starter, _starter_scope
    _starter, _starter_scope = operations, open_scope


@contextmanager
def starter_access(db, workspace, viewer):
    with _starter_scope(db, workspace, viewer=viewer):
        yield _starter


def bind_agent_sharing(operations: AgentSharingPort, open_scope):
    global _agent_sharing, _agent_sharing_scope
    _agent_sharing, _agent_sharing_scope = operations, open_scope


@contextmanager
def agent_sharing_operations(db, workspace, viewer):
    with _agent_sharing_scope(db, workspace, viewer=viewer):
        yield _agent_sharing, SharingActor(viewer.kind, viewer.email, viewer.owner_email)


def bind_service_agreements(operations: ServiceAgreementsPort, open_scope):
    global _services, _service_scope
    _services, _service_scope = operations, open_scope


@contextmanager
def service_agreements(db, workspace, viewer):
    with _service_scope(db, workspace, viewer=viewer):
        yield _services
