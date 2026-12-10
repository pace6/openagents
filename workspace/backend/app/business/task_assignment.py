"""Run a board task on an agent or a workflow: its room, the issue link and the kickoff."""

from collections.abc import Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Protocol

from app.business.conversations import UnitOfWork
from app.business.issue_discussion import FileView
from app.business.room_lifecycle import NO_AGENT
from app.business.room_routing import TASK_CHANNEL_PREFIX
from app.business.rooms import RoomStore
from app.business.shared_facts import Agents


@dataclass(frozen=True)
class TaskCard:
    id: str
    issue_id: str | None
    title: str
    description: str | None
    status: str
    assignee: str | None
    workflow_id: str | None
    knowledge_ids: tuple[str, ...]
    file_ids: tuple[str, ...]
    created_by: str | None
    channel_name: str | None
    priority: str | None
    position: int | None
    created_at: datetime | None
    updated_at: datetime | None


@dataclass(frozen=True)
class WorkflowPlan:
    id: str
    steps: tuple[dict, ...]

    def step_agents(self) -> list[str | None]:
        """The agent of each agent step, in step order, repeats kept."""
        return [(step.get("assignee") or {}).get("agent") for step in self.steps
                if (step.get("assignee") or {}).get("kind") == "agent"]


@dataclass(frozen=True)
class TaskCaller:
    """Who runs the task, as the request carries it.

    `source` is the source the request named, if any. `may_write_events` is whether the caller's own
    Workspace token may write events: it decides the task room and the kickoff. `credential` is that token,
    which the kickoff is staged with; `authorization` is the request's bearer header. The issue facts read
    the caller from `credential` and `authorization`.
    """
    source: str | None
    may_write_events: bool
    credential: str | None
    authorization: str | None


class TaskAssignmentRefused(Exception):
    """A refusal; `detail` marks the ones today's route answers as an HTTP error detail."""

    def __init__(self, status: int, message: str, *, detail: bool = False):
        super().__init__(message)
        self.status = status
        self.message = message
        self.detail = detail


class TaskCards(Protocol):
    # [DRIVEN-PORT]: TaskCards.task(task_id)
    def task(self, task_id: str) -> TaskCard | None:
        """Concept: a board task card.
        Contract: returns the Workspace's card with the id, or None. No lock.
        """

    # [DRIVEN-PORT]: TaskCards.next_position(status)
    def next_position(self, status: str) -> int:
        """Concept: a board task card.
        Contract: returns the position below the last card of the column, counting the cards flushed so far
        in this unit of work; 0 for an empty column. No lock.
        """

    # [DRIVEN-PORT]: TaskCards.save(card)
    def save(self, card: TaskCard) -> None:
        """Concept: a board task card.
        Contract: stages the card's room, assignee, status and position and flushes them for later reads.
        The caller owns commit.
        """


class TaskRooms(Protocol):
    # [DRIVEN-PORT]: TaskRooms.stage_room(name, title, master, agents, source)
    def stage_room(self, name: str, title: str, master: str | None, agents: Sequence[str], source: str) -> bool:
        """Concept: a task's room and its kickoff, staged in the task's unit of work.
        Contract: stages the task room with its agents and master through room creation staging; False,
        with nothing staged, when the room rules refuse it. The caller owns commit.
        """

    # [DRIVEN-PORT]: TaskRooms.stage_kickoff(room, source, content, attachments, agent, credential)
    def stage_kickoff(self, room: str, source: str, content: str, attachments: Sequence[FileView], agent: str,
                      credential: str | None) -> bool:
        """Concept: a task's room and its kickoff, staged in the task's unit of work.
        Contract: stages the kickoff, with its attachments, addressed to the agent through room post staging
        with the leading-mention rule and the given credential; False when the room refuses it. The caller
        owns commit.
        """


class TaskIssueWork(Protocol):
    # [DRIVEN-PORT]: TaskIssueWork.write_allowed(caller)
    def write_allowed(self, caller: TaskCaller) -> bool:
        """Concept: the Issue a task card belongs to.
        Contract: answers whether the caller's credentials may write in the Workspace as at least a member.
        """

    # [DRIVEN-PORT]: TaskIssueWork.author(caller)
    def author(self, caller: TaskCaller) -> str | None:
        """Concept: the Issue a task card belongs to.
        Contract: returns the caller as an issue author's source: the signed-in person, else the named
        source when it names a person or an agent ("human:user" when none is named); None otherwise.
        """

    # [DRIVEN-PORT]: TaskIssueWork.machine(caller)
    def machine(self, caller: TaskCaller) -> bool:
        """Concept: the Issue a task card belongs to.
        Contract: answers whether the caller is the Workspace's machine credential.
        """

    # [DRIVEN-PORT]: TaskIssueWork.issue(issue_id)
    def issue(self, issue_id: str) -> str:
        """Concept: the Issue a task card belongs to.
        Contract: returns the Issue's status; it refuses an unknown Issue as Issues refuses it.
        """

    # [DRIVEN-PORT]: TaskIssueWork.request_right(issue_id, agent, email)
    def request_right(self, issue_id: str, agent: str, email: str) -> str:
        """Concept: the Issue a task card belongs to.
        Contract: returns the Issue's request right for the agent and person: "no", "yes" or "approval".
        """

    # [DRIVEN-PORT]: TaskIssueWork.link(issue_id, room)
    def link(self, issue_id: str, room: str) -> None:
        """Concept: the Issue a task card belongs to.
        Contract: stages the room as the Issue's work room through Issue discussion; nothing when the Issue
        or room is missing. The caller owns commit.
        """

    # [DRIVEN-PORT]: TaskIssueWork.context(issue_id, knowledge_ids)
    def context(self, issue_id: str | None, knowledge_ids: Sequence[str]) -> str:
        """Concept: the Issue a task card belongs to.
        Contract: returns the context text the kickoff carries, from the Issue and the named Knowledge
        entries, through Issue discussion.
        """

    # [DRIVEN-PORT]: TaskIssueWork.attachments(issue_id, file_ids)
    def attachments(self, issue_id: str | None, file_ids: Sequence[str]) -> list[FileView]:
        """Concept: the Issue a task card belongs to.
        Contract: returns the files the kickoff attaches, through Issue discussion.
        """


class Workflows(Protocol):
    # [DRIVEN-PORT]: Workflows.workflow(workflow_id)
    def workflow(self, workflow_id: str) -> WorkflowPlan | None:
        """Concept: a workflow a task runs.
        Contract: returns the Workspace's workflow with its steps, or None. No lock.
        """

    # [DRIVEN-PORT]: Workflows.resume_or_restart(room, workflow_id, prev_output, attachments)
    def resume_or_restart(self, room: str, workflow_id: str, prev_output: str,
                          attachments: Sequence[FileView]) -> None:
        """Concept: a workflow a task runs.
        Contract: leaves a running run in the room as it is, resumes a paused one, or starts a new one with
        the previous output and attachments.
        Not guaranteed: the caller's commit boundary; posting a step commits the unit of work itself,
        before the caller's own commit.
        """


class TaskAssignmentPort(Protocol):
    # [DRIVING-PORT]: TaskAssignmentPort.assign_task(caller, task_id, agent)
    def assign_task(self, caller: TaskCaller, task_id: str, agent: str | None) -> TaskCard:
        """Use case: I3.3.
        Concept: running a board task on an agent or a workflow.
        Contract: finds or stages the task's room and commits it, then links it to the card and the Issue,
        stages the kickoff addressed to the agent and commits, then moves the card to the bottom of In
        Progress and commits; for a workflow it starts or resumes the workflow instead of a kickoff. A
        reassignment makes the new agent the existing room's master. A caller whose credential may not
        write events gets no new room and no kickoff. Returns the saved card. It refuses a missing card or
        workflow (404), a caller who may not write in the Issue (403), a closed Issue (400), a source that
        names no person or agent (422), an agent the Issue does not share with the caller (403), no agent
        (400), an agent that is not a member (403) and a workflow without steps (400). Any error rolls back
        what is not committed yet. Boundary (app/boundary/tasks.py) calls it.
        Not guaranteed: one commit for the whole run; a failed kickoff or workflow start leaves the
        committed room and loses the card's link.
        """


def bare_agent(name: str | None) -> str | None:
    """An agent reference without its `openagents:` prefix; blank is None."""
    if not name:
        return None
    name = name.strip().removeprefix("openagents:")
    return name or None


def kickoff_message(card: TaskCard, agent: str, context: str = "") -> str:
    """The first message of a task room, framing the work as long-running and naming the board's columns."""
    description = (card.description or "").strip()
    body = f"\n\n{description}" if description else ""
    return (
        f"@{agent} You've been assigned this Kanban task. Work on it to "
        f"completion — this is a long-running task.\n\n"
        f"**{card.title}**{body}{context}\n\n"
        f"When you need information or a decision from a human to continue, "
        f"say so clearly and end your message asking for that input — the "
        f"board will move the card to **Need Input** and notify the team. "
        f"When the task is fully finished, say so clearly and the card moves "
        f"to **Done**. Otherwise keep working and posting progress here."
    )


class TaskAssignment:
    def __init__(self, work: UnitOfWork, cards: TaskCards, agents: Agents, rooms: RoomStore, task_rooms: TaskRooms,
                 issue_work: TaskIssueWork, workflows: Workflows):
        self.work = work
        self.cards = cards
        self.agents = agents
        self.rooms = rooms
        self.task_rooms = task_rooms
        self.issue_work = issue_work
        self.workflows = workflows

    def assign_task(self, caller, task_id, agent):
        """Run the task: its room commits first, then the kickoff, then the card in In Progress.

        A failed kickoff or workflow start leaves the committed room and loses the card's link.
        """
        with self._transaction():
            card = self.cards.task(task_id)
            if card is None:
                raise TaskAssignmentRefused(404, "Task not found")
            source = caller.source
            if card.issue_id:
                source = self._check_issue(caller, card, agent)
            source = source or "human:user"
            if card.workflow_id:
                self._run_workflow(caller, card, source)
            else:
                self._run_agent(caller, card, agent, source)
            self.work.write()
            self.work.commit()
            return self.cards.task(task_id)

    def _check_issue(self, caller, card, agent):
        if not self.issue_work.write_allowed(caller):
            raise TaskAssignmentRefused(403, "You do not have access to this action in this workspace", detail=True)
        if self.issue_work.issue(card.issue_id) == "closed":
            raise TaskAssignmentRefused(400, "Reopen the issue before starting work")
        author = self.issue_work.author(caller)
        if author is None:
            raise TaskAssignmentRefused(422, "Source must identify a human or agent", detail=True)
        names = [bare_agent(agent) or bare_agent(card.assignee)]
        if card.workflow_id:
            plan = self.workflows.workflow(card.workflow_id)
            names = plan.step_agents() if plan else []
        if not self.issue_work.machine(caller):
            for name in filter(None, names):
                if self.issue_work.request_right(card.issue_id, name, author.removeprefix("human:")) == "no":
                    raise TaskAssignmentRefused(
                        403, f"{name} is not shared with you. Ask its owner to enable sharing in this issue.")
        return author

    def _run_agent(self, caller, card, agent, source):
        agent = bare_agent(agent) or bare_agent(card.assignee)
        if not agent:
            raise TaskAssignmentRefused(400, "no agent to run: assign one first")
        if self.agents.agent(agent) is None:
            raise TaskAssignmentRefused(403, f"agent '{agent}' is not a member of this workspace")
        room = card.channel_name or f"{TASK_CHANNEL_PREFIX}{card.id}"
        existing = self.rooms.room(room)
        if existing is None:
            if caller.may_write_events and self.task_rooms.stage_room(room, card.title, agent, [agent], source):
                self.work.write()
                self.work.commit()
        else:
            # Reassignment points the existing room at the new agent.
            self.rooms.save_master(existing.id, agent)
            self.work.write()
        card = self._link(card, room)
        context = self.issue_work.context(card.issue_id, card.knowledge_ids)
        attachments = self.issue_work.attachments(card.issue_id, card.file_ids)
        if caller.may_write_events and self.task_rooms.stage_kickoff(
                room, source, kickoff_message(card, agent, context), attachments, agent, caller.credential):
            self.work.write()
            self.work.commit()
        self._move_to_in_progress(replace(card, assignee=agent))

    def _run_workflow(self, caller, card, source):
        plan = self.workflows.workflow(card.workflow_id)
        if plan is None:
            raise TaskAssignmentRefused(404, "Workflow not found")
        if not plan.steps:
            raise TaskAssignmentRefused(400, "workflow has no steps")
        room = card.channel_name or f"{TASK_CHANNEL_PREFIX}{card.id}"
        if self.rooms.room(room) is None:
            agents = list(dict.fromkeys(name for name in plan.step_agents() if name))
            if caller.may_write_events and self.task_rooms.stage_room(
                    room, card.title, None, agents or [NO_AGENT], source):
                self.work.write()
                self.work.commit()
        card = self._move_to_in_progress(self._link(card, room))
        context = self.issue_work.context(card.issue_id, card.knowledge_ids)
        prev = card.title + (f"\n\n{card.description}" if card.description else "") + context
        self.workflows.resume_or_restart(room, plan.id, prev,
                                         self.issue_work.attachments(card.issue_id, card.file_ids))

    def _link(self, card, room):
        card = replace(card, channel_name=room)
        self.cards.save(card)
        if card.issue_id:
            self.issue_work.link(card.issue_id, room)
        self.work.write()
        return card

    def _move_to_in_progress(self, card):
        # The column's bottom is read after the card's own status is saved, as the board did.
        card = replace(card, status="in_progress")
        self.cards.save(card)
        card = replace(card, position=self.cards.next_position("in_progress"))
        self.cards.save(card)
        self.work.write()
        return card

    @contextmanager
    def _transaction(self):
        self.work.open()
        try:
            yield
        except Exception:
            self.work.rollback()
            raise
