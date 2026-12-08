"""Public artifact routes over in-memory snapshot and authorization facts."""

import base64
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timezone

import pytest

from app.boundary import public_shares
from app.business.file_publications import BundleFile, build_bundle
from app.business.public_shares import WEB_PROJECT_TYPE
from app.config import config
from app.infrastructure.postgres.public_shares import (
    StoredPublicShareArchive, WorkspacePublicShareAddress,
)
from tests.fakes.public_shares import MemoryShares


TOKEN = "published-token-12345"
API = f"/v1/public/shares/{TOKEN}"
SHARE = {"Host": "oa-share.test"}
HTML = b"<html><head></head><body>hi</body></html>"


@pytest.fixture(autouse=True)
def setup_database():
    """The token reader binds to memory and has no database setup."""


@pytest.fixture
def published(integration_app, monkeypatch):
    memory = MemoryShares()
    monkeypatch.setattr(config, "SHARE_CONTENT_HOST", SHARE["Host"])
    operations = memory.operations()
    operations.address = WorkspacePublicShareAddress()
    operations.archive = StoredPublicShareArchive()
    monkeypatch.setattr(public_shares, "_operations", operations)
    monkeypatch.setattr(public_shares, "_open_scope", lambda *_args, **_kwargs: nullcontext())

    def bind(name, data, content_type, **fields):
        memory.existing = replace(
            memory.link(TOKEN), title=name, content_type=content_type, size=len(data), **fields,
        )
        memory.copy_bytes["old"] = data
        return memory

    return bind


def test_unknown_token_is_404(client, published):
    published("mine.txt", b"hello", "text/plain")
    for url in ("/v1/public/shares/nope", "/v1/public/shares/nope/content", "/v1/public/shares/nope/assets/0"):
        response = client.get(url)
        assert response.status_code == 404
        assert response.headers["referrer-policy"] == "no-referrer"


def test_video_seeks_with_ranges(client, published):
    data = bytes(range(256)) * 4
    published("clip.mp4", data, "video/mp4")
    whole = client.get(f"{API}/content")
    assert whole.headers["accept-ranges"] == "bytes"
    part = client.get(f"{API}/content", headers={"Range": "bytes=100-199"})
    assert part.status_code == 206
    assert part.content == data[100:200]
    assert part.headers["content-range"] == f"bytes 100-199/{len(data)}"
    tail = client.get(f"{API}/content", headers={"Range": "bytes=-10"})
    assert tail.status_code == 206 and tail.content == data[-10:]
    assert client.get(f"{API}/content", headers={"Range": f"bytes={len(data)}-"}).status_code == 416


def test_html_renders_only_on_the_share_domain(client, published, monkeypatch):
    published("page.html", HTML, "text/html", entrypoint="index.html")
    monkeypatch.setattr(config, "SHARE_CONTENT_HOST", "")
    assert client.get(API).json()["data"]["render_url"] is None
    assert client.get(f"{API}/site/index.html").status_code == 404

    monkeypatch.setattr(config, "SHARE_CONTENT_HOST", SHARE["Host"])
    assert client.get(API).json()["data"]["render_url"] == f"https://oa-share.test{API}/site/index.html"
    assert client.get(f"{API}/site/index.html").status_code == 404
    page = client.get(f"{API}/site/index.html", headers=SHARE)
    assert page.status_code == 200
    assert b"hi" in page.content
    csp = page.headers["content-security-policy"]
    assert csp.startswith("sandbox allow-scripts;") and "form-action 'none'" in csp
    assert "connect-src oa-share.test/v1/public/shares/" in csp
    assert client.get(f"{API}/site/other.html", headers=SHARE).status_code == 404


def test_web_projects_can_be_shared_and_render_on_the_share_domain(client, published):
    bundle = build_bundle("index.html", tuple(BundleFile(name, base64.b64encode(data).decode()) for name, data in (
        ("index.html", b"<html><head></head><body><script src='app.js'></script></body></html>"),
        ("app.js", b"console.log(1)"),
    )))
    published("Demo", bundle, WEB_PROJECT_TYPE, entrypoint="index.html")

    info = client.get(API).json()["data"]
    assert info["web_project"] is True
    assert info["render_url"].endswith(f"{API}/site/index.html")
    js = client.get(f"{API}/site/app.js", headers=SHARE)
    assert js.status_code == 200 and js.headers["content-type"].startswith("text/javascript")
    assert client.get(f"{API}/site/__openagents_project__.json", headers=SHARE).status_code == 404


def test_snapshot_storage_errors_read_as_not_found(client, published):
    memory = published("mine.txt", b"hello", "text/plain")
    memory.copy_bytes.clear()
    assert client.get(f"{API}/content").status_code == 404


def test_links_are_handed_out_on_the_share_domain(client, published):
    memory = published("a.png", b"\x89PNG", "image/png")
    memory.artifact_row = replace(memory.artifact_row, filename="a.png", content_type="image/png")
    memory.content = b"\x89PNG"
    with public_shares.public_shares(None) as operations:
        located = operations.locate("workspace", "file", "file")
        created = operations.publish_public_share(located, None)["link"]
    assert created["url"] == f"https://oa-share.test/{TOKEN}"
    assert client.get(API).json()["data"]["public_url"] == f"https://oa-share.test/{TOKEN}"


def test_the_share_domain_serves_nothing_but_shared_pages(client, published):
    published("page.html", HTML, "text/html", entrypoint="index.html")
    assert client.get(f"{API}/site/index.html", headers=SHARE).status_code == 200
    assert client.get("/health", headers=SHARE).status_code == 200
    for url in (API, f"{API}/content", "/v1/files?network=workspace", "/v1/workspaces"):
        assert client.get(url, headers=SHARE).status_code == 404, url
    assert client.post("/v1/public-shares", json={"network": "workspace", "kind": "file", "id": "file"},
                       headers=SHARE).status_code == 404
    assert client.get(API).status_code == 200


def test_the_viewer_embeds_media_from_the_share_domain(client, published):
    data = b"\x89PNG\r\n\x1a\n" + bytes(200)
    published("chart.png", data, "image/png")
    page = client.get(f"/{TOKEN}", headers=SHARE)
    assert page.status_code == 200 and page.headers["content-type"].startswith("text/html")
    assert f'<img src="/{TOKEN}/raw"' in page.text and "chart.png" in page.text
    assert f'href="/{TOKEN}/download"' in page.text
    csp = page.headers["content-security-policy"]
    assert "default-src 'none'" in csp and "script-src" not in csp and "form-action 'none'" in csp
    assert page.headers["referrer-policy"] == "no-referrer"
    raw = client.get(f"/{TOKEN}/raw", headers=SHARE)
    assert raw.status_code == 200 and raw.content == data
    assert raw.headers["content-disposition"].startswith("inline")
    assert raw.headers["content-security-policy"] == "sandbox"
    assert client.get(f"/{TOKEN}/raw", headers={**SHARE, "Range": "bytes=0-7"}).status_code == 206
    download = client.get(f"/{TOKEN}/download", headers=SHARE)
    assert download.status_code == 200 and download.headers["content-disposition"].startswith("attachment")


@pytest.mark.parametrize("entry", ["view", "raw"])
def test_the_viewer_never_answers_on_the_api_host(client, published, entry):
    published("notes.md", b"# hi", "text/markdown")
    assert client.get(f"{API}/{entry}").status_code == 404


def test_markdown_renders_escaped_with_its_images(client, published):
    png = b"\x89PNG\r\n\x1a\nfake"
    memory = published(
        "plan.md",
        b"# Plan\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n![pic](oa-share-asset:0)\n\n"
        b'<script>alert(1)</script>\n\n[x](javascript:alert(1))',
        "text/markdown",
        assets=[{"filename": "pic.png", "content_type": "image/png", "storage_key": "image"}],
    )
    memory.copy_bytes["image"] = png

    page = client.get(f"/{TOKEN}", headers=SHARE).text
    assert "<h1>Plan</h1>" in page and "<table>" in page
    assert f'src="/{TOKEN}/assets/0"' in page
    assert "<script>" not in page and "&lt;script&gt;" in page
    assert 'href="javascript:' not in page
    assert client.get(f"/{TOKEN}/assets/0", headers=SHARE).content == png


def test_csv_renders_as_a_table(client, published):
    published("q3.csv", b'name,note\nacme,"<b>big</b>"\n', "text/csv")
    page = client.get(f"/{TOKEN}", headers=SHARE).text
    assert "<th>name</th>" in page and "&lt;b&gt;big&lt;/b&gt;" in page


def test_web_pages_are_framed_under_the_user_content_banner(client, published):
    published("page.html", HTML, "text/html", entrypoint="index.html")
    page = client.get(f"/{TOKEN}", headers=SHARE).text
    assert f'src="{API}/site/index.html" sandbox="allow-scripts"' in page
    assert "not by OpenAgents" in page
    assert client.get(f"/{TOKEN}/raw", headers=SHARE).status_code == 404


def test_dead_links_show_a_page_saying_so(client, published):
    published("a.txt", b"x", "text/plain", revoked_at=datetime.now(timezone.utc))
    page = client.get(f"/{TOKEN}", headers={**SHARE, "Accept-Language": "zh-CN,zh;q=0.9"})
    assert page.status_code == 404 and "此链接已失效" in page.text
    assert "This link is no longer available" in client.get(f"/{TOKEN}", headers=SHARE).text
    assert client.get("/", headers=SHARE).status_code == 404


def test_the_viewer_shows_a_clean_name_and_a_link_preview(client, published):
    published("poster.png", b"\x89PNG\r\n\x1a\n" + bytes(64), "image/png")
    page = client.get(f"/{TOKEN}", headers=SHARE).text
    assert "<title>poster.png</title>" in page and ">poster.png</h1>" in page
    assert '<meta property="og:title" content="poster.png">' in page
    assert f'<meta property="og:image" content="https://oa-share.test/{TOKEN}/raw">' in page
    assert client.head(f"/{TOKEN}", headers=SHARE).status_code == 200
    assert client.head(f"/{TOKEN}/raw", headers=SHARE).status_code == 200
