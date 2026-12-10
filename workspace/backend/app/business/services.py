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
    def service(self, workspace: str, key: str) -> ServiceRecord | None: ...

    def backing_agent(self, workspace: str, name: str) -> RequestAgent | None: ...

    def reviewer(self, workspace: str, email: str) -> bool: ...

    def all_services(self, workspace: str) -> Iterable[ServiceRecord]: ...

    def service_act(self, workspace: str, service: ServiceRecord) -> bool: ...

    def save(self, workspace: str, owner: str, agreement: ServiceAgreement,
             service: ServiceRecord | None) -> ServiceRecord: ...


class ServiceAgreementsPort(Protocol):
    def list_services(self, workspace: str, person: str | None) -> list[dict]: ...

    def agree_service(self, workspace: str, person: str | None, agreement: ServiceAgreement,
                      key: str | None = None) -> dict: ...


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
