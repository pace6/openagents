"""Files record adapter cases separated from HTTP scenarios."""

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.business.file_publications import PROJECT_TYPE
from app.business.files import EARLIER_ATTACHMENTS_MS, AgentReader, MachineReader, PersonReader, RequestCredential, RightFact
from app.business.owned_changes import FileChange, FileChangeKind, FileChanges
from app.business.public_shares import StagePublicLinks
from app.infrastructure.postgres.conversations import PostgresUnitOfWork, open_read_scope
from app.infrastructure.postgres.file_bridges import PostgresFileLinks
from app.infrastructure.postgres.files import (
    PostgresFileAccess, PostgresFileEvents, PostgresFilePlacement, PostgresFileRecords, PostgresPreviewTickets,
    PostgresPublicationRooms,
)
from app.infrastructure.postgres.owned_changes import PostgresFiles
from app.infrastructure.postgres.public_shares import PostgresPublicLinks
from app.models import Channel, ChannelHumanMember, EventRecord, FileRecord, Node, PublicShare, User, Workspace, WorkspaceMembership
from app.services.message_attachments import _earlier
from app.services.access_model import create_grant
from app.services.chat_files import day
from tests.files_helpers import public_link
from tests.postgres_helpers import pg  # noqa: F401


def test_upload_event_joins_the_parents_commit(db):
    """FileEvents.stage leaves the upload event pending with the parent file row."""
    workspace = Workspace(name="Upload receipt", password_hash="valid-token")
    db.add(workspace)
    db.commit()
    workspace_id = workspace.id
    event = FileChange(type=FileChangeKind.UPLOADED, source="human:user", payload={
        "file_id": "report", "filename": "report.md", "content_type": "text/markdown", "size": 4,
    })
    events = PostgresFileEvents(FileChanges(PostgresUnitOfWork(None), PostgresFiles()))
    with open_read_scope(db, workspace_id):
        db.add(FileRecord(id="report", workspace_id=workspace_id, filename="report.md", storage_key="report",
                          size=4, uploaded_by="human:user", content_type="text/markdown"))
        assert events.stage(RequestCredential("valid-token", None), event)
        with Session(db.get_bind()) as other:
            assert other.get(FileRecord, "report") is None and other.get(EventRecord, event.id) is None
        db.commit()
    with Session(db.get_bind()) as other:
        assert other.get(FileRecord, "report").status == "active"
        saved = other.get(EventRecord, event.id)
        assert (saved.type, saved.source, saved.target, saved.payload) == (
            "workspace.file.uploaded", "human:user", "core", event.payload,
        )


def test_a_refused_upload_event_rolls_back_the_parents_file(db):
    """FileEvents.stage propagates a refused event INSERT to the parent transaction."""
    workspace = Workspace(name="Upload rollback", password_hash="valid-token")
    db.add(workspace)
    db.commit()
    workspace_id = workspace.id
    db.add(EventRecord(id="receipt", network_id=workspace_id, type="workspace.file.uploaded",
                       source="human:user", target="core", timestamp=1, payload={}))
    db.commit()
    event = FileChange(id="receipt", type=FileChangeKind.UPLOADED, source="human:user", payload={
        "file_id": "second", "filename": "second.md", "content_type": "text/markdown", "size": 6,
    })
    with open_read_scope(db, workspace_id):
        db.add(FileRecord(id="second", workspace_id=workspace_id, filename="second.md", storage_key="second",
                          size=6, uploaded_by="human:user", content_type="text/markdown"))
        events = PostgresFileEvents(FileChanges(PostgresUnitOfWork(None), PostgresFiles()))
        with pytest.raises(IntegrityError):
            events.stage(RequestCredential("valid-token", None), event)
        db.rollback()
    with Session(db.get_bind()) as other:
        assert other.get(FileRecord, "second") is None
        assert other.get(EventRecord, "receipt").payload == {}


def test_file_event_stage_refuses_a_stale_shared_credential(db):
    """FileEvents.stage refuses the legacy deletion receipt when its credential is stale."""
    workspace = Workspace(name="Stale receipt", password_hash="valid-token")
    db.add(workspace)
    db.commit()
    event = FileChange(type=FileChangeKind.DELETED, source="human:user",
                       payload={"file_id": "report", "filename": "report.md"})
    with open_read_scope(db, workspace.id):
        events = PostgresFileEvents(FileChanges(PostgresUnitOfWork(None), PostgresFiles()))
        assert not events.stage(RequestCredential("stale-test-token", None), event)
        db.commit()
    with Session(db.get_bind()) as other:
        assert other.get(EventRecord, event.id) is None


def test_file_links_revoke_stages_a_revocation_for_the_deleted_file(db, move_records):
    """FileLinks.revoke saves only the named file's revocation with the parent commit."""
    share = public_link(db, {"id": move_records}, "mine")
    with open_read_scope(db, move_records):
        PostgresFileLinks(StagePublicLinks(PostgresPublicLinks())).revoke(["mine"])
        with Session(db.get_bind()) as other:
            assert other.get(PublicShare, share).revoked_at is None
        db.commit()
    with Session(db.get_bind()) as other:
        assert other.get(PublicShare, share).revoked_at is not None


@pytest.fixture
def move_records(db):
    workspace = Workspace(name="Files move")
    db.add(workspace)
    db.flush()
    for id_, name in (("mine", "Inbox/a.pdf"), ("taken", "Inbox/b.pdf")):
        db.add(FileRecord(id=id_, workspace_id=workspace.id, filename=name, size=3,
                          content_type="application/pdf", storage_key=id_, uploaded_by="human:mia@issue.test"))
    db.commit()
    return workspace.id


def test_active_names_includes_a_file_that_already_occupies_the_move_destination(db, move_records):
    """Files.active_names exposes the existing destination even inside a folder."""
    with open_read_scope(db, move_records):
        assert "Inbox/b.pdf" in PostgresFileRecords().active_names()


@pytest.mark.parametrize("folder, stored_name", [("inbox", "Inbox"), ("Nowhere", None)])
def test_folder_named_distinguishes_a_casefolded_match_from_a_missing_folder(db, move_records, folder, stored_name):
    """Files.folder_named finds a conflicting folder case-insensitively and reports an absent one."""
    with open_read_scope(db, move_records):
        assert PostgresFileRecords().folder_named(folder) == stored_name


def test_by_id_does_not_resolve_an_unknown_move_target(db, move_records):
    """Files.by_id reports a missing ID when other files exist."""
    with open_read_scope(db, move_records):
        assert PostgresFileRecords().by_id("no-such-id") is None


def test_at_path_returns_one_of_the_active_records_of_an_ambiguous_bot_path(db, pg, move_records):
    """Files.at_path returns one active record when a path's name has two matches."""
    for id_, key in (("first", "Revenue up 12%."), ("second", "Second copy.")):
        db.add(FileRecord(id=id_, workspace_id=move_records, filename="Reports/q3.md", size=len(key),
                          content_type="text/markdown", storage_key=key, uploaded_by="human:someone@pace6.tech"))
    db.commit()
    with Session(pg) as reader, open_read_scope(reader, move_records):
        assert PostgresFileRecords().at_path("Reports/q3.md").storage_key in {"Revenue up 12%.", "Second copy."}


def test_active_does_not_return_another_file_for_an_unknown_attachment_id(db, move_records):
    """Files.active finds no row for the absent attachment ID."""
    with open_read_scope(db, move_records):
        assert PostgresFileRecords().active("00000000-0000-0000-0000-000000000000") is None


def test_file_access_readable_keeps_hidden_room_video_private(db):
    """FileAccess.readable inherits the room restriction for a file with default visibility."""
    workspace = Workspace(name="Private video")
    owner, member = [User(email=f"{name}@acme.test") for name in ("adam", "mia")]
    db.add_all([workspace, owner, member])
    db.flush()
    for user in (owner, member):
        db.add(WorkspaceMembership(workspace_id=workspace.id, user_id=user.id, role="member"))
    db.add(Channel(workspace_id=workspace.id, name="hidden", visibility="private", created_by=f"human:{owner.email}"))
    video = FileRecord(id="hidden-video", workspace_id=workspace.id, filename="internal.mp4", size=3,
                       storage_key="hidden-video", content_type="video/mp4", channel_name="hidden",
                       visibility=None, uploaded_by=f"human:{owner.email}")
    db.add(video)
    db.flush()
    with open_read_scope(db, workspace.id):
        access = PostgresFileAccess()
        assert access.readable(PersonReader(owner.email, "member"), video)
        assert not access.readable(PersonReader(member.email, "member"), video)


def test_file_access_connection_resolves_the_node_but_not_the_workspace_token(db):
    """FileAccess.connection reports the node ID for a poster's verified credential."""
    workspace = Workspace(name="Poster credentials", password_hash="shared-token")
    db.add(workspace)
    db.flush()
    node = Node(workspace_id=workspace.id, node_key="one", token="fixture-device")
    db.add(node)
    db.flush()
    with open_read_scope(db, workspace.id):
        access = PostgresFileAccess()
        assert access.connection(node.token) == node.id
        assert access.connection(workspace.password_hash) is None


def test_file_access_user_id_is_the_same_across_workspaces(db):
    """FileAccess.user_id resolves the signed person's account independently of the Workspace."""
    person = User(email="mia@acme.test")
    db.add_all([User(email="vic@acme.test"), person])
    workspaces = [Workspace(name=name) for name in ("First", "Other")]
    db.add_all(workspaces)
    db.flush()
    for workspace in workspaces:
        with open_read_scope(db, workspace.id):
            assert PostgresFileAccess().user_id(person.email) == person.id


def test_file_access_person_reports_the_new_viewer_membership(db):
    """FileAccess.person supplies the owner fact used before a bot's Files write."""
    workspace = Workspace(name="Bot owner")
    owner = User(email="founder@pace6.tech")
    db.add_all([workspace, owner])
    db.flush()
    with open_read_scope(db, workspace.id):
        access = PostgresFileAccess()
        assert access.person(owner.email).role is None
        db.add(WorkspaceMembership(workspace_id=workspace.id, user_id=owner.id, role="viewer"))
        db.flush()
        assert access.person(owner.email).role == "viewer"


def test_file_access_right_does_not_let_a_bot_act_on_a_read_grant(db, move_records):
    """FileAccess.right permits the bot to read a private file with its explicit read grant."""
    record = db.get(FileRecord, "mine")
    record.visibility = "private"
    create_grant(db, move_records, resource_kind="file", resource_id=record.id, grantee_kind="agent",
                 grantee_id="grok", rights=["read"], granted_by="founder@pace6.tech")
    db.flush()
    with open_read_scope(db, move_records):
        rights = PostgresFileAccess()
        bot = AgentReader("grok", "founder@pace6.tech")
        assert rights.right(bot, record, "read") == RightFact(True, False)
        assert rights.right(bot, record, "act") == RightFact(False, False)


def test_file_access_room_audience_distinguishes_public_and_private_readers(db, move_records):
    """FileAccess.room_audience returns the private room's owner and added reader."""
    owner, teammate = "founder@pace6.tech", "teammate@pace6.tech"
    public = Channel(workspace_id=move_records, name="general", visibility="public")
    private = Channel(workspace_id=move_records, name="team", visibility="private", owner_email=owner)
    db.add_all([public, private])
    db.flush()
    db.add(ChannelHumanMember(channel_id=private.id, user_email=teammate))
    db.flush()
    with open_read_scope(db, move_records):
        access = PostgresFileAccess()
        assert access.room_audience(public).public
        audience = access.room_audience(private)
        assert not audience.public and {reader.email for reader in audience.readers} == {owner, teammate}


def test_file_placement_folder_defaults_bare_bot_uploads_to_the_owners_day(db, move_records):
    """FilePlacement.folder uses the owner's daily folder when a wake supplies no named room."""
    with open_read_scope(db, move_records):
        folder = PostgresFilePlacement().folder(AgentReader("grok", "founder@pace6.tech"), "general", None)
        assert folder == f"people/founder@pace6.tech/{day()}"


def test_make_public_does_not_commit_an_issues_private_attachment(db, pg, move_records):
    """Files.make_public stays in the issue's session so a parent rollback keeps the file private."""
    file = db.get(FileRecord, "mine")
    file.visibility = "private"
    db.commit()
    with open_read_scope(db, move_records):
        PostgresFileRecords().make_public(file)
        db.flush()
        assert file.visibility == "public"
        with Session(pg) as reader:
            assert reader.get(FileRecord, "mine").visibility == "private"
        db.rollback()
    with Session(pg) as reader:
        assert reader.get(FileRecord, "mine").visibility == "private"


def test_save_leaves_a_project_replacement_pending_until_the_caller_finishes(db, pg, move_records):
    """Files.save stages the updated bundle reference without committing it."""
    file = db.get(FileRecord, "mine")
    file.filename, file.content_type = "Dashboard.webproject.zip", PROJECT_TYPE
    db.commit()
    with open_read_scope(db, move_records):
        file.filename, file.storage_key = "Next.webproject.zip", "new-bundle"
        PostgresFileRecords().save(file)
        db.flush()
        with Session(pg) as reader:
            assert reader.get(FileRecord, "mine").storage_key == "mine"
        db.rollback()
    with Session(pg) as reader:
        (observed,) = reader.scalars(select(FileRecord).where(FileRecord.id == "mine"))
        assert (observed.filename, observed.storage_key) == ("Dashboard.webproject.zip", "mine")


@pytest.mark.parametrize("gap_ms, asking_agent, takes_photo", [
    (60_000, "agent-alpha", True),
    (60 * 60 * 1000, "agent-alpha", False),
    (60_000, "agent-beta", False),
    (15 * 60 * 1000, "agent-alpha", True),
    (15 * 60 * 1000 + 1, "agent-alpha", False),
], ids=["recent", "too-old", "other-sender", "at-cutoff", "before-cutoff"])
def test_earlier_attachment_query_reads_only_the_recent_photo_of_the_sender(db, gap_ms, asking_agent, takes_photo):
    """EventStore.read_messages selects the sender's earlier attachment in the room and time window."""
    workspace = Workspace(name="Photo in a room")
    db.add(workspace)
    db.flush()
    now = 1_700_000_000_000
    target = "channel/photos"
    attachment = {"fileId": "photo", "filename": "lunch.jpg", "contentType": "image/jpeg"}
    db.add(EventRecord(id="photo-1", network_id=workspace.id, type="workspace.message.posted",
                       source="openagents:agent-alpha", target=target, timestamp=now - gap_ms,
                       payload={"attachments": [attachment]}, metadata_={}))
    db.commit()
    ask = {"id": "ask-1", "source": f"openagents:{asking_agent}", "target": target, "timestamp": now}

    earlier = _earlier(db, workspace.id, ask)

    assert list(earlier(EARLIER_ATTACHMENTS_MS)) == ([[attachment]] if takes_photo else [])


def test_file_access_participant_refuses_unknown_agent_and_an_unqualified_person(db, move_records):
    """FileAccess.participant resolves the human address and rejects both original invalid senders."""
    with open_read_scope(db, move_records):
        access = PostgresFileAccess()
        assert access.participant("human:mia@issue.test").email == "mia@issue.test"
        assert access.participant("human:user") is None
        assert access.participant("openagents:nobody") is None


def test_under_does_not_apply_the_flat_list_page_size(db):
    """Files.under retrieves all 60 original folder rows for browse to count."""
    workspace = Workspace(name="Files browse")
    db.add(workspace)
    db.flush()
    db.add_all(FileRecord(id=f"file-{i:03d}", workspace_id=workspace.id, filename=f"bulk/file-{i:03d}.txt",
                          size=10, content_type="text/plain", storage_key=f"obj-{i}", uploaded_by="human:user")
               for i in range(60))
    db.commit()

    with open_read_scope(db, workspace.id):
        assert len(PostgresFileRecords().under(MachineReader(), "bulk")) == 60


def test_replace_content_commits_a_new_key_even_when_the_size_is_unchanged(db, pg, move_records):
    """Files.replace_content gives a same-size edit a new committed storage key."""
    with open_read_scope(db, move_records):
        size = 1048576
        db.get(FileRecord, "mine").size = size
        db.flush()
        records = PostgresFileRecords()
        file = records.by_id("mine")
        assert records.replace_content(file, "mine", "revision", size)
        db.commit()
    with Session(pg) as reader:
        observed = reader.get(FileRecord, "mine")
        assert (observed.storage_key, observed.size) == ("revision", size)


def test_remove_purges_the_selected_folder_rows_from_storage(db, pg):
    """Files.remove deletes the purged row after its caller commits."""
    workspace = Workspace(name="Files purge")
    db.add(workspace)
    db.flush()
    workspace_id = workspace.id
    rows = [
        FileRecord(id=id_, workspace_id=workspace_id, filename=name, size=size,
                   content_type=kind, storage_key=id_, uploaded_by="human:user", status=status)
        for id_, name, size, kind, status in (
            ("report", "docs/report.pdf", 300, "application/pdf", "deleted"),
            ("notes", "docs/notes.md", 40, "text/markdown", "deleted"),
            ("data", "docs/deep/data.csv", 120, "text/csv", "deleted"),
            ("shot", "media/shot.png", 900, "image/png", "active"),
            ("top", "top.txt", 10, "text/plain", "active"),
        )
    ]
    db.add_all(rows)
    db.commit()

    with open_read_scope(db, workspace_id):
        adapter = PostgresFileRecords()
        for row in rows[:3]:
            adapter.remove(row)
        db.commit()

    with Session(pg) as reader:
        names = reader.scalars(select(FileRecord.filename).where(FileRecord.workspace_id == workspace_id)
                               .order_by(FileRecord.filename)).all()
    assert names == ["media/shot.png", "top.txt"]


@pytest.mark.parametrize("agent, email, exists", [
    ("agent-alpha", "test@example.com", True),
    ("agent-alpha", "stranger@example.com", False),
    ("other-agent", "test@example.com", False),
])
def test_publication_chat_requires_a_message_between_both_addresses(db, agent, email, exists):
    """PublicationRooms.chat_has_message reads a message addressed from the other side."""
    workspace = Workspace(name="Files project DM")
    db.add(workspace)
    db.flush()
    db.add(EventRecord(id="dm-ask", network_id=workspace.id, type="workspace.message.posted",
                       source="human:test@example.com", target="openagents:agent-alpha",
                       payload={"content": "Make a page"}, timestamp=1))
    db.commit()

    with open_read_scope(db, workspace.id):
        assert PostgresPublicationRooms().chat_has_message(f"openagents:{agent}", f"human:{email}") is exists


def test_preview_ticket_readability_follows_the_projects_current_visibility(db):
    """PreviewTickets.readable checks the file's visibility when a ticket is used."""
    workspace = Workspace(name="Files project preview")
    db.add(workspace)
    db.flush()
    project = FileRecord(id="project", workspace_id=workspace.id, filename="Dashboard.webproject.zip", size=12,
                         content_type=PROJECT_TYPE, storage_key="bundle",
                         uploaded_by="human:mia@issue.test", owner="human:mia@issue.test", visibility="public")
    db.add(project)
    db.flush()
    viewer = PersonReader("vic@issue.test", "viewer")
    tickets = PostgresPreviewTickets()

    with open_read_scope(db, workspace.id):
        assert tickets.readable(workspace.id, viewer, project)
        project.visibility = "private"
        db.flush()
        assert not tickets.readable(workspace.id, viewer, project)
