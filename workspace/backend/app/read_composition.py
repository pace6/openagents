"""Bind conversation operations and their adapters."""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from contextlib import contextmanager
from functools import partial
from inspect import iscoroutinefunction

# Register permission commit hooks before binding the access readers.
import app.infrastructure.postgres.permission_cache  # noqa: F401
from app.boundary.access import bind_access_reads
from app.access import bind_workspace_access_reads
from app.boundary.files import bind_file_publications, bind_files
from app.boundary.knowledge import bind_knowledge, bind_knowledge_writes
from app.boundary.issues import bind_issues
from app.boundary.glance import bind_glance
from app.boundary.approvals import bind_approvals
from app.boundary.bot_post_tools import bind_bot_posts
from app.boundary.bot_rooms import bind_bot_room_reads
from app.boundary.bot_tool_dispatch import bind_bot_tool_access
from app.boundary.notifications import bind_notifications
from app.boundary.agent_hub import bind_agent_hub
from app.boundary.assistant_notes import bind_assistant_notes
from app.boundary.virtual_replies import bind_assistant_answers, post_from_runtime as post_assistant_reply
from app.boundary.message_recall import bind_message_recall
from app.boundary.reactions import bind_reactions
from app.boundary.jobs import bind_due_jobs
from app.boundary.agent_lifecycle import bind_agent_lifecycle
from app.boundary.room_lifecycle import bind_room_lifecycle
from app.boundary.public_shares import bind_public_shares
from app.boundary.routines import bind_routines, bind_timers
from app.boundary.bot_routines import bind_bot_routines
from app.boundary.watches import bind_watches
from app.boundary.conversations import (
    bind_conversation_reads, bind_deferred_routing, bind_direct_chats, bind_direct_messages,
    bind_message_staging, bind_room_follow_ups, bind_room_list, bind_room_messages, classify_task_post,
    post_hosted_direct_reply, post_hosted_room_reply, route_room_completion, stage_produced_message,
)
from app.boundary import network_events
from app.boundary.agent_stream import bind_agent_stream
from app.boundary.post_audience import bind_post_audience, tell_about_posted
from app.boundary.routing_choice import bind_routing_choice
from app.business.agent_lifecycle import AgentLifecycle
from app.business.bot_routines import BotRoutineOperations
from app.business.agent_stream import AgentStreamGate
from app.business.agent_consent import AgentConsent
from app.business.agent_sharing import AgentSharing
from app.business.access import DecisionActor
from app.business.approvals import (
    ApprovalExpiryPort, ApprovalOperations, ApprovalRecord, ApprovalWithdrawals, ApprovalWorkspace,
    IssueApprovalRecords,
)
from app.business.bot_posts import BotPosts
from app.business.bot_room_reads import BotRoomReads
from app.business.bot_tools import BotToolAccess
from app.business.agent_hub import AgentHub
from app.business.assistant_answers import AssistantAnswers
from app.business.assistant_notes import AssistantNoteOperations
from app.business.conversations import AppendedMessage, ConversationReads, Message
from app.business.message_recall import MessageRecall
from app.business.message_withdrawal import MessageWithdrawals
from app.business.use_cases.delete_bot_message import DeleteBotMessage
from app.business.sharing import HeldWork, StarterAccess
from app.business.services import ServiceAgreements
from app.business.reactions import Reactions
from app.business.deferred_routing import RouteDeferred
from app.business.direct_chats import DirectChats
from app.business.direct_messages import DirectMessages
from app.business.room_list import RoomList
from app.business.file_publications import FilePublications
from app.business.file_writes import FileWrites
from app.business.files import FileReads
from app.business.glance import Glance
from app.business.knowledge import KnowledgeReads
from app.business.knowledge_writes import KnowledgeWrites
from app.business.issues import IssueOperations
from app.business.issue_discussion import IssueDiscussions
from app.business.network_events import RoomAgentWork, WorkspaceEvents
from app.business.notifications import NotificationStager
from app.business.post_audience import PostAudience, PostAudiencePort
from app.business.routing_choice import RoutingChoice
from app.business.public_shares import PublicShareDecisionStaging, PublicShareOperations, StagePublicLinks
from app.business.owned_changes import BrowserChanges, EntryChanges, FileChanges
from app.business.room_completion import RoomCompletion, RoomCompletionPort
from app.business.room_lifecycle import RoomLifecycle
from app.business.room_messages import RoomMessages
from app.business.room_post_rules import RoomPostRules
from app.business.routines import RoutineOperations, RoutineRequestOperations
from app.business.scheduling import DueJobs, RoutineScheduling, TimerOperations
from app.business.task_progress import TaskProgress, TaskProgressPort
from app.business.watches import WatchFollowUp, WatchItem, WatchOperations
from app.business.workspace_clients import BuilderProgressForwarding
from app.config import config
from app.database import SessionLocal
from app.infrastructure.approval_applicability import ModelApprovalApplicability
from app.infrastructure.builder_progress import HttpBuilderProgress
from app.infrastructure.postgres.acting_people import PostgresActingPeople
from app.infrastructure.postgres.access import (
    PostgresSharedEventAccess, PostgresWorkspaceAccess, PostgresWorkspaceRequestAccess, workspace_access_snapshot,
)
from app.infrastructure.direct_message_effects import DirectPostEffects
from app.infrastructure.file_storage import StoredFileContent
from app.infrastructure.glance import HttpGlanceModel, RedisGlanceCards
from app.infrastructure.postgres.glance import (
    PostgresGlanceBots, PostgresGlanceHistory, PostgresGlanceSettings, PostgresGlanceWork,
)
from app.infrastructure.postgres.agent_lifecycle import PostgresAgentLifecycle
from app.infrastructure.postgres.approvals import (
    PostgresApprovalAccess, PostgresApprovalMessages, PostgresApprovalPolicies, PostgresApprovalSubjects, PostgresApprovals,
    PostgresPublicArtifactApprovals,
)
from app.infrastructure.postgres.conversations import _effects as _effects
from app.infrastructure.postgres.conversations import (
    PostgresAssistantNotes, PostgresInbox, PostgresMessages, PostgresUnitOfWork,
    _scope_state, open_read_scope, schedule_effects,
)
from app.infrastructure.postgres.direct_chats import PostgresConversationTotals, PostgresDirectPreferences
from app.infrastructure.postgres.direct_messages import PostgresDirectMessageContext
from app.services.unread_window import unread_cutoff_ms
from app.infrastructure.postgres.knowledge import PostgresKnowledgeAccess, PostgresKnowledgeEntries
from app.infrastructure.postgres.knowledge_writes import (
    PostgresKnowledgeChangeRecorder, PostgresKnowledgeEntryWrites, PostgresKnowledgeFolders,
    PostgresKnowledgeWriteAccess, open_knowledge_write_scope,
)
from app.infrastructure.file_download import UrlFileDownloads
from app.infrastructure.postgres.file_bridges import PostgresFileLinks, follow_room_folder
from app.infrastructure.postgres.public_shares import (
    PostgresPublicArtifacts, PostgresPublicLinks, PostgresPublicShareWork,
    StoredPublicCopies, StoredPublicShareArchive, WorkspacePublicShareAddress,
)
from app.infrastructure.postgres.files import (
    AssistantNoteUploads, PostgresFileAccess, PostgresFileEvents, PostgresFilePlacement, PostgresFileRecords,
    PostgresPreviewTickets, PostgresPublicationRooms,
)
from app.infrastructure.postgres.deferred_routing import PostgresDeferredRouting
from app.infrastructure.url_parts import split_url
from app.infrastructure.postgres.issues import (
    PostgresIssueAttachmentsWithKnowledge, PostgresIssueBoards, PostgresIssueBridges, PostgresIssueSignals, PostgresIssues,
)
from app.infrastructure.postgres.issue_discussion import (
    PostgresIssueDiscussion, PostgresIssueDiscussionFacts, PostgresIssueDiscussionWork, PostgresIssueWorkRooms,
)
from app.infrastructure.postgres.network_events import PostgresAgentCommands, PostgresNetworkEvents, PostgresPresence
from app.infrastructure.postgres.notifications import (
    PostgresNotificationDelivery, PostgresNotifications, notification_operations,
)
from app.infrastructure.postgres.owned_changes import PostgresBrowserTabs, PostgresEntries, PostgresFiles
from app.infrastructure.postgres.post_audience import PostgresDmNotices, PostgresPostAudienceFacts
from app.infrastructure.postgres.routing_choice import PostgresRoutingChoiceFacts, open_routing_choice_scope
from app.infrastructure.postgres.room_completion import PostgresRoomCompletion
from app.business.room_recipient_selection import RoomRecipientSelection
from app.infrastructure.room_recipient_model import RoomRecipientProvider
from app.infrastructure.postgres.room_recipient_facts import PostgresRoomRecipientFacts, StoredRoutingRoom
from app.infrastructure.postgres.room_messages import PostgresRoomPosting, open_room_post_scope
from app.infrastructure.postgres.agent_hub import PostgresHubFacts
from app.infrastructure.postgres.message_recall import PostgresRecallFacts, publish_recall
from app.infrastructure.postgres.rooms import PostgresRoomAccess, PostgresRooms
from app.infrastructure.postgres.shared_facts import PostgresAccess, PostgresAgents
from app.infrastructure.postgres.routines import PostgresRoutines, open_routine_scope
from app.infrastructure.bot_source_door import HttpBotSourceDoor
from app.infrastructure.postgres.bot_routines import (
    PostgresBotReportPoster, PostgresBotRoutineStore, PostgresBotWorkspace,
)
from app.infrastructure.postgres.due_jobs import PostgresDuePassWork
from app.infrastructure.postgres.scheduled_messages import PostgresScheduledMessages
from app.infrastructure.postgres.stop_history import PostgresStopHistory
from app.infrastructure.postgres.task_progress import PostgresTaskProgress
from app.infrastructure.postgres.timers import PostgresTimers
from app.infrastructure.postgres.watches import (
    PostgresWatchAccess, PostgresWatchMessages, PostgresWatchSubjects, PostgresWatches,
    open_watch_scope,
)
from app.infrastructure.room_delivery import AssistantNoteDelivery, RoomDelivery
from app.infrastructure.routing_choice_delivery import RoutingChoiceDelivery
from app.infrastructure.routine_context import RoutineContextPreparation
from app.infrastructure.watch_delivery import WatchWakeDelivery
from app.boundary.sharing import bind_agent_consent, bind_agent_sharing, bind_service_agreements, bind_sharing_reads, bind_starter_access
from app.infrastructure.postgres.agent_consent import PostgresConsentAccess, PostgresConsentGrants, PostgresConsentRequests
from app.infrastructure.postgres.agent_sharing import PostgresSharingGrants, PostgresSharingInvites, PostgresSharingMemberships
from app.infrastructure.postgres.request_rights import (
    PostgresServiceAgreements, PostgresStarterFacts, open_room_request_scope, open_sharing_projections, room_request_access,
    room_requests,
)
from app.infrastructure.postgres.held_work import PostgresHeldReleaseFacts, PostgresHeldTasks, PostgresSharingMessages
from app.routers.erawan_builder import bind_builder_progress, bind_builder_rooms
from app.services import room_completion
from app.services.event_delivery import publish_event_snapshot
from app.services.yumi import bind_acting_people
from app.services.push import RoomPushDevices
from app.services.message_staging import bind_message_writes
from app.boundary.owned_change_recording import bind_owned_change_recording
from app.boundary.browser_lifecycle import bind_browser_lifecycle
from app.business.browser import BrowserLifecycle
from app.infrastructure.browser import ManagedBrowser
from app.infrastructure.postgres.browser import PostgresBrowserKeys, PostgresBrowserTabStore


logger = logging.getLogger(__name__)


@contextmanager
def _background_scope(workspace_id, *, schedule):
    with SessionLocal() as db, open_read_scope(db, workspace_id, schedule=schedule):
        yield


class ApprovalExpiryRunner:
    def __init__(self, approvals: ApprovalExpiryPort):
        self.approvals = approvals

    async def __call__(self):
        await asyncio.to_thread(self.run)

    def run(self):
        with SessionLocal() as db, open_read_scope(db, ""):
            self.approvals.expire_approvals()


class ApprovalDecisionStaging:
    """Keep each special decision in the session and order of the Approval operation."""

    def __init__(self, held_work, consent, public_shares: PublicShareDecisionStaging,
                 public_approvals: PostgresPublicArtifactApprovals):
        self._held_work = held_work
        self._consent = consent
        self._public_shares = public_shares
        self._public_approvals = public_approvals

    def artifact(self, workspace: ApprovalWorkspace, approval: ApprovalRecord, actor: DecisionActor) -> None:
        db = _scope_state.get().store.db
        with db.no_autoflush:
            self._public_shares.stage_public_share_decision(
                workspace_access_snapshot(workspace), self._public_approvals.value(approval), actor,
            )

    def consent(self, workspace: ApprovalWorkspace, approval: ApprovalRecord, actor: DecisionActor) -> None:
        self._consent.stage_consent_decision(workspace, approval, actor)

    def held_work(self, workspace: ApprovalWorkspace, approval: ApprovalRecord, actor: DecisionActor) -> None:
        self._held_work.stage_held_decision(workspace, approval, actor.label)


async def run_with_async_effects(open_scope, operation, workspace_id, request):
    def commit():
        effects = []
        with open_scope(workspace_id, schedule=effects.append):
            asyncio.run(operation(request))
        return effects

    for effect in await asyncio.to_thread(commit):
        if iscoroutinefunction(effect):
            await effect()
        else:
            await asyncio.to_thread(effect)


class RoomFollowUpRunner:
    def __init__(self, completion: RoomCompletionPort, tasks: TaskProgressPort,
                 run: Callable[[Callable[[Message], Awaitable[object]], str, Message], Awaitable[None]]):
        if not iscoroutinefunction(run):
            raise TypeError("Room routing requires an async effect scheduler")
        self.completion = completion
        self.tasks = tasks
        self.run = run

    async def complete_room(self, answer: Message) -> None:
        try:
            await self.run(self.completion.route_completion, answer.network_id, answer)
        except Exception:
            logger.exception("Completion routing failed for %s", answer.id)

    async def classify_task_post(self, message: Message) -> None:
        try:
            await self.run(self.tasks.classify_post, message.network_id, message)
        except Exception:
            logger.exception("Kanban task progress hook failed for %s", message.id)


class PostAudienceRunner:
    """Tell people about a committed message in its own session, after the post's commit."""

    def __init__(self, audience: PostAudiencePort):
        self.audience = audience

    def tell(self, message: Message, *, person_notices: bool = True) -> None:
        effects = []
        try:
            with SessionLocal() as db, open_read_scope(db, message.network_id, schedule=effects.append):
                self.audience.tell(message, person_notices=person_notices)
            for effect in effects:
                effect()
        except Exception:
            # The message is committed; a lost notice must not fail the post's other effects.
            logger.exception("Could not tell people about message %s", message.id)


class WatchFollowUpRunner:
    def __init__(self, operations: WatchFollowUp):
        self.operations = operations

    def wake_watchers(self, workspace: str, item: WatchItem) -> None:
        if not item.candidate:
            return
        with SessionLocal() as db, open_watch_scope(db):
            try:
                self.operations.wake_watchers(workspace, item)
            except Exception:
                logger.exception("watches: notify_watchers failed")


def bind_read_ports():
    from app.infrastructure.postgres import access_identity, access_resources
    from app.infrastructure.postgres.reactions import BackgroundReactionWorker, PostgresReactions, PostgresReactionWakeFacts
    from app.services import access_model, bot_reactions, cloud_agent, virtual_rooms

    bind_access_reads(access_resources)
    access_model.bind_access_resource_reads(access_resources)
    bind_workspace_access_reads(
        signed_role=access_identity.resolve_user_role,
        email_role=access_identity._role_for_email,
        machine_token=access_identity.resolve_machine_token,
        workspace_gate=access_identity.verify_workspace_access,
        signed_person=access_identity.resolve_current_user,
        profile_hydration=access_identity.get_or_create_user,
        profile_insert=access_identity._insert_user_or_get_winner,
        workspace_lookup=access_identity.resolve_workspace,
        workspace_filter_query=access_identity.workspace_filter,
    )

    async def invoke_hosted(workspace_id, event):
        await cloud_agent.invoke_cloud_agents(workspace_id, event)

    def schedule_parent_post(effect):
        if iscoroutinefunction(effect):
            cloud_agent._followup_executor.submit(lambda: asyncio.run(effect()))
        else:
            schedule_effects(effect)

    from app.infrastructure.bot_post_runtime import HostedBotPostRuntime, LegacyBotContact
    from app.infrastructure.postgres.bot_tools import PostgresBotPostingFacts, PostgresBotRoomReads, PostgresBotToolIdentityFacts

    work = PostgresUnitOfWork(schedule_effects)
    messages = PostgresMessages(work)
    rooms, room_access = PostgresRooms(), PostgresRoomAccess()
    agents, access = PostgresAgents(), PostgresAccess()
    bot_reactions.bind_reaction_reads(PostgresReactionWakeFacts(), messages, agents, access, open_read_scope)
    reactions = PostgresReactions()
    bind_reactions(Reactions(work, reactions, messages, rooms, access, BackgroundReactionWorker(bot_reactions.wake)),
                   open_read_scope)
    bind_bot_tool_access(BotToolAccess(work, PostgresBotToolIdentityFacts()), open_read_scope)
    file_records, file_content, file_access = PostgresFileRecords(), StoredFileContent(), PostgresFileAccess()
    max_file_size = lambda: config.MAX_FILE_SIZE  # noqa: E731
    file_reads = FileReads(file_records, file_content, file_access, max_file_size)
    bind_bot_posts(BotPosts(work, PostgresBotPostingFacts(), LegacyBotContact(), HostedBotPostRuntime(),
                           file_reads, lambda: int(time.time() * 1000), rooms, messages), open_read_scope)
    knowledge = KnowledgeReads(PostgresKnowledgeEntries(), PostgresKnowledgeAccess())
    bind_knowledge(knowledge, open_read_scope)
    file_changes = FileChanges(work, PostgresFiles())
    public_links = PostgresPublicLinks()
    public_link_staging = StagePublicLinks(public_links)
    bind_knowledge_writes(
        KnowledgeWrites(work, PostgresKnowledgeEntryWrites(), PostgresKnowledgeFolders(), PostgresKnowledgeWriteAccess(),
                        public_link_staging, PostgresKnowledgeChangeRecorder(EntryChanges(work, PostgresEntries()))),
        open_knowledge_write_scope,
    )
    file_writes = FileWrites(work, file_records, file_content, file_access, PostgresFileLinks(public_link_staging),
                             PostgresFilePlacement(), AssistantNoteUploads(), UrlFileDownloads(),
                             PostgresFileEvents(file_changes), max_file_size, file_reads.bot_reader)
    bind_files(file_reads, file_writes, open_read_scope, follow_room_folder)
    bind_file_publications(FilePublications(work, file_records, file_content, file_access, PostgresPublicationRooms(),
                                            PostgresPreviewTickets(), split_url, rooms, PostgresAccess()))
    issues, issue_signals = PostgresIssues(), PostgresIssueSignals()
    issue_attachments = PostgresIssueAttachmentsWithKnowledge(file_records, file_access, knowledge)
    issue_bridges = PostgresIssueBridges()
    browser_changes = BrowserChanges(work, PostgresBrowserTabs())
    bind_owned_change_recording(file_changes, browser_changes, open_read_scope)
    bind_browser_lifecycle(BrowserLifecycle(work, PostgresBrowserTabStore(), ManagedBrowser(), PostgresBrowserKeys(),
                                            browser_changes), open_read_scope)
    lifecycle = PostgresAgentLifecycle()
    bind_agent_lifecycle(AgentLifecycle(work, lifecycle, rooms), open_read_scope)
    from app.boundary import hosted_runs as hosted_run_entries
    from app.business.hosted_runs import HostedRuns
    from app.business.use_cases.run_hosted import RunHosted
    from app.infrastructure.agent_runtimes.hosted_runners import CloudErrors, CloudRunners
    from app.infrastructure.postgres.hosted_runs import PostgresHostedConfigs, PostgresHostedPresence, PostgresRunRecords

    from app.services import cloud_agent as hosted_runtime

    def snapshot_glance_target(cfg):
        from app.services.changbot_agent import CHANGBOT_PROVIDER, _pixelbot_target

        if cfg.provider == CHANGBOT_PROVIDER:
            return _pixelbot_target(cfg.runtime.api_key)
        return None

    async def read_glance_capabilities(target):
        from app.services.hermes_agent import capabilities

        return await capabilities(target)

    hosted_configs = PostgresHostedConfigs()
    glance_bots = PostgresGlanceBots(hosted_configs, snapshot_glance_target, read_glance_capabilities)
    bind_glance(
        Glance(PostgresGlanceSettings(), glance_bots, HttpGlanceModel(), RedisGlanceCards(),
               PostgresGlanceHistory(), access, work, PostgresGlanceWork(),
               enabled=lambda: bool(config.GLANCE_LLM_API_KEY), clock=time.time),
        open_read_scope,
    )
    runners, presence, run_records = CloudRunners(), PostgresHostedPresence(), PostgresRunRecords()
    run_hosted = RunHosted(work, hosted_configs, runners, presence, run_records, CloudErrors(), lifecycle)
    hosted_runs = HostedRuns(hosted_configs, runners, presence, run_records, hosted_runtime._submit_resume)
    hosted_run_entries.bind_hosted_runs(hosted_runs)
    hosted_runtime.bind_hosted_runs(run_hosted, hosted_runs, open_read_scope)
    bind_agent_stream(AgentStreamGate(lifecycle))
    from app.infrastructure.postgres.rooms import PostgresRoomDirectory, PostgresRoomIcons

    room_lifecycle = RoomLifecycle(work, rooms, room_access, room_access, room_access, agents, access,
                                   icons=PostgresRoomIcons(),
                                   notifications=NotificationStager(PostgresNotifications(),
                                                                    PostgresNotificationDelivery()))
    bind_room_lifecycle(room_lifecycle, open_read_scope)
    routines = PostgresRoutines()
    bind_routines(RoutineOperations(work, routines, PostgresAgents(), rooms,
                                    RoutineContextPreparation()), open_routine_scope,
                  RoutineRequestOperations(PostgresWorkspaceRequestAccess()))
    commands = PostgresAgentCommands(work)
    network_events.bind_network_events(
        WorkspaceEvents(work, PostgresNetworkEvents(), commands, PostgresPresence()),
        RoomAgentWork(work, commands, PostgresStopHistory()),
        open_read_scope,
    )
    assistant_notes = PostgresAssistantNotes(work)
    bind_assistant_notes(
        AssistantNoteOperations(
            work, assistant_notes, messages, rooms, agents, access, AssistantNoteDelivery(invoke_hosted),
        ),
        open_read_scope,
    )
    conversation_reads = ConversationReads(work, messages, PostgresInbox(work), assistant_notes)
    bind_conversation_reads(conversation_reads, open_read_scope)
    bind_direct_chats(DirectChats(work, PostgresConversationTotals(), messages, PostgresDirectPreferences(work)),
                      open_read_scope)
    bind_agent_hub(AgentHub(rooms, PostgresHubFacts(), PostgresAccess(), conversation_reads,
                           lambda: int(time.time() * 1000)), open_read_scope)
    bind_room_list(RoomList(PostgresAccess(), messages, unread_cutoff_ms, directory=PostgresRoomDirectory(),
                            agents=agents), open_read_scope)
    bind_bot_room_reads(BotRoomReads(work, PostgresBotRoomReads(), conversation_reads), open_read_scope)
    approvals, notifications = PostgresApprovals(), PostgresNotifications()
    notification_staging = NotificationStager(notifications, PostgresNotificationDelivery())
    context = PostgresDirectMessageContext(approvals, notification_staging)
    audience = PostAudienceRunner(PostAudience(
        work, PostgresPostAudienceFacts(), notification_staging, PostgresDmNotices(), RoomPushDevices(),
        lambda: datetime.now(timezone.utc), rooms, access,
    ))
    bind_post_audience(audience)
    http = DirectPostEffects(audience, publish_event_snapshot)
    hosted = DirectPostEffects(audience, partial(publish_event_snapshot, invalidate=False))
    direct = DirectMessages(work, messages, context, context, context, agents)
    bind_direct_messages(
        direct,
        partial(open_read_scope, direct_effects=http),
        partial(open_read_scope, direct_effects=hosted),
    )
    async def stage_assistant_dm(message, item):
        from openagents.core.onm_events import Event

        from app.models import Workspace
        from app.services import message_staging

        store = _scope_state.get().store
        workspace = store.db.get(Workspace, store.workspace_id)
        event = Event(id=message.id, network=message.network_id, type=message.type, source=message.source,
                      target=message.target, timestamp=message.timestamp, payload=message.payload,
                      metadata=message.metadata, visibility=message.visibility)
        result = await message_staging.stage_message(event, workspace, store.db, token=workspace.password_hash, item=item)
        saved = Message(result.id, result.network, result.type, result.source, result.target, result.timestamp,
                        result.payload, result.metadata, result.visibility)
        return AppendedMessage(saved, ())

    bind_assistant_answers(
        AssistantAnswers(work, assistant_notes, messages, context, file_reads, stage_assistant_dm,
                         lambda: virtual_rooms.now_ms()),
        open_read_scope,
    )
    cloud_agent.bind_assistant_reply(post_assistant_reply)
    cloud_agent.bind_direct_reply(post_hosted_direct_reply)
    cloud_agent.bind_post_audience(tell_about_posted)
    delivery = RoomDelivery(invoke_hosted, hosted_configs)
    run_routing = partial(run_with_async_effects, _background_scope)
    bind_sharing_reads(open_room_request_scope, open_sharing_projections)
    bind_service_agreements(ServiceAgreements(work, PostgresServiceAgreements()), open_read_scope)

    def completion_access(room, agent, requester):
        store = _scope_state.get().store
        return room_request_access(store.db, store.workspace_id, room, agent, requester)

    completion = RoomCompletion(work, PostgresRoomCompletion(messages, completion_access), room_completion, delivery)
    tasks = PostgresTaskProgress(work)
    follow_ups = RoomFollowUpRunner(completion, TaskProgress(work, tasks, tasks), run_routing)
    bind_room_follow_ups(follow_ups)
    from app.services.room_routing import bind_routing_adapter

    recipient_model = RoomRecipientProvider()

    def current_room_scope():
        store = _scope_state.get().store
        return store.db, store.workspace_id

    def deferred_model_scope(channel, db, workspace_id):
        facts = PostgresRoomRecipientFacts(lambda: (db, workspace_id))
        return StoredRoutingRoom.from_channel(channel), RoomRecipientSelection(facts, recipient_model)

    bind_routing_adapter(deferred_model_scope)
    recipient_selection = RoomRecipientSelection(PostgresRoomRecipientFacts(current_room_scope), recipient_model)
    room = PostgresRoomPosting(follow_ups, approvals, notification_staging, messages, audience)
    posts = RoomMessages(work, messages, RoomPostRules(room, recipient_selection, rooms, agents, access), room, room, rooms)
    workspace_access = PostgresWorkspaceAccess()
    approval_access = PostgresApprovalAccess()
    sharing_messages = PostgresSharingMessages(posts, direct, open_room_post_scope, schedule_parent_post)
    sharing_credentials = PostgresSharedEventAccess()
    public_approvals = PostgresPublicArtifactApprovals(approvals)
    public_shares = PublicShareOperations(
        PostgresPublicShareWork(schedule_effects), PostgresPublicArtifacts(knowledge), public_links,
        StoredPublicCopies(knowledge),
        public_approvals, StoredPublicShareArchive(), WorkspacePublicShareAddress(),
        sharing_messages, sharing_credentials, notification_staging, rooms,
    )
    bind_public_shares(public_shares, open_read_scope)
    held_work = HeldWork(PostgresHeldReleaseFacts(), sharing_messages, PostgresHeldTasks(), approvals, sharing_credentials,
                         rooms, agents, room_requests)
    consent = AgentConsent(work, PostgresConsentAccess(), PostgresConsentRequests(), PostgresConsentGrants(),
                           sharing_messages, notification_staging, sharing_credentials, rooms, agents, access,
                           room_requests)
    bind_agent_consent(consent, open_read_scope)
    bind_agent_sharing(AgentSharing(work, PostgresSharingMemberships(), PostgresSharingGrants(), PostgresSharingInvites(),
                                   notification_staging, rooms, agents, access), open_read_scope)
    approval_subjects = PostgresApprovalSubjects()
    approval_messages = PostgresApprovalMessages(posts, open_room_post_scope, schedule_parent_post)
    approval_operations = ApprovalOperations(
        work, approvals, PostgresApprovalPolicies(), approval_access, ModelApprovalApplicability(),
        approval_subjects, approvals, approval_messages,
        notification_staging, ApprovalDecisionStaging(held_work, consent, public_shares, public_approvals),
        config.APPROVAL_TTL_HOURS,
        workspace_access=workspace_access,
    )
    bind_approvals(approval_operations, open_read_scope)
    bind_notifications(notification_operations(work, notifications, approvals, workspace_access, notification_staging),
                       open_read_scope)
    withdrawals, now_ms = MessageWithdrawals(work, messages, publish_recall), lambda: int(time.time() * 1000)
    bind_message_recall(
        MessageRecall(work, messages, rooms, access, PostgresRecallFacts(), withdrawals, now_ms),
        DeleteBotMessage(work, messages, rooms, agents, access, withdrawals,
                         ApprovalWithdrawals(approvals, approvals, approval_subjects, approval_access, approval_messages),
                         now_ms),
        open_read_scope,
    )
    issue_approvals = IssueApprovalRecords(approvals, approvals, approval_access)
    scheduled_messages = PostgresScheduledMessages(posts, open_room_post_scope, schedule_parent_post)
    timers = TimerOperations(work, PostgresTimers(), scheduled_messages)
    bind_timers(timers)
    watch_store = PostgresWatches()
    watches = WatchOperations(watch_store, watch_store, PostgresWatchAccess(), PostgresWatchSubjects(),
                              PostgresWatchMessages(posts, open_room_post_scope, schedule_parent_post),
                              WatchWakeDelivery(invoke_hosted), rooms, agents, access)
    bind_watches(watches, WatchFollowUpRunner(watches), open_watch_scope)
    bind_due_jobs(DueJobs(PostgresDuePassWork(), timers, RoutineScheduling(work, routines, scheduled_messages),
                          watches, ApprovalExpiryRunner(approval_operations)))
    bind_room_messages(posts, open_room_post_scope)
    def _bot_answer_check(key):
        # Redeem runs in the request's worker thread, with no event loop of its own.
        from app.services.changbot_agent import probe_ops
        return asyncio.run(probe_ops(key))

    bind_bot_routines(
        lambda db: BotRoutineOperations(PostgresBotRoutineStore(db), PostgresBotWorkspace(db),
                                        PostgresBotReportPoster(db, posts, open_room_post_scope, work, direct,
                                                                        partial(open_read_scope, direct_effects=http)),
                                        answer_check=_bot_answer_check, door=HttpBotSourceDoor()),
        lambda db, workspace, email: PostgresBotWorkspace(db).role(workspace, email),
    )
    choice_facts = PostgresRoutingChoiceFacts()
    bind_routing_choice(
        RoutingChoice(work, choice_facts, room_requests, room, posts, RoutingChoiceDelivery(cloud_agent, audience),
                      rooms, agents, messages, access),
        partial(open_routing_choice_scope, open_room_post_scope), schedule_parent_post,
    )
    bind_message_staging(posts, direct, open_read_scope, schedule_parent_post)
    from app.boundary.guest_links import bind_guest_link_operations, bind_guest_relocation
    from app.boundary.guest_posting import bind_guest_posting
    from app.boundary.guest_requests import bind_guest_requests
    from app.business.guest_links import GuestLinkSettings
    from app.business.guest_posting import GuestPosting
    from app.business.guest_relocation import GuestConversationMoves
    from app.business.guest_requests import GuestRequestDecisions
    from app.infrastructure.postgres.guest_links import (
        GuestInvitationEmail, PostgresGuestBudgets, PostgresGuestLinkDetails, PostgresGuestLinks,
        PostgresGuestLinkSettingsStore, PostgresGuestRequests,
    )
    from app.infrastructure.postgres.guest_relocations import PostgresGuestRelocationHistory, PostgresGuestRelocations

    guest_links = PostgresGuestLinks()
    guest_requests = PostgresGuestRequests()
    guest_posting = GuestPosting(work, guest_links, PostgresGuestBudgets(), guest_requests, messages,
                                 posts, rooms, agents)
    bind_guest_posting(
        guest_posting,
        open_read_scope,
        partial(open_room_post_scope, parent_owns_commit=True, schedule=schedule_parent_post),
    )
    from app.services.guest_links import _now as guest_link_now
    from app.services.guest_links import channel_agents, pinned_for_share, send_invites

    bind_guest_link_operations(
        guest_posting, guest_links, PostgresGuestLinkDetails(channel_agents, pinned_for_share),
        GuestLinkSettings(PostgresGuestLinkSettingsStore(), GuestInvitationEmail(send_invites), work, guest_link_now),
        open_read_scope,
    )
    bind_guest_requests(GuestRequestDecisions(work, guest_requests, guest_link_now), open_read_scope)
    move_history = PostgresGuestRelocationHistory(messages)
    bind_guest_relocation(
        GuestConversationMoves(work, PostgresGuestRelocations(), move_history.append_history,
                               PostgresAgentCommands(work, publish=True)),
        open_read_scope,
    )
    issue_access =PostgresIssueDiscussionFacts(file_access, knowledge)
    discussion = IssueDiscussions(PostgresIssueDiscussionWork(schedule_effects), issues,
                                  PostgresIssueDiscussion(knowledge), issue_access,
                                  issue_attachments, issue_signals, issue_approvals,
                                  PostgresIssueWorkRooms(room_lifecycle, posts, open_room_post_scope, schedule_parent_post),
                                  rooms, agents, messages, access)
    issue_operations = IssueOperations(work, issues, PostgresIssueBoards(), issue_signals,
                                       issue_attachments, rooms, issue_bridges, access, issue_approvals,
                                       notification_staging, agents)
    bind_issues(issue_operations, discussion, open_read_scope)
    from app.boundary.tasks import bind_task_assignment
    from app.business.task_assignment import TaskAssignment
    from app.infrastructure.postgres.room_kickoffs import PostgresRequestRooms, PostgresTaskRooms
    from app.infrastructure.postgres.task_assignment import (
        PostgresTaskCards, PostgresTaskIssueWork, PostgresWorkflows,
    )

    bind_starter_access(StarterAccess(
        PostgresStarterFacts(), agents, access, work=work, rooms=rooms,
        request_rooms=PostgresRequestRooms(room_lifecycle, posts, open_room_post_scope, schedule_parent_post),
    ), open_read_scope)
    bind_task_assignment(TaskAssignment(
        work, PostgresTaskCards(), agents, rooms,
        PostgresTaskRooms(room_lifecycle, posts, open_room_post_scope, schedule_parent_post),
        PostgresTaskIssueWork(issue_operations, discussion), PostgresWorkflows(),
    ), open_read_scope)

    def append_history(db, message):
        with open_read_scope(db, message.network_id):
            messages.append_history(message)

    bind_message_writes(stage_produced_message, append_history)

    from app.boundary.bridges import bind_bridges
    from app.business.bridges import Bridges
    from app.infrastructure.postgres.bridges import (
        BridgePlatformClients, IngestBridgeEffects, PostgresBindings, PostgresBridgePosts, PostgresBridgeRooms,
        PostgresBridgeWork,
    )
    from app.services import integrations as legacy_integrations, workflow

    bridges = Bridges(
        PostgresBindings(), PostgresBridgeRooms(), PostgresBridgePosts(),
        IngestBridgeEffects(lambda wid, event: cloud_agent.invoke_cloud_agents(wid, event),
                            lambda wid, event: workflow.advance_workflow(wid, event)),
        BridgePlatformClients(), PostgresBridgeWork(), work, agents,
    )
    bind_bridges(bridges)
    legacy_integrations.bind_bridge_entries(bridges.receive, bridges.relay)
    deferred = PostgresDeferredRouting(work, messages, approvals, notification_staging)
    bind_deferred_routing(RouteDeferred(work, deferred, deferred, delivery), run_routing)
    cloud_agent.bind_room_reply(post_hosted_room_reply, route_room_completion, classify_task_post)
    bind_builder_progress(BuilderProgressForwarding(HttpBuilderProgress()))
    bind_builder_rooms(rooms, open_read_scope)
    bind_acting_people(PostgresActingPeople())
