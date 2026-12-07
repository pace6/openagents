"""Exercise the Files publication decisions, their refusal order and their commit points with memory ports."""

import hashlib
import json
from urllib.parse import urlsplit

import pytest

from app.business.file_publications import (
    LIVE_PREVIEW_TYPE, PROJECT_TYPE, FilePublications, LivePreview, PreviewRequest, ProjectRequest, UrlParts,
    live_preview_of, live_preview_url, project_revision,
)
from app.business.file_writes import FileWriter, NewFile
from app.business.files import AgentReader, FileRejected, MachineReader, PersonReader, RequestCredential
from tests.unit.test_file_writes import File, MemoryAccess, MemoryWork

ALICE = PersonReader("alice@test", "member")
URL = "https://site.example.test/page"


class MemoryRecords:
    def __init__(self, log, *files):
        self.log = log
        self.records = {f.id: f for f in files}
        self.on_save = None

    def workspace_id(self):
        return "w1"

    def by_id(self, file_id):
        self.log.append(("by_id", file_id))
        return self.records.get(file_id)

    def lock(self, file_id):
        self.log.append(("lock", file_id))
        return self.records.get(file_id)

    def add(self, new: NewFile, *, flush):
        self.log.append(("add", new.filename, flush))
        record = File(new.id, new.filename, visibility=new.visibility, content_type=new.content_type, size=new.size,
                      storage_key=new.storage_key, uploaded_by=new.uploaded_by, owner=new.owner,
                      channel_name=new.channel_name)
        self.records[record.id] = record
        return record

    def save(self, file):
        self.log.append(("save", file.id))


class MemoryContent:
    def __init__(self, log, stored=None):
        self.log = log
        self.stored = dict(stored or {})
        self.failing_drops = set()
        self.during_drop = None

    def store_now(self, workspace_id, file_id, name, data):
        self.log.append(("store_now", name))
        key = f"{workspace_id}/{file_id}/{name}"
        self.stored[key] = data
        return key

    def load(self, file):
        self.log.append(("load", file.id))
        if file.storage_key not in self.stored:
            raise FileNotFoundError(file.storage_key)
        return self.stored[file.storage_key]

    def drop_now(self, key):
        self.log.append(("drop_now", key))
        if self.during_drop:
            self.during_drop(key)
        if key in self.failing_drops:
            raise OSError("gone")
        self.stored.pop(key, None)


class MemoryRooms:
    def __init__(self, log, rooms=None):
        self.log = log
        self.rooms = rooms if rooms is not None else {}

    def room(self, reader, name):
        self.log.append(("room", name))
        return self.rooms.get(name)


def split(url):
    """The UrlSplitter double: the standard library's reading of a URL."""
    parts = urlsplit(url)
    parts.port
    return UrlParts(parts.scheme, (parts.hostname or "").lower(), bool(parts.username or parts.password))


class FailingWork(MemoryWork):
    def commit(self):
        self.log.append("commit")
        raise RuntimeError("the database refused the commit")


@pytest.fixture
def log():
    return []


def publications(log, *files, stored=None, rooms=None, work=None, **access):
    records = MemoryRecords(log, *files)
    content = MemoryContent(log, stored)
    ops = FilePublications(work or MemoryWork(log), records, content, MemoryAccess(log, **access),
                           MemoryRooms(log, rooms), split)
    return ops, records, content


def writer(reader=ALICE, source=None):
    return FileWriter(reader, RequestCredential(None, None), source)


def rejected(call):
    with pytest.raises(FileRejected) as refused:
        call()
    return refused.value


def project(**changes):
    def bundle():
        changes.get("log", []).append("bundle")
        if changes.get("bad_bundle"):
            raise FileRejected("invalid", "The entry page was not included in the project.")
        return b"zip bytes"
    fields = {"title": "Site", "room": None, "visibility": "private", "expected_revision": None, "bundle": bundle}
    fields.update({k: v for k, v in changes.items() if k in fields})
    return ProjectRequest(**fields)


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
    ("https://user:pw@host.test/", "Remove the user name or password from the preview address."),
    ("http://example.com/", "Use an https address. Browsers block plain http pages inside the workspace; "
                            "a tunnel such as cloudflared gives your local server an https address."),
    ("ftp://example.com/", "Only https addresses can be previewed."),
])
def test_a_live_preview_url_is_refused_with_its_reason(url, message):
    refused = rejected(lambda: live_preview_url(url, split))
    assert (refused.reason, refused.message) == ("invalid", message)


@pytest.mark.parametrize("url", ["https://site.test/", "http://localhost:3000/", "http://127.0.0.1/", "http://[::1]:8/"])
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
    refused = rejected(lambda: ops.publication(ALICE, "p", PROJECT_TYPE))
    assert (refused.reason, refused.message) == ("missing", "Project not available.")
    assert ("readable", "p") not in log


def test_a_publication_the_reader_may_not_read_is_missing(log):
    ops, _, _ = publications(log, a_preview())
    refused = rejected(lambda: ops.publication(ALICE, "v", LIVE_PREVIEW_TYPE))
    assert (refused.reason, refused.message) == ("missing", "Live preview not available.")
    assert log[-1] == ("readable", "v")


def test_a_publication_is_found_unlocked_with_one_held_reader_that_also_answers_may_update(log):
    ops, _, _ = publications(log, a_project(), reads={"alice@test": {"p"}}, acts={"alice@test": {"p"}})
    found = ops.publication(ALICE, "p", PROJECT_TYPE)
    assert found.record.id == "p" and ("by_id", "p") in log and not any(e[0] == "lock" for e in log if isinstance(e, tuple))
    assert ops.may_update(found) is True
    assert [e for e in log if e[0] == "hold"] == [("hold", "alice@test")]


def test_a_live_previews_stored_url_and_title_are_read_from_its_content(log):
    stored = {"key-v": json.dumps({"url": URL, "title": "Signup"}).encode()}
    ops, _, _ = publications(log, a_preview(), stored=stored, reads={"alice@test": {"v"}})
    assert ops.live_preview(ops.publication(ALICE, "v", LIVE_PREVIEW_TYPE)) == LivePreview(URL, "Signup")


def test_stored_live_preview_content_is_read_without_the_store(log):
    ops, _, _ = publications(log)
    assert ops.stored_live_preview(json.dumps({"url": URL, "title": "Signup"}).encode()) == LivePreview(URL, "Signup")
    assert rejected(lambda: ops.stored_live_preview(b"[1]")).reason == "missing"
    assert log == []


def test_a_live_preview_whose_content_cannot_be_read_is_missing(log):
    ops, _, _ = publications(log, a_preview(), reads={"alice@test": {"v"}})
    found = ops.publication(ALICE, "v", LIVE_PREVIEW_TYPE)
    assert rejected(lambda: ops.live_preview(found)).message == "Live preview not available."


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
    ops, _, content = publications(log)
    refused = rejected(lambda: ops.publish_web_project(writer(), None, project(
        room="secret", visibility="inherit", title=" ", bad_bundle=True)))
    assert (refused.reason, refused.message) == ("missing", "Thread not available.")
    assert ("room", "secret") in log
    calls = []
    refused = rejected(lambda: ops.publish_web_project(writer(), None, project(
        visibility="inherit", title=" ", bad_bundle=True, log=calls)))
    assert (refused.reason, refused.message) == ("invalid", "Select a thread to inherit its sharing.")
    refused = rejected(lambda: ops.publish_web_project(writer(), None, project(title=" ", bad_bundle=True, log=calls)))
    assert (refused.reason, refused.message) == ("invalid", "Enter a project name.")
    assert calls == []
    refused = rejected(lambda: ops.publish_web_project(writer(), None, project(bad_bundle=True, log=calls)))
    assert (refused.reason, refused.message) == ("invalid", "The entry page was not included in the project.")
    assert calls == ["bundle"] and not content.stored and commits(log) == 0


def test_a_new_project_goes_into_the_room_as_the_store_names_it_owned_and_labelled_by_its_caller(log):
    ops, records, content = publications(log, rooms={"dm:openagents:bot": "dm:human:alice@test,openagents:bot"})
    published = ops.publish_web_project(writer(), None, project(
        title="  Site  ", room="dm:openagents:bot", visibility="inherit"))
    record = published.record
    assert (record.filename, record.content_type, record.channel_name, record.visibility) == (
        "Site.webproject.zip", PROJECT_TYPE, "dm:human:alice@test,openagents:bot", None)
    assert (record.owner, record.uploaded_by, record.size) == ("human:alice@test", "human:alice@test", 9)
    assert content.stored[record.storage_key] == b"zip bytes" and record.storage_key.endswith("/project.zip")
    assert record.id not in record.storage_key
    assert log[-3:] == [("add", "Site.webproject.zip", False), "write", "commit"]
    change = published.change
    assert (change.source, change.target, change.payload) == (
        "human:alice@test", "channel/dm:human:alice@test,openagents:bot",
        {"file_id": record.id, "filename": "Site.webproject.zip", "content_type": PROJECT_TYPE, "size": 9})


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
    assert "key-p" not in content.stored and content.stored[old.storage_key] == b"zip bytes"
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


def test_a_new_live_preview_refuses_its_room_then_inherit_without_a_room(log):
    ops, _, _ = publications(log)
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
    ops, _, content = publications(log, rooms={"r1": "r1"})
    published = ops.publish_live_preview(writer(), None, preview(room="r1", visibility="inherit"))
    assert (published.title, published.record.filename, published.record.channel_name) == (
        "site.example.test", "site.example.test.livepreview.json", "r1")
    assert published.record.storage_key.endswith("/live-preview.json")
    assert published.change.payload["content_type"] == LIVE_PREVIEW_TYPE
