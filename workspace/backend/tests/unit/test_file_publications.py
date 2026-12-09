"""Exercise the Files publication decisions, their refusal order and their commit points with memory ports."""

import base64
import hashlib
import io
import json
import zipfile

import pytest

from app.business.file_publications import (
    LIVE_PREVIEW_TYPE, MAX_BUNDLE_BYTES, PROJECT_TYPE, BundleFile, FilePublications, LivePreview, LivePreviewView, PreviewRequest,
    ProjectInfo, ProjectRequest, TicketGrant, build_bundle, live_preview_of,
    live_preview_url, open_bundle, project_revision,
)
from app.business.file_writes import FileWriter
from app.business.files import AgentReader, FileRejected, MachineReader, PersonReader, RequestCredential
from tests.fakes.files import (
    File, Held, MemoryAccess, MemoryContent, MemoryRecords, MemoryRooms, MemoryTickets, MemoryWork, split,
)
from tests.unit.shared_facts import MemoryAccess as SharedMemoryAccess, room_value

ALICE = PersonReader("alice@test", "member")
URL = "https://site.example.test/page"
PAGE = BundleFile("index.html", base64.b64encode(b"<p>hi</p>").decode())


class Work(MemoryWork):
    def open(self):
        self.log.append("open")


class FailingWork(Work):
    def commit(self):
        self.log.append("commit")
        raise RuntimeError("the database refused the commit")


@pytest.fixture
def log():
    return []


def publications(log, *files, stored=None, rooms=(), visible=(), chats=(), tickets=None, work=None, **access):
    """`rooms` are the room records; `visible` names the rooms ALICE may see."""
    access = MemoryAccess(log, **access)
    records = MemoryRecords(log, *files, access=access)
    content = MemoryContent(log, stored)
    room_records = MemoryRooms(log, rooms, chats)
    room_access = SharedMemoryAccess()
    room_access.viewable_rooms = {(Held(ALICE), name) for name in visible}
    ops = FilePublications(work or Work(log), records, content, access,
                           room_records, tickets or MemoryTickets(log), split, room_records, room_access)
    return ops, records, content


def writer(reader=ALICE, source=None):
    return FileWriter(reader, RequestCredential(None, None), source)


def rejected(call):
    with pytest.raises(FileRejected) as refused:
        call()
    return refused.value


def project(bad_bundle=False, **changes):
    fields = {"title": "Site", "room": None, "visibility": "private", "expected_revision": None,
              "entrypoint": "missing.html" if bad_bundle else "index.html", "files": (PAGE,)}
    fields.update(changes)
    return ProjectRequest(**fields)


def bundle_of(*files, entrypoint="index.html"):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        for path, data in files:
            archive.writestr(path, data)
        archive.writestr("__openagents_project__.json", json.dumps({"entrypoint": entrypoint}))
    return out.getvalue()


def preview(**changes):
    fields = {"url": URL, "title": None, "room": None, "visibility": "private"}
    fields.update(changes)
    return PreviewRequest(**fields)


def a_project(key="key-p", **fields):
    return File("p", "Site.webproject.zip", content_type=PROJECT_TYPE, storage_key=key, owner="human:owner@test",
                **fields)


def a_preview(key="key-v", **fields):
    return File("v", "Old.livepreview.json", content_type=LIVE_PREVIEW_TYPE, storage_key=key, **fields)


def commits(log):
    return log.count("commit")


# -- rules -----------------------------------------------------------------------------

def test_a_projects_revision_names_its_stored_bundle():
    assert project_revision(a_project("abc")) == hashlib.sha256(b"abc").hexdigest()[:24]


@pytest.mark.parametrize("url, message", [
    ("", "Enter the full preview address, for example https://name.trycloudflare.com."),
    ("https://a b.test/", "Enter the full preview address, for example https://name.trycloudflare.com."),
    ("https://" + "a" * 2050, "Enter the full preview address, for example https://name.trycloudflare.com."),
    ("https://host:port/", "The preview address is not a valid URL."),
    ("https:///path", "The preview address has no host."),
    ("javascript:alert(1)", "The preview address has no host."),
    ("data:text/html,hi", "The preview address has no host."),
    ("https://user:pw@host.test/", "Remove the user name or password from the preview address."),
    ("http://example.com/", "Use an https address. Browsers block plain http pages inside the workspace; "
                            "a tunnel such as cloudflared gives your local server an https address."),
    ("ftp://example.com/", "Only https addresses can be previewed."),
])
def test_a_live_preview_url_is_refused_with_its_reason(url, message):
    refused = rejected(lambda: live_preview_url(url, split))
    assert (refused.reason, refused.message) == ("invalid", message)


@pytest.mark.parametrize("url", [
    "https://site.test/", "http://localhost:3000/", "http://127.0.0.1/", "http://[::1]:8/",
    "https://example.com",
])
def test_a_live_preview_shows_https_anywhere_and_http_on_this_machine(url):
    assert live_preview_url(f"  {url} ", split) == url


@pytest.mark.parametrize("data", [b"not json", b"[1]", b'{"title": "x"}', b'{"url": "http://example.com/"}'])
def test_stored_content_that_is_not_a_live_previews_is_missing(data):
    refused = rejected(lambda: live_preview_of(data, split))
    assert (refused.reason, refused.message) == ("missing", "Live preview not available.")


def test_a_stored_live_previews_title_is_cut_to_120():
    assert live_preview_of(json.dumps({"url": URL, "title": "t" * 200}).encode(), split) == LivePreview(URL, "t" * 120)
    assert live_preview_of(json.dumps({"url": URL}).encode(), split) == LivePreview(URL, "")


# -- reads ------------------------------------------------------------------------------

@pytest.mark.parametrize("record", [
    None,
    File("p", "x", content_type=PROJECT_TYPE, workspace_id="w2"),
    File("p", "x", content_type=PROJECT_TYPE, status="deleted"),
    File("p", "x", content_type="application/zip"),
])
def test_a_publication_that_is_not_an_active_one_of_its_kind_here_is_missing_before_its_read_right(log, record):
    ops, _, _ = publications(log, *([record] if record else []), reads={"alice@test": {"p"}})
    refused = rejected(lambda: ops.project_info(ALICE, "p"))
    assert (refused.reason, refused.message) == ("missing", "Project not available.")
    assert not any(step[0] == "readable" for step in log if isinstance(step, tuple))


def test_a_publication_the_reader_may_not_read_is_missing(log):
    ops, _, _ = publications(log, a_preview())
    refused = rejected(lambda: ops.live_preview(ALICE, "v"))
    assert (refused.reason, refused.message) == ("missing", "Live preview not available.")
    assert (log[-1][0], log[-1][2]) == ("readable", "v")


def test_a_projects_info_is_found_unlocked_and_asks_no_act_right(log):
    ops, _, _ = publications(log, a_project(), reads={"alice@test": {"p"}}, acts={"alice@test": {"p"}})
    assert ops.project_info(ALICE, "p") == ProjectInfo("p", project_revision(a_project()))
    assert ("by_id", "p") in log and not any(e[0] in ("lock", "right") for e in log if isinstance(e, tuple))


def test_an_opened_live_preview_reads_its_content_then_answers_the_act_right_with_one_held_reader(log):
    stored = {"key-v": json.dumps({"url": URL, "title": "Signup"}).encode()}
    ops, _, _ = publications(log, a_preview(), stored=stored, reads={"alice@test": {"v"}}, acts={"alice@test": {"v"}})
    assert ops.open_live_preview(ALICE, "v") == LivePreviewView("v", URL, "Signup", True)
    assert [e[1].reader for e in log if e[0] == "hold"] == [ALICE]
    assert log.index(("load", "v")) < max(i for i, e in enumerate(log) if e[0] == "right")


def test_a_live_previews_status_read_asks_no_act_right(log):
    stored = {"key-v": json.dumps({"url": URL, "title": "Signup"}).encode()}
    ops, _, _ = publications(log, a_preview(), stored=stored, reads={"alice@test": {"v"}})
    assert ops.live_preview(ALICE, "v") == LivePreview(URL, "Signup")
    assert not any(e[0] == "right" for e in log if isinstance(e, tuple))


def test_a_project_preview_checks_the_bundle_commits_a_ticket_then_answers_the_act_right(log):
    stored = {"key-p": bundle_of(("index.html", b"x"), ("a.js", b"y"))}
    ops, _, _ = publications(log, a_project(), stored=stored, reads={"alice@test": {"p"}})
    preview = ops.open_project_preview(ALICE, "p")
    assert (preview.entrypoint, preview.files, preview.can_update, preview.ticket, preview.expires_in) == (
        "index.html", ["a.js", "index.html"], False, "ticket-1", 3600)
    order = [e if isinstance(e, str) else e[0] for e in log]
    assert order.index("open") < order.index("load") < order.index("issue") < order.index("write") \
        < order.index("commit") < len(order) - 1 - order[::-1].index("right")


def test_a_project_preview_of_a_bad_bundle_is_missing_and_issues_no_ticket(log):
    ops, _, _ = publications(log, a_project(), stored={"key-p": b"not a zip"}, reads={"alice@test": {"p"}})
    refused = rejected(lambda: ops.open_project_preview(ALICE, "p"))
    assert (refused.reason, refused.message) == ("missing", "Project bundle is unavailable or invalid.")
    assert not any(e[0] == "issue" for e in log if isinstance(e, tuple)) and commits(log) == 0


def test_project_preview_refuses_oversized_stored_content_before_issuing_a_ticket(log):
    compressed = io.BytesIO()
    with zipfile.ZipFile(compressed, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("__openagents_project__.json", '{"entrypoint":"index.html"}')
        archive.writestr("index.html", "x" * (MAX_BUNDLE_BYTES + 1))
    ops, _, _ = publications(log, a_project(), stored={"key-p": compressed.getvalue()}, reads={"alice@test": {"p"}})
    assert rejected(lambda: ops.open_project_preview(ALICE, "p")).reason == "missing"
    assert not any(isinstance(step, tuple) and step[0] == "issue" for step in log)


def grant(kind="human", email="alice@test", agent_name=None, key="key-p", expired=False):
    return TicketGrant("p", key, expired, kind, email, agent_name)


@pytest.mark.parametrize("tickets, record", [
    (MemoryTickets([], roles={"alice@test": "member"}, readable={"p"}), a_project()),
    (MemoryTickets([], grants={"t": grant(expired=True)}, roles={"alice@test": "member"}, readable={"p"}), a_project()),
    (MemoryTickets([], grants={"t": grant(key="old")}, roles={"alice@test": "member"}, readable={"p"}), a_project()),
    (MemoryTickets([], grants={"t": grant()}, roles={"alice@test": "member"}, readable={"p"}), a_project(status="deleted")),
    (MemoryTickets([], grants={"t": grant()}, open_workspaces=(), roles={"alice@test": "member"}, readable={"p"}),
     a_project()),
    (MemoryTickets([], grants={"t": grant()}, readable={"p"}), a_project()),
    (MemoryTickets([], grants={"t": grant("agent", None, "bot")}, readable={"p"}), a_project()),
    (MemoryTickets([], grants={"t": grant()}, roles={"alice@test": "member"}), a_project()),
])
def test_a_project_asset_is_refused_with_the_previews_message(log, tickets, record):
    ops, _, _ = publications(log, record, stored={"key-p": bundle_of(("index.html", b"x"))}, tickets=tickets)
    refused = rejected(lambda: ops.project_asset("t", "index.html"))
    assert (refused.reason, refused.message) == (
        "missing", "Preview expired or unavailable. Refresh the preview to continue.")
    assert not any(e[0] == "load" for e in log if isinstance(e, tuple))


def test_a_project_asset_is_read_for_the_tickets_reader_as_the_workspace_knows_it_now(log):
    tickets = MemoryTickets(log, grants={"t": grant("agent", None, "bot")}, members={"bot": "owner@test"},
                            readable={"p"})
    ops, _, _ = publications(log, a_project(), stored={"key-p": bundle_of(("index.html", b"x"))}, tickets=tickets)
    assert ops.project_asset("t", "index.html") == b"x"
    assert tickets.readers == [AgentReader("bot", "owner@test")]
    assert rejected(lambda: ops.project_asset("t", "../index.html")).message.startswith("Preview expired")
    assert rejected(lambda: ops.project_asset("t", "other.html")).message.startswith("Preview expired")


def test_a_project_assets_bad_bundle_answers_the_bundles_message(log):
    tickets = MemoryTickets(log, grants={"t": grant()}, roles={"alice@test": "member"}, readable={"p"})
    ops, _, _ = publications(log, a_project(), stored={"key-p": b"not a zip"}, tickets=tickets)
    assert rejected(lambda: ops.project_asset("t", "index.html")).message == "Project bundle is unavailable or invalid."


@pytest.mark.parametrize("entrypoint, files, message", [
    ("page.txt", (PAGE,), "Choose an HTML entry page inside the project."),
    ("index.html", (PAGE, PAGE), "Project paths must be unique, relative, and exclude hidden files and dependency folders."),
    ("index.html", (BundleFile(".env", "eA=="),), "Project paths must be unique, relative, and exclude hidden files and dependency folders."),
    ("index.html", (BundleFile("index.html", "not base64!"),), "Invalid file content."),
    ("missing.html", (PAGE,), "The entry page was not included in the project."),
])
def test_a_bundle_is_refused_as_invalid_in_order(entrypoint, files, message):
    refused = rejected(lambda: build_bundle(entrypoint, files))
    assert (refused.reason, refused.message) == ("invalid", message)


def test_a_built_bundle_opens_with_its_manifest():
    opened = open_bundle(build_bundle("index.html", (PAGE, BundleFile("a/b.js", "eA=="))))
    assert (opened.entrypoint, opened.files) == ("index.html", ["a/b.js", "index.html"])
    assert opened.archive.read("index.html") == b"<p>hi</p>"


@pytest.mark.parametrize("path", [
    "../secret", "/absolute", "assets/../../secret", ".env", "node_modules/pkg.js",
    "assets\\evil.js", "a%2fb", "index.html",
])
def test_project_publication_rejects_an_unsafe_or_duplicate_asset_path(log, path):
    ops, _, content = publications(log)
    attempt = project(files=(PAGE, BundleFile(path, "eA==")))
    denied = rejected(lambda: ops.publish_web_project(writer(), None, attempt))
    assert (denied.reason, denied.message) == (
        "invalid", "Project paths must be unique, relative, and exclude hidden files and dependency folders.")
    assert content.stored == {} and commits(log) == 0


def test_project_publication_rejects_a_missing_entry_or_invalid_encoding(log):
    ops, _, content = publications(log)
    for attempt, expected in (
        (project(bad_bundle=True), "The entry page was not included in the project."),
        (project(files=(BundleFile("index.html", "!!invalid"),)), "Invalid file content."),
    ):
        denied = rejected(lambda: ops.publish_web_project(writer(), None, attempt))
        assert (denied.reason, denied.message) == ("invalid", expected)
    assert content.stored == {} and commits(log) == 0


def test_stored_live_preview_content_is_read_without_the_store(log):
    ops, _, _ = publications(log)
    assert ops.stored_live_preview(json.dumps({"url": URL, "title": "Signup"}).encode()) == LivePreview(URL, "Signup")
    assert rejected(lambda: ops.stored_live_preview(b"[1]")).reason == "missing"
    assert log == []


@pytest.mark.parametrize("read", ["open_live_preview", "live_preview"])
def test_a_live_preview_whose_content_cannot_be_read_is_missing(log, read):
    ops, _, _ = publications(log, a_preview(), reads={"alice@test": {"v"}})
    assert rejected(lambda: getattr(ops, read)(ALICE, "v")).message == "Live preview not available."


def test_stored_live_preview_json_nested_past_the_decoders_limit_is_missing():
    nested = b'{"a":' * 100000 + b"1" + b"}" * 100000
    assert rejected(lambda: live_preview_of(nested, split)).reason == "missing"


def test_an_ipv6_zone_keeps_its_case_in_a_default_title(log):
    ops, _, content = publications(log)
    url = "https://[fe80::1%25En0]/"
    published = ops.publish_live_preview(writer(), None, preview(url=url))
    assert published.title == "fe80::1%25En0"
    assert published.record.filename == "fe80::1%25En0.livepreview.json"
    assert json.loads(content.stored[published.record.storage_key]) == {"url": url, "title": "fe80::1%25En0"}
    assert published.change.payload["filename"] == "fe80::1%25En0.livepreview.json"


# -- web projects -------------------------------------------------------------------------

def test_a_project_update_refuses_unseen_then_unactable_then_a_stale_revision(log):
    ops, _, content = publications(log, a_project())
    refused = rejected(lambda: ops.publish_web_project(writer(), "p", project(title=" ", bad_bundle=True)))
    assert (refused.reason, refused.message) == ("missing", "Project not available.")
    assert ("lock", "p") in log and not any(e[0] == "right" for e in log if isinstance(e, tuple))

    log.clear()
    ops, _, _ = publications(log, a_project(), reads={"alice@test": {"p"}})
    refused = rejected(lambda: ops.publish_web_project(writer(), "p", project(title=" ")))
    assert (refused.reason, refused.message) == ("forbidden", "You cannot update this project.")

    ops, _, _ = publications(log, a_project(), reads={"alice@test": {"p"}}, acts={"alice@test": {"p"}})
    refused = rejected(lambda: ops.publish_web_project(writer(), "p", project(title=" ", expected_revision="old")))
    assert (refused.reason, refused.message) == ("conflict", "The project changed. Refresh it before uploading an update.")
    assert commits(log) == 0 and not content.stored


def test_a_new_project_refuses_its_room_then_inherit_without_a_room_then_a_blank_title_then_its_bundle(log):
    ops, _, content = publications(log, rooms=[room_value("secret")])
    refused = rejected(lambda: ops.publish_web_project(writer(), None, project(
        room="secret", visibility="inherit", title=" ", bad_bundle=True)))
    assert (refused.reason, refused.message) == ("missing", "Thread not available.")
    assert ("room", "secret") in log
    refused = rejected(lambda: ops.publish_web_project(writer(), None, project(
        visibility="inherit", title=" ", bad_bundle=True)))
    assert (refused.reason, refused.message) == ("invalid", "Select a thread to inherit its sharing.")
    refused = rejected(lambda: ops.publish_web_project(writer(), None, project(title=" ", bad_bundle=True)))
    assert (refused.reason, refused.message) == ("invalid", "Enter a project name.")
    refused = rejected(lambda: ops.publish_web_project(writer(), None, project(bad_bundle=True)))
    assert (refused.reason, refused.message) == ("invalid", "The entry page was not included in the project.")
    assert not content.stored and commits(log) == 0


@pytest.mark.parametrize("room, visible", [(room_value("r1", status="deleted"), ("r1",)), (room_value("r1"), ())],
                         ids=["deleted", "unseen"])
def test_a_deleted_or_unseen_room_is_refused_and_a_name_with_no_room_record_is_kept(log, room, visible):
    ops, _, _ = publications(log, rooms=[room], visible=visible)
    assert rejected(lambda: ops.publish_web_project(writer(), None, project(room="r1"))).message == \
        "Thread not available."
    assert ops.publish_web_project(writer(), None, project(room="ghost")).record.channel_name == "ghost"


@pytest.mark.parametrize("name", [
    "dm:human:alice@test",  # the caller alone
    "dm:human:bob@test,openagents:bot",  # the caller is not a side
    "dm:human:alice@test,human:alice@test",  # one side twice
    "dm:a,b,c",  # three sides
    "dm:machine:x",  # the other side is not a person or an agent
    "dm:human:",  # the other side has no name
    "dm:openagents:quiet",  # the chat holds no message
])
def test_a_one_to_one_chat_the_caller_may_not_publish_into_is_refused(log, name):
    ops, _, _ = publications(log, chats={("human:alice@test", "openagents:bot")})
    assert rejected(lambda: ops.publish_live_preview(writer(), None, preview(room=name))).message == \
        "Thread not available."


def test_a_new_project_goes_into_the_room_as_the_store_names_it_owned_and_labelled_by_its_caller(log):
    ops, records, content = publications(log, chats={("human:alice@test", "openagents:bot")})
    published = ops.publish_web_project(writer(), None, project(
        title="  Site  ", room="dm:openagents:bot", visibility="inherit"))
    record = published.record
    data = content.stored[record.storage_key]
    assert (record.filename, record.content_type, record.channel_name, record.visibility) == (
        "Site.webproject.zip", PROJECT_TYPE, "dm:human:alice@test,openagents:bot", None)
    assert (record.owner, record.uploaded_by, record.size) == ("human:alice@test", "human:alice@test", len(data))
    assert open_bundle(data).entrypoint == "index.html" and record.storage_key.endswith("/project.zip")
    assert record.id not in record.storage_key
    assert log[0] == "open" and log[-3:] == [("add", "Site.webproject.zip", False), "write", "commit"]
    change = published.change
    assert (change.source, change.target, change.payload) == (
        "human:alice@test", "channel/dm:human:alice@test,openagents:bot",
        {"file_id": record.id, "filename": "Site.webproject.zip", "content_type": PROJECT_TYPE, "size": len(data)})


@pytest.mark.parametrize("reader, source, owner, label", [
    (AgentReader("bot", "owner@test"), "openagents:other", "openagents:bot", "openagents:bot"),
    (MachineReader(None), "  ci-runner ", "ci-runner", "machine"),
    (MachineReader(None), None, None, "machine"),
])
def test_a_new_publications_owner_and_label(log, reader, source, owner, label):
    ops, _, _ = publications(log)
    published = ops.publish_live_preview(writer(reader, source), None, preview(visibility="public"))
    assert (published.record.owner, published.record.uploaded_by, published.change.source) == (owner, label, label)
    assert published.record.visibility == "public"


def test_an_empty_room_name_is_kept_as_given_and_not_checked(log):
    ops, _, _ = publications(log)
    published = ops.publish_web_project(writer(), None, project(room=""))
    assert published.record.channel_name == "" and published.change.target == "core"
    assert not any(e[0] == "room" for e in log if isinstance(e, tuple))


def test_a_project_update_keeps_its_room_and_visibility_and_drops_the_old_bundle_after_the_commit(log):
    old = a_project(channel_name="r1", visibility=None)
    ops, _, content = publications(log, old, stored={"key-p": b"old"}, reads={"alice@test": {"p"}},
                                   acts={"alice@test": {"p"}})
    published = ops.publish_web_project(writer(), "p", project(
        title="Next", room="elsewhere", visibility="public", expected_revision=project_revision(old)))
    assert published.record is old
    assert (old.filename, old.channel_name, old.visibility, old.owner) == (
        "Next.webproject.zip", "r1", None, "human:owner@test")
    assert "key-p" not in content.stored and open_bundle(content.stored[old.storage_key]).files == ["index.html"]
    assert log.index("commit") < log.index(("drop_now", "key-p"))
    assert not any(e[0] == "room" for e in log if isinstance(e, tuple))
    assert published.change.target == "channel/r1"


def test_a_failed_old_drop_is_ignored(log):
    old = a_project()
    ops, _, content = publications(log, old, reads={"alice@test": {"p"}}, acts={"alice@test": {"p"}})
    content.failing_drops.add("key-p")
    ops.publish_web_project(writer(), "p", project(expected_revision=project_revision(old)))
    assert commits(log) == 1


def test_a_failed_commit_rolls_back_and_drops_the_new_content(log):
    ops, _, content = publications(log, work=FailingWork(log))
    with pytest.raises(RuntimeError):
        ops.publish_web_project(writer(), None, project())
    assert log[-3:-1] == ["commit", "rollback"] and log[-1][0] == "drop_now"
    assert content.stored == {}


def test_a_failed_project_update_keeps_the_old_bundle_and_drops_only_the_new_one(log, monkeypatch):
    old = a_project(visibility="private")
    work = Work(log)
    ops, _, content = publications(log, old, stored={"key-p": b"old"}, reads={"alice@test": {"p"}},
                                   acts={"alice@test": {"p"}}, work=work)

    def refuse_update():
        raise RuntimeError("refused file update")

    monkeypatch.setattr(work, "write", refuse_update)
    with pytest.raises(RuntimeError, match="refused file update"):
        ops.publish_web_project(writer(), "p", project(title="Next", expected_revision=project_revision(old)))

    assert "rollback" in log and commits(log) == 0
    assert content.stored == {"key-p": b"old"}


def test_project_update_checks_the_revision_from_the_lock_before_saving(log):
    old = a_project(visibility="private")
    revision = project_revision(old)
    ops, _, content = publications(log, old, stored={"key-p": b"old"}, reads={"alice@test": {"p"}},
                                   acts={"alice@test": {"p"}})

    first = ops.publish_web_project(writer(), "p", project(title="From A", expected_revision=revision))
    refused = rejected(lambda: ops.publish_web_project(writer(), "p", project(title="From B", expected_revision=revision)))

    assert refused.message == "The project changed. Refresh it before uploading an update."
    assert first.record.filename == first.change.payload["filename"] == "From A.webproject.zip"
    assert log.index(("lock", "p")) < log.index(("store_now", "project.zip"))
    assert log.count(("store_now", "project.zip")) == 1 and set(content.stored) == {first.record.storage_key}


@pytest.mark.parametrize("title_a, title_b, published_a, published_b", [
    ("From A", None, "From A", "From A"),
    (None, "From B", "Signup", "From B"),
], ids=["second-uses-committed-title", "first-uses-old-title"])
def test_live_preview_reads_a_title_only_after_locking_its_record(log, title_a, title_b, published_a, published_b):
    old = a_preview(visibility="private")
    data = json.dumps({"url": URL, "title": "Signup"}).encode()
    ops, _, content = publications(log, old, stored={"key-v": data}, reads={"alice@test": {"v"}},
                                   acts={"alice@test": {"v"}})
    start = 0
    for url, title, expected in (("https://a.example.test/", title_a, published_a),
                                 ("https://b.example.test/", title_b, published_b)):
        updated = ops.publish_live_preview(writer(), "v", preview(url=url, title=title))
        calls = log[start:]
        start = len(log)
        filename = f"{expected}.livepreview.json"
        assert (updated.url, updated.title, updated.record.filename, updated.change.payload["filename"]) == (
            url, expected, filename, filename,
        )
        assert json.loads(content.stored[updated.record.storage_key]) == {"url": url, "title": expected}
        assert calls.index(("lock", "v")) < calls.index(("store_now", "live-preview.json"))
        if title is None:
            assert calls.index(("lock", "v")) < calls.index(("load", "v"))
        else:
            assert ("load", "v") not in calls
    assert set(content.stored) == {old.storage_key}


def test_project_create_allows_a_same_title_create_during_the_first_save(log, monkeypatch):
    ops, records, content = publications(log)
    original_save = content.store_now

    def competing_save(*args):
        monkeypatch.setattr(content, "store_now", original_save)
        second = ops.publish_web_project(writer(), None, project(title="Dashboard"))
        assert commits(log) == 1 and second.record.id in records.records
        return original_save(*args)

    monkeypatch.setattr(content, "store_now", competing_save)
    ops.publish_web_project(writer(), None, project(title="Dashboard"))

    assert [file.filename for file in records.records.values()] == ["Dashboard.webproject.zip"] * 2
    assert len(content.stored) == 2 and not any(isinstance(call, tuple) and call[0] == "lock" for call in log)


def test_the_event_carries_the_record_as_it_is_after_the_old_contents_drop(log):
    old = a_project()
    ops, _, content = publications(log, old, reads={"alice@test": {"p"}}, acts={"alice@test": {"p"}})

    def moved_meanwhile(key):
        old.filename = "Moved/site.webproject.zip"
    content.during_drop = moved_meanwhile
    published = ops.publish_web_project(writer(), "p", project(expected_revision=project_revision(old)))
    assert published.change.payload["filename"] == "Moved/site.webproject.zip"


# -- live previews ------------------------------------------------------------------------

def test_a_live_preview_refuses_its_url_before_anything_else(log):
    ops, _, _ = publications(log, a_preview())
    refused = rejected(lambda: ops.publish_live_preview(writer(), "v", preview(url="http://example.com/")))
    assert refused.reason == "invalid" and log == []


def test_a_live_preview_update_refuses_unseen_then_unactable(log):
    ops, _, _ = publications(log, a_preview())
    assert rejected(lambda: ops.publish_live_preview(writer(), "v", preview())).message == "Live preview not available."
    ops, _, _ = publications(log, a_preview(), reads={"alice@test": {"v"}})
    assert rejected(lambda: ops.publish_live_preview(writer(), "v", preview())).message == \
        "You cannot update this live preview."


def test_a_new_live_preview_refuses_its_room_then_inherit_without_room_value(log):
    ops, _, _ = publications(log, rooms=[room_value("secret")])
    assert rejected(lambda: ops.publish_live_preview(writer(), None, preview(
        room="secret", visibility="inherit"))).message == "Thread not available."
    assert rejected(lambda: ops.publish_live_preview(writer(), None, preview(
        visibility="inherit"))).message == "Select a thread to inherit its sharing."


@pytest.mark.parametrize("given, stored_title, title", [
    ("  New  ", "Old", "New"),
    (None, "Old", "Old"),
    ("   ", "", "other.test"),
])
def test_a_live_preview_updates_title_is_its_own_else_the_stored_one_else_the_new_urls_host(
        log, given, stored_title, title):
    stored = {"key-v": json.dumps({"url": URL, "title": stored_title}).encode()}
    ops, _, content = publications(log, a_preview(), stored=stored, reads={"alice@test": {"v"}},
                                   acts={"alice@test": {"v"}})
    published = ops.publish_live_preview(writer(), "v", preview(url="https://other.test/", title=given))
    assert (published.title, published.url, published.record.filename) == (
        title, "https://other.test/", f"{title}.livepreview.json")
    assert json.loads(content.stored[published.record.storage_key]) == {"url": "https://other.test/", "title": title}
    # The stored preview is read only when the request gives no title.
    assert (("load", "v") in log) == (not (given or "").strip())


def test_a_live_preview_update_with_no_title_whose_stored_content_is_gone_is_missing(log):
    ops, _, _ = publications(log, a_preview(), reads={"alice@test": {"v"}}, acts={"alice@test": {"v"}})
    assert rejected(lambda: ops.publish_live_preview(writer(), "v", preview())).message == "Live preview not available."
    assert commits(log) == 0


def test_a_new_live_preview_is_named_for_its_host(log):
    ops, _, content = publications(log, rooms=[room_value("r1")], visible=("r1",))
    published = ops.publish_live_preview(writer(), None, preview(room="r1", visibility="inherit"))
    assert (published.title, published.record.filename, published.record.channel_name) == (
        "site.example.test", "site.example.test.livepreview.json", "r1")
    assert published.record.storage_key.endswith("/live-preview.json")
    assert published.change.payload["content_type"] == LIVE_PREVIEW_TYPE
    url = "https://ray-retired-actual-advocate.trycloudflare.com/signup-preview/index.html"
    made = ops.publish_live_preview(writer(), None, preview(url=url))
    assert made.title == "ray-retired-actual-advocate.trycloudflare.com"
