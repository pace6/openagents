"""Agreement and list operations for services bound to one agent."""

from collections.abc import Iterable
from dataclasses import dataclass, replace
from typing import Protocol

from app.business.conversations import UnitOfWork
from app.business.shared_facts import RequestAgent
from app.business.sharing import StartRefused, StartService


@dataclass(frozen=True)
class ServiceAgreement:
    agent_name: str
    name: str
    description: str
    instructions: str
    example_requests: list[str]
    required_inputs: str | None
    request_approver_email: str | None


class ServiceRecord(StartService, Protocol):
    owner_email: str
    description: str
    instructions: str
    example_requests: list[str]
    required_inputs: str | None
    request_approver_email: str | None


def service_view(service: ServiceRecord, person: str | None) -> dict:
    view = {key: getattr(service, key) for key in (
        "id", "agent_name", "owner_email", "name", "description", "example_requests",
        "required_inputs", "request_approver_email",
    )}
    view["can_manage"] = service.owner_email == person
    if view["can_manage"]:
        view["instructions"] = service.instructions
    return view


class ServiceAgreementsStore(Protocol):
    # [DRIVEN-PORT]: ServiceAgreementsStore.service(workspace, key)
    def service(self, workspace: str, key: str) -> ServiceRecord | None:
        """Concept: an agent service and the owner's conditions for it.
        Contract: returns the Workspace's service with the id, or None. No lock.
        """

    # [DRIVEN-PORT]: ServiceAgreementsStore.backing_agent(workspace, name)
    def backing_agent(self, workspace: str, name: str) -> RequestAgent | None:
        """Concept: an agent service and the owner's conditions for it.
        Contract: returns the Workspace's agent member with the name, removed ones included, or None. No
        lock.
        """

    # [DRIVEN-PORT]: ServiceAgreementsStore.reviewer(workspace, email)
    def reviewer(self, workspace: str, email: str) -> bool:
        """Concept: an agent service and the owner's conditions for it.
        Contract: answers whether the email is a person with the owner, admin or member role in the
        Workspace. No lock.
        """

    # [DRIVEN-PORT]: ServiceAgreementsStore.all_services(workspace)
    def all_services(self, workspace: str) -> Iterable[ServiceRecord]:
        """Concept: an agent service and the owner's conditions for it.
        Contract: returns the Workspace's services, oldest first. No lock.
        """

    # [DRIVEN-PORT]: ServiceAgreementsStore.service_act(workspace, service)
    def service_act(self, workspace: str, service: ServiceRecord) -> bool:
        """Concept: an agent service and the owner's conditions for it.
        Contract: answers whether the request's caller may use the service. No lock.
        """

    # [DRIVEN-PORT]: ServiceAgreementsStore.save(workspace, owner, agreement, service)
    def save(self, workspace: str, owner: str, agreement: ServiceAgreement,
             service: ServiceRecord | None) -> ServiceRecord:
        """Concept: an agent service and the owner's conditions for it.
        Contract: stages a new service of the owner when none is given, or the given one, with the
        agreement's fields; returns it. The caller owns commit.
        """


class ServiceAgreementsPort(Protocol):
    # [DRIVING-PORT]: ServiceAgreementsPort.list_services(workspace, person)
    def list_services(self, workspace: str, person: str | None) -> list[dict]:
        """Use case: G7.1.
        Concept: the agent services a person may use.
        Contract: returns the Workspace's services the caller may use, oldest first; the instructions only
        to the service's owner, with whether the person may manage it. It opens no unit of work. Routers
        (app/routers/agent_services.py) call it.
        """

    # [DRIVING-PORT]: ServiceAgreementsPort.agree_service(workspace, person, agreement, key)
    def agree_service(self, workspace: str, person: str | None, agreement: ServiceAgreement,
                      key: str | None = None) -> dict:
        """Use case: G7.1.
        Concept: an agent's owner offering it as a service under their conditions, created or changed.
        Contract: in one unit of work, saves the service, a new one or the one with the key, with the
        approver's email lowercased, and commits; returns its view for the owner. It refuses a missing
        service (404), an agent that is missing, removed or not the person's own (403), a change by
        anyone but the service's owner (403), a change of agent (422) and an approver who is not a
        Workspace member (422). Any error rolls back. Routers (app/routers/agent_services.py) call it.
        """


class ServiceAgreements:
    def __init__(self, work: UnitOfWork, services: ServiceAgreementsStore):
        self.work = work
        self.services = services

    def list_services(self, workspace, person):
        services = [service for service in self.services.all_services(workspace)
                    if self.services.service_act(workspace, service)]
        return [service_view(service, person) for service in services]

    def agree_service(self, workspace, person, agreement, key=None):
        self.work.open()
        try:
            service = None
            if key is not None:
                service = self.services.service(workspace, key)
                if service is None:
                    raise StartRefused(404, "Service not found", detail=True)
            agent = self.services.backing_agent(workspace, agreement.agent_name)
            if not agent or agent.status == "removed" or not person or agent.owner_email != person:
                raise StartRefused(403, "Create services only from your own agents", detail=True)
            if service and service.owner_email != person:
                raise StartRefused(403, "Only the service owner can change it", detail=True)
            if service and service.agent_name != agreement.agent_name:
                raise StartRefused(422, "Create a new service to use a different agent", detail=True)
            reviewer = (agreement.request_approver_email or "").strip().lower() or None
            if reviewer and not self.services.reviewer(workspace, reviewer):
                raise StartRefused(422, "Choose a workspace member to approve requests", detail=True)
            service = self.services.save(workspace, person, replace(agreement, request_approver_email=reviewer), service)
            self.work.write()
            self.work.commit()
        except Exception:
            self.work.rollback()
            raise
        return service_view(service, person)
