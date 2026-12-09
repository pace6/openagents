from dataclasses import replace

import pytest

from app.business.access import Principal, WorkspaceCredentials
from app.business.files import AgentReader
from app.business.knowledge import ReadRight
from app.business.knowledge_writes import EntryCreation, EntryEdit, KnowledgeWrites, Refused
from tests.fakes.knowledge import entry
from tests.fakes.knowledge_writes import (
    MemoryKnowledgeEffects, MemoryKnowledgeEntryWrites, MemoryKnowledgeFolders, MemoryKnowledgeWork,
    MemoryKnowledgeWriteAccess,
)

WORKSPACE = "knowledge-workspace"
CREDENTIALS = WorkspaceCredentials(None, None)
HUMAN = Principal("human", email="writer@issue.test")
MACHINE = Principal("machine")
AGENT = Principal("agent", agent_name="agent-alpha")
BOT = AgentReader("agent-alpha", "former@issue.test")
BOT_SOURCE = "openagents:agent-alpha"


def service(*rows, paths=(), actor=MACHINE, **facts):
    entries = MemoryKnowledgeEntryWrites(rows)
    folders = MemoryKnowledgeFolders(paths)
    effects = MemoryKnowledgeEffects()
    work = MemoryKnowledgeWork(entries, folders)
    return KnowledgeWrites(work, entries, folders, MemoryKnowledgeWriteAccess(actor, **facts), effects, effects)


@pytest.mark.parametrize(("viewer", "source", "visibility", "owner", "saved_visibility"), [
    (HUMAN, BOT_SOURCE, "unknown", "human:writer@issue.test", "private"),
    (MACHINE, "human:user", "unknown", "human:user", "public"),
    (AGENT, BOT_SOURCE, None, BOT_SOURCE, "private"),
])
def test_create_attributes_source_and_owner_and_defaults_visibility(viewer, source, visibility, owner, saved_visibility):
    knowledge = service()
    written = knowledge.create_entry(WORKSPACE, viewer, CREDENTIALS,
                                     EntryCreation("Title", "Body", visibility=visibility), source)
    assert (written.entry.owner, written.entry.created_by, written.entry.visibility) == (owner, source, saved_visibility)


def test_edit_refuses_the_unknown_visibility_create_defaults():
    knowledge = service(entry("entry"))
    with pytest.raises(Refused, match="visibility must be 'private' or 'public'") as refusal:
        knowledge.edit_entry(WORKSPACE, HUMAN, CREDENTIALS, knowledge.locate_active("entry"),
                             EntryEdit(visibility="unknown"), BOT_SOURCE)
    assert refusal.value.status == 400


def test_rest_create_requires_the_exact_parent_and_permits_a_case_distinct_folder():
    knowledge = service(paths={"Root"})
    with pytest.raises(Refused, match="Knowledge folder not found") as refusal:
        knowledge.create_folder(CREDENTIALS, "root/Child")
    assert (refusal.value.status, refusal.value.plain) == (404, True)
    assert knowledge.create_folder(CREDENTIALS, "root") == "root"
    assert knowledge.work.committed_folders == {"Root", "root"}
    assert knowledge.recorder.changes == []


def test_case_only_rename_moves_trash_without_counting_it():
    live = replace(entry("live"), folder_path="Root")
    trash = replace(entry("trash", status="deleted"), folder_path="Root/Child", visibility="private")
    knowledge = service(live, trash, paths={"Root", "Root/Child"})
    result = knowledge.rename_folder(CREDENTIALS, None, "ROOT", "root", "human:user")
    assert (result.path, result.count) == ("root", 1)
    assert knowledge.work.committed_entries["trash"].folder_path == "root/Child"
    assert knowledge.work.committed_folders == {"root", "root/Child"}
    (recorded,) = knowledge.recorder.changes
    assert recorded.payload == {"path": "Root", "new_path": "root", "count": 1}


def test_same_path_rename_returns_zero_without_recording_another_change():
    knowledge = service(paths={"root", "root/Child"})
    result = knowledge.rename_folder(CREDENTIALS, None, "ROOT", "root", "human:user")
    assert (result.path, result.count) == ("root", 0)
    assert knowledge.recorder.changes == []


def test_restore_a_decision_log_does_not_apply_the_edit_rule():
    title = "Decisions for channel general"
    knowledge = service(entry("decisions", title=title, status="deleted"))
    restored = knowledge.restore_entry(WORKSPACE, AGENT, CREDENTIALS, knowledge.locate_local("decisions"), BOT_SOURCE)
    assert (restored.entry.status, restored.entry.title) == ("active", title)


def test_bot_without_member_owner_can_reuse_a_casefolded_folder():
    knowledge = service(paths={"Existing"}, owner_role=None)
    result = knowledge.bot_create(WORKSPACE, BOT, "Existing placement", "Body", "existing", None, True)
    assert result.entry.folder_path == "Existing"
    assert knowledge.work.committed_folders == {"Existing"}
    assert [row.folder_path for row in knowledge.work.committed_entries.values()] == ["Existing"]


@pytest.mark.parametrize(("create", "status", "text"), [
    (False, 404, "Call again with create_folder true"),
    (True, 403, "your owner is not one"),
])
def test_bot_without_member_owner_does_not_create_missing_folders(create, status, text):
    knowledge = service(paths={"Existing"}, owner_role=None)
    with pytest.raises(Refused, match=text) as refusal:
        knowledge.bot_create(WORKSPACE, BOT, "Missing placement", "Body", "Existing/New/Leaf", None, create)
    assert refusal.value.status == status
    assert knowledge.work.committed_folders == {"Existing"}
    assert knowledge.work.committed_entries == {}


def test_shared_bot_cannot_edit_an_entry_found_through_owner_inheritance():
    knowledge = service(entry("inherited"), shared=True, point={"inherited": ReadRight.INHERITED_FROM_OWNER})
    with pytest.raises(Refused, match="No entry with that id that you may read") as refusal:
        knowledge.bot_edit(WORKSPACE, BOT, "inherited", EntryEdit(content="Invalid write"), False)
    assert refusal.value.status == 404


def test_read_grant_without_act_does_not_allow_bot_to_delete():
    knowledge = service(entry("direct"), shared=True, act={"direct": ReadRight.DENIED})
    with pytest.raises(Refused, match="Refused: No access to this knowledge entry") as refusal:
        knowledge.bot_delete(WORKSPACE, BOT, "direct")
    assert refusal.value.status == 403
    assert knowledge.work.committed_entries["direct"].status == "active"


@pytest.mark.parametrize(("method", "args"), [("edit_entry", (EntryEdit(folder=""), "human:user")), ("delete_entry", ())])
def test_foreign_workspace_cannot_change_an_active_entry(method, args):
    knowledge = service(entry("entry"))
    with pytest.raises(Refused, match="Knowledge entry not found") as refusal:
        getattr(knowledge, method)("other", HUMAN, CREDENTIALS, knowledge.locate_active("entry"), *args)
    assert refusal.value.status == 404


def test_sequential_creates_select_the_next_slug():
    knowledge = service()
    draft = EntryCreation("Dupe", "x")
    for _ in range(2):
        knowledge.create_entry(WORKSPACE, MACHINE, CREDENTIALS, draft, "human:user")
    assert {row.slug for row in knowledge.work.committed_entries.values()} == {"dupe", "dupe-2"}


def test_update_title_changes_the_saved_slug():
    knowledge = service(entry("entry", title="Old Title", slug="old-title"))
    receipt = knowledge.edit_entry(WORKSPACE, MACHINE, CREDENTIALS, knowledge.locate_active("entry"),
                                   EntryEdit(title="New Title"), "human:user")
    assert receipt.entry.slug == "new-title"


@pytest.mark.parametrize("method", ["create", "edit"])
def test_nul_content_is_refused_before_the_body_is_written(method):
    knowledge = service(entry("reference", title="Reference"))
    knowledge.entries.bodies["reference"] = "original"
    with pytest.raises(Refused, match="U[+]0000") as refusal:
        if method == "create":
            knowledge.create_entry(WORKSPACE, MACHINE, CREDENTIALS, EntryCreation("Reference", "a\x00b"), "human:user")
        else:
            knowledge.edit_entry(WORKSPACE, MACHINE, CREDENTIALS, knowledge.locate_active("reference"),
                                 EntryEdit(content="a\x00b"), "human:user")
    assert refusal.value.status == 400
    assert knowledge.entries.bodies["reference"] == "original"


@pytest.mark.parametrize(("actor", "title", "source"), [
    (AGENT, "  decisions FOR channel thread-1", BOT_SOURCE),
    (AGENT, "Decisions for channel general", "human:user"),
    (MACHINE, "Decisions for channel general", "human:user"),
])
def test_nonhuman_create_cannot_use_a_decision_log_title(actor, title, source):
    knowledge = service()
    with pytest.raises(Refused, match="Decision logs are turned off") as refusal:
        knowledge.create_entry(WORKSPACE, actor, CREDENTIALS, EntryCreation(title, "- decided"), source)
    assert refusal.value.status == 403
    assert knowledge.work.committed_entries == {}


@pytest.mark.parametrize("title", ["Glossary for channel general", "Decisions we made in Q3"])
def test_agent_can_create_an_entry_without_the_decision_log_prefix(title):
    knowledge = service()
    created = knowledge.create_entry(WORKSPACE, AGENT, CREDENTIALS, EntryCreation(title, "- decided"), BOT_SOURCE)
    assert created.entry.title == title


@pytest.mark.parametrize(("before", "new_title", "actor", "source"), [
    ("Decisions for channel general", None, MACHINE, "human:user"),
    ("Decisions for channel general", None, AGENT, BOT_SOURCE),
    ("Notes", "Decisions for channel general", AGENT, BOT_SOURCE),
])
def test_nonhuman_cannot_edit_a_decision_log_or_rename_into_one(before, new_title, actor, source):
    knowledge = service(entry("entry", title=before))
    knowledge.entries.bodies["entry"] = "- decided"
    with pytest.raises(Refused, match="Decision logs are turned off") as refusal:
        knowledge.edit_entry(WORKSPACE, actor, CREDENTIALS, knowledge.locate_active("entry"),
                             EntryEdit(title=new_title, content="- new" if new_title is None else None), source)
    assert refusal.value.status == 403
    assert knowledge.work.committed_entries["entry"].title == before
    assert knowledge.entries.bodies["entry"] == "- decided"


@pytest.mark.parametrize(("source", "destination", "status"), [
    ("Notes", "policies", 409),
    ("Notes", "Notes/Sub/Inner", 400),
    ("Notes", "Missing/Notes", 404),
    ("Nope", "Other", 404),
])
def test_folder_rename_refuses_invalid_destinations_or_a_missing_source(source, destination, status):
    knowledge = service(paths={"Policies", "Notes", "Notes/Sub"})
    with pytest.raises(Refused) as refusal:
        knowledge.rename_folder(CREDENTIALS, None, source, destination, "human:user")
    assert refusal.value.status == status


def test_folder_rename_refuses_a_nonmember():
    knowledge = service(paths={"Notes"}, member=False)
    with pytest.raises(Refused) as refusal:
        knowledge.rename_folder(CREDENTIALS, None, "Notes", "Other", "human:user")
    assert refusal.value.status == 403


def test_folder_rename_checks_act_for_each_active_entry():
    secret = replace(entry("secret"), folder_path="Notes/Sub", visibility="private")
    paths = {"Policies", "Notes", "Notes/Sub"}
    knowledge = service(secret, paths=paths, act={"secret": ReadRight.DENIED})
    with pytest.raises(Refused, match="1") as refusal:
        knowledge.rename_folder(CREDENTIALS, None, "Notes", "Other", "human:user")
    assert refusal.value.status == 403
    assert knowledge.work.committed_folders == paths
    owner = service(secret, paths=paths)
    assert owner.rename_folder(CREDENTIALS, None, "Notes", "Other", "human:user").path == "Other"


@pytest.mark.parametrize(("status", "right", "expected"), [
    ("active", ReadRight.ALLOWED, 404),
    ("deleted", ReadRight.DENIED, 403),
])
def test_restore_refuses_an_active_entry_or_a_deleted_entry_without_act(status, right, expected):
    knowledge = service(entry("plan", status=status), act={"plan": right})
    with pytest.raises(Refused) as refusal:
        knowledge.restore_entry(WORKSPACE, HUMAN, CREDENTIALS, knowledge.locate_local("plan"), "human:user")
    assert refusal.value.status == expected


def test_restore_keeps_the_original_slug_after_another_entry_gets_a_suffix():
    knowledge = service(entry("plan", title="Plan", status="deleted"))
    another = knowledge.create_entry(WORKSPACE, HUMAN, CREDENTIALS, EntryCreation("Plan", "x"), "human:user")
    assert another.entry.slug == "plan-2"
    restored = knowledge.restore_entry(WORKSPACE, HUMAN, CREDENTIALS, knowledge.locate_local("plan"), "human:user")
    assert (restored.entry.slug, restored.entry.status) == ("plan", "active")


def test_create_stores_the_slug_description_and_markdown_size():
    knowledge = service()
    text = "# API Design Patterns\n\nUse REST."
    created = knowledge.create_entry(WORKSPACE, MACHINE, CREDENTIALS,
                                     EntryCreation("API Design Patterns", text, description="Common patterns"),
                                     "human:user")
    row = knowledge.work.committed_entries[created.entry.id]
    assert (row.title, row.slug, row.description) == ("API Design Patterns", "api-design-patterns", "Common patterns")
    assert row.content_size > 0 and knowledge.work.committed_bodies[row.id] == text


@pytest.mark.parametrize(("key", "right", "succeeds"), [
    ("private", ReadRight.DENIED, False),
    ("public", ReadRight.ALLOWED, True),
])
def test_admin_metadata_authority_does_not_replace_edit_access(key, right, succeeds, monkeypatch):
    admin = Principal("human", email="another-admin@issue.test", role="admin")
    knowledge = service(entry(key), act={key: right})
    monkeypatch.setattr(knowledge.access, "manageable", lambda _actor, _entry: True)
    held = knowledge.locate_active(key)
    if not succeeds:
        with pytest.raises(Refused) as refusal:
            knowledge.edit_entry(WORKSPACE, admin, CREDENTIALS, held, EntryEdit(visibility="private"), "human:user")
        assert refusal.value.status == 403
    else:
        receipt = knowledge.edit_entry(WORKSPACE, admin, CREDENTIALS, held, EntryEdit(visibility="private"), "human:user")
        assert receipt.entry.visibility == "private"


def test_restore_reads_the_path_of_a_trashed_entry_moved_with_its_folder():
    trash = replace(entry("gone", status="deleted"), folder_path="A")
    knowledge = service(trash, paths={"A"})
    knowledge.rename_folder(CREDENTIALS, None, "A", "B", "human:user")
    restored = knowledge.restore_entry(WORKSPACE, HUMAN, CREDENTIALS, knowledge.locate_local("gone"), "human:user")
    assert restored.entry.folder_path == "B"
    assert knowledge.work.committed_folders == {"B"}


@pytest.mark.parametrize("create", [False, True])
def test_viewer_bot_cannot_create_the_missing_folder_ideas(create):
    knowledge = service(owner_role="viewer")
    with pytest.raises(Refused, match="member of the team" if create else "create_folder true"):
        knowledge.bot_create(WORKSPACE, BOT, "Notes", "x", "Ideas", None, create)
    assert knowledge.work.committed_folders == set()


def test_viewer_bot_cannot_make_a_folder_for_an_existing_entry():
    knowledge = service(entry("public"), owner_role="viewer")
    with pytest.raises(Refused, match="member of the team"):
        knowledge.bot_edit(WORKSPACE, BOT, "public", EntryEdit(folder="Ideas"), True)
    assert knowledge.work.committed_folders == set()


def test_decision_log_refusal_rolls_back_its_new_folder():
    knowledge = service()
    with pytest.raises(Refused, match="Decision logs are turned off"):
        knowledge.bot_create(WORKSPACE, BOT, "Decisions for channel general", "x", "Logs", None, True)
    assert knowledge.folders.paths() == []


def test_edit_refusal_leaves_no_folder_for_an_entry_with_only_read_rights():
    knowledge = service(entry("bots"), act={"bots": ReadRight.DENIED})
    with pytest.raises(Refused, match="No access to this knowledge entry"):
        knowledge.bot_edit(WORKSPACE, BOT, "bots", EntryEdit(folder="Prices"), True)
    assert knowledge.folders.paths() == []


@pytest.mark.parametrize("status", ["active", "deleted"])
def test_folder_delete_counts_only_live_descendants_and_restore_recreates_the_ancestors(status):
    hidden = replace(entry("hidden", status=status), folder_path="Old/Empty", visibility="private")
    knowledge = service(hidden, paths={"Old", "Old/Empty"}, act={"hidden": ReadRight.DENIED})
    if status == "active":
        with pytest.raises(Refused, match="1 entries") as refusal:
            knowledge.delete_folder(CREDENTIALS, "Old", "human:user")
        assert refusal.value.status == 409
    else:
        assert knowledge.delete_folder(CREDENTIALS, "Old", "human:user") == "Old"
        assert knowledge.work.committed_folders == set()
        with pytest.raises(Refused) as refusal:
            knowledge.delete_folder(CREDENTIALS, "Old", "human:user")
        assert refusal.value.status == 404
        knowledge.access.actions["hidden"] = ReadRight.ALLOWED
        receipt = knowledge.restore_entry(WORKSPACE, HUMAN, CREDENTIALS, knowledge.locate_local("hidden"), "human:user")
        assert (receipt.entry.folder_path, receipt.entry.slug) == ("Old/Empty", "hidden")
        assert knowledge.work.committed_folders == {"Old", "Old/Empty"}


def test_nonmember_cannot_delete_a_folder():
    knowledge = service(paths={"Old", "Old/Empty"}, member=False)
    with pytest.raises(Refused) as refusal:
        knowledge.delete_folder(CREDENTIALS, "Old", "human:user")
    assert refusal.value.status == 403


@pytest.mark.parametrize(("path", "status"), [
    ("../secret", 400), ("Engineering//Plans", 400), ("Missing/Child", 404), ("Engineering/../secret", 400),
])
def test_folder_create_refuses_invalid_paths_or_missing_parents(path, status):
    knowledge = service(paths={"Engineering", "Engineering/Plans"})
    with pytest.raises(Refused) as refusal:
        knowledge.create_folder(CREDENTIALS, path)
    assert refusal.value.status == status


def test_creating_an_existing_folder_leaves_the_same_paths():
    knowledge = service(paths={"Engineering"})
    assert knowledge.create_folder(CREDENTIALS, "Engineering/Plans") == "Engineering/Plans"
    assert knowledge.create_folder(CREDENTIALS, "Engineering/Plans") == "Engineering/Plans"
    assert knowledge.work.committed_folders == {"Engineering", "Engineering/Plans"}


def test_folder_move_renames_descendants_under_an_existing_destination():
    top = replace(entry("top"), folder_path="Eng")
    deep = replace(entry("deep"), folder_path="Eng/Plans/Q1")
    knowledge = service(top, deep, paths={"Eng", "Eng/Plans", "Eng/Plans/Q1", "Ops"})
    moved = knowledge.rename_folder(CREDENTIALS, None, "eng", "Engineering", "human:user")
    assert (moved.path, moved.count) == ("Engineering", 2)
    assert knowledge.work.committed_entries["deep"].folder_path == "Engineering/Plans/Q1"
    assert knowledge.work.committed_folders == {"Engineering", "Engineering/Plans", "Engineering/Plans/Q1", "Ops"}
    knowledge.rename_folder(CREDENTIALS, None, "Engineering/Plans", "Ops/Plans", "human:user")
    assert knowledge.work.committed_folders == {"Engineering", "Ops", "Ops/Plans", "Ops/Plans/Q1"}
    assert knowledge.work.committed_entries["top"].folder_path == "Engineering"


def test_private_entry_can_be_moved_by_its_owner_but_not_a_denied_reader():
    private = replace(entry("launch-notes"), folder_path="Engineering/Plans", visibility="private")
    paths = {"Engineering", "Engineering/Plans"}
    denied = service(private, paths=paths, act={"launch-notes": ReadRight.DENIED})
    with pytest.raises(Refused) as refusal:
        denied.edit_entry(WORKSPACE, HUMAN, CREDENTIALS, denied.locate_active("launch-notes"),
                          EntryEdit(folder="Engineering"), "human:user")
    assert refusal.value.status == 403

    owner = service(private, paths=paths)
    receipt = owner.edit_entry(WORKSPACE, HUMAN, CREDENTIALS, owner.locate_active("launch-notes"),
                               EntryEdit(folder="Engineering"), "human:user")
    assert (receipt.entry.id, receipt.entry.folder_path, receipt.entry.visibility) == (
        "launch-notes", "Engineering", "private",
    )


def test_human_can_create_and_edit_a_decision_log_and_the_machine_can_delete_it():
    knowledge = service()
    draft = EntryCreation("Decisions for channel general", "- decided", visibility="public")
    written = knowledge.create_entry(WORKSPACE, HUMAN, CREDENTIALS, draft, "human:user")
    held = knowledge.locate_active(written.entry.id)
    knowledge.edit_entry(WORKSPACE, HUMAN, CREDENTIALS, held, EntryEdit(content="- edited"), "human:user")
    assert knowledge.work.committed_bodies[written.entry.id] == "- edited"
    knowledge.delete_entry(WORKSPACE, MACHINE, CREDENTIALS, held)
    assert (held.read().status, held.read().slug) == ("deleted", "decisions-for-channel-general")
    assert knowledge.sharing.revocations == [("knowledge", (written.entry.id,))]


def test_member_bot_makes_parents_reuses_casefolded_path_and_moves_an_entry():
    knowledge = service(entry("public"), owner_role="member")
    made = knowledge.bot_create(WORKSPACE, BOT, "Sprint 12", "Ship #67.", "Pixel Team/Sprints", None, True)
    assert made.entry.folder_path == "Pixel Team/Sprints"
    another = knowledge.bot_create(WORKSPACE, BOT, "Sprint 13", "Next.", "pixel team/SPRINTS/", None, True)
    assert another.entry.folder_path == "Pixel Team/Sprints"
    assert knowledge.work.committed_folders == {"Pixel Team", "Pixel Team/Sprints"}
    moved = knowledge.bot_edit(WORKSPACE, BOT, "public", EntryEdit(folder="Policies"), True)
    assert moved.entry.folder_path == "Policies"
    assert "Policies" in knowledge.work.committed_folders


def test_hosted_markdown_refusal_rolls_back_staged_ancestors():
    knowledge = service()
    with pytest.raises(Refused, match="U[+]0000") as refusal:
        knowledge.bot_create(WORKSPACE, BOT, "Bad body", "a\x00b", "New/Nested", None, True)
    assert refusal.value.status == 400
    assert knowledge.folders.paths() == []
    assert knowledge.entries.held == {}
    assert knowledge.recorder.changes == []


def test_create_counts_the_utf8_markdown_bytes():
    knowledge = service()
    markdown = "# Markdown\n\n???????\n"
    receipt = knowledge.create_entry(WORKSPACE, MACHINE, CREDENTIALS,
                                     EntryCreation("Reference", markdown), "human:user")
    assert receipt.entry.content_size == len(markdown.encode("utf-8"))


def test_bot_create_sets_its_public_ownership_and_existing_folder():
    knowledge = service(paths={"Pixel Team"})
    bot = AgentReader("grok", "owner@issue.test")
    receipt = knowledge.bot_create(WORKSPACE, bot, "Deploy steps", "Push, then run the Action.", "Pixel Team",
                                   "How a deploy goes", False)
    row = knowledge.work.committed_entries[receipt.entry.id]
    assert (row.owner, row.created_by, row.visibility, row.folder_path) == (
        "openagents:grok", "openagents:grok", "public", "Pixel Team",
    )
    assert knowledge.work.committed_bodies[row.id] == "Push, then run the Action."


def test_bot_edits_public_markdown_with_its_source():
    knowledge = service(entry("public", title="Refund policy"))
    knowledge.entries.bodies["public"] = "Refunds within 14 days, with the receipt."
    bot = AgentReader("grok", "owner@issue.test")
    receipt = knowledge.bot_edit(WORKSPACE, bot, "public", EntryEdit(content="Refunds within 30 days."), False)
    assert receipt.entry.updated_by == "openagents:grok"
    assert knowledge.work.committed_bodies["public"] == "Refunds within 30 days."


def test_unshared_bot_can_edit_with_inherited_owner_access():
    knowledge = service(entry("owners", title="Salary bands"),
                        point={"owners": ReadRight.INHERITED_FROM_OWNER}, act={"owners": ReadRight.INHERITED_FROM_OWNER})
    bot = AgentReader("grok", "owner@issue.test")
    receipt = knowledge.bot_edit(WORKSPACE, bot, "owners", EntryEdit(title="Pay bands"), False)
    assert receipt.entry.title == "Pay bands"


def test_bot_soft_deletes_a_public_entry():
    knowledge = service(entry("public", title="Refund policy"))
    answer = knowledge.bot_delete(WORKSPACE, AgentReader("grok", "owner@issue.test"), "public")
    assert answer.entry.status == "deleted"
    assert knowledge.locate_active("public") is None


@pytest.mark.parametrize("method", ["bot_edit", "bot_delete"])
def test_shared_bot_cannot_change_private_entry_inherited_from_owner(method):
    stored = replace(entry("owners", title="Salary bands"), visibility="private")
    knowledge = service(stored, shared=True, point={"owners": ReadRight.INHERITED_FROM_OWNER})
    bot = AgentReader("grok", "owner@issue.test")
    args = (EntryEdit(content="Band C pays 1."), False) if method == "bot_edit" else ()
    with pytest.raises(Refused):
        getattr(knowledge, method)(WORKSPACE, bot, "owners", *args)
    assert (knowledge.entries.local("owners").read().status, knowledge.entries.local("owners").read().updated_by) == (
        "active", None,
    )


def test_read_only_direct_grant_does_not_let_the_bot_edit_markdown():
    knowledge = service(entry("bots"), shared=True, act={"bots": ReadRight.DENIED})
    bot = AgentReader("grok", "owner@issue.test")
    with pytest.raises(Refused):
        knowledge.bot_edit(WORKSPACE, bot, "bots", EntryEdit(content="Free."), False)


def test_bot_edit_requires_at_least_one_field():
    knowledge = service(entry("public"))
    with pytest.raises(Refused, match="Nothing to change"):
        knowledge.bot_edit(WORKSPACE, AgentReader("grok", "owner@issue.test"), "public", EntryEdit(), False)


def test_bot_create_refuses_the_empty_title():
    knowledge = service()
    with pytest.raises(Refused):
        knowledge.bot_create(WORKSPACE, AgentReader("grok", "owner@issue.test"), "", "x", "", None, False)


def test_act_grant_allows_editing_but_not_changing_a_private_entry_visibility(monkeypatch):
    private = replace(entry("runbook", title="Runbook"), visibility="private", owner="human:mia@acme.test")
    vic = Principal("human", email="vic@acme.test")
    mia = Principal("human", email="mia@acme.test")
    knowledge = service(private, act={"runbook": ReadRight.DENIED})
    held = knowledge.locate_active("runbook")
    with pytest.raises(Refused) as refused:
        knowledge.edit_entry(WORKSPACE, vic, CREDENTIALS, held, EntryEdit(content="hack"), "human:user")
    assert refused.value.status == 403
    knowledge.access.actions["runbook"] = ReadRight.ALLOWED
    knowledge.edit_entry(WORKSPACE, vic, CREDENTIALS, held, EntryEdit(content="edited by vic"), "human:user")
    assert knowledge.work.committed_bodies["runbook"] == "edited by vic"
    with pytest.raises(Refused) as refused:
        knowledge.edit_entry(WORKSPACE, vic, CREDENTIALS, held, EntryEdit(visibility="public"), "human:user")
    assert refused.value.status == 403
    monkeypatch.setattr(knowledge.access, "manageable", lambda viewer, _entry: viewer == mia)
    public = knowledge.edit_entry(WORKSPACE, mia, CREDENTIALS, held, EntryEdit(visibility="public"), "human:user")
    assert public.entry.visibility == "public"
