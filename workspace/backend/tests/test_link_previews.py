import asyncio
import hashlib
import io
import json
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from PIL import Image

from app.net_security import SafeFetchResult, UnsafeURLError
from app.services import link_previews


def response(content, content_type, url="https://example.com/page"):
    return SafeFetchResult(content, 200, httpx.Headers({"content-type": content_type}), url, False)


def test_first_link_accepts_chat_punctuation():
    assert link_previews.first_link("[read](https://example.com/Article_(film)#info).") == (
        "https://example.com/Article_(film)"
    )
    assert link_previews.first_link("plain text and ftp://example.com") is None


@pytest.mark.parametrize(("url", "old_prefix"), [
    ("https://www.facebook.com/share/p/1GrsbSwGPj/", "link-preview:v2:"),
    ("https://www.tiktok.com/@creator/video/123", "link-preview:tiktok:v1:"),
])
def test_ignores_cached_misses_from_previous_user_agent(monkeypatch, url, old_prefix):
    old_key = old_prefix + hashlib.sha256(url.encode()).hexdigest()
    monkeypatch.setattr(link_previews.cache, "get_bytes", lambda key: b"null" if key == old_key else None)
    monkeypatch.setattr(link_previews.cache, "_lazy_client", lambda: None)
    load = AsyncMock(return_value={"title": "Fresh preview"})
    monkeypatch.setattr(link_previews, "_load_preview", load)
    assert link_previews._cached_preview(url) == {"title": "Fresh preview"}
    load.assert_awaited_once_with(url)


def test_prefers_open_graph_and_returns_a_bounded_jpeg(monkeypatch):
    page = response(b"""<head><title>fallback</title>
        <meta property="og:title" content="A &amp; B">
        <meta property="og:description" content="  A   summary ">
        <meta property="og:site_name" content="Example">
        <meta property="og:image" content="../cover.png"></head>""", "text/html",
                    "https://example.com/topics/detail")
    image = io.BytesIO()
    Image.new("RGB", (900, 450), "blue").save(image, "PNG")
    fetch = AsyncMock(side_effect=[page, response(image.getvalue(), "image/png")])
    monkeypatch.setattr(link_previews, "safe_fetch", fetch)

    preview = asyncio.run(link_previews._load_preview("https://example.com/page"))

    assert preview["title"] == "A & B"
    assert preview["description"] == "A summary"
    assert preview["site_name"] == "Example"
    assert preview["image"].startswith("data:image/jpeg;base64,")
    assert len(preview["image"]) <= 32791
    assert "image_url" not in preview
    assert fetch.await_args_list[1].args == ("https://example.com/cover.png",)
    assert all(not call.kwargs["allow_encoded"] for call in fetch.await_args_list)


def test_uses_html_fallback_and_ignores_an_unusable_thumbnail(monkeypatch):
    page = response(b"""<head><title>Example Domain</title>
        <meta name="description" content="Example description">
        <meta property="og:image" content="https://example.com/cover.png"></head>""", "text/html")
    fetch = AsyncMock(side_effect=[page, UnsafeURLError("RESPONSE_TOO_LARGE", "image over limit")])
    monkeypatch.setattr(link_previews, "safe_fetch", fetch)
    assert asyncio.run(link_previews._load_preview("https://example.com/page")) == {
        "title": "Example Domain", "site_name": "example.com",
        "description": "Example description", "url": "https://example.com/page",
    }


@pytest.mark.parametrize("host", ["127.0.0.1", "10.12.0.1", "169.254.169.254", "100.64.0.1"])
def test_nonpublic_urls_have_no_preview(host):
    assert asyncio.run(link_previews._load_preview(f"http://{host}/")) is None


def embedded(**metadata):
    return response(json.dumps({"type": "rich", "html": "<iframe></iframe>", **metadata}).encode(),
                    "application/json")


@pytest.mark.parametrize(("link", "endpoint"), [
    ("https://youtu.be/example", "https://www.youtube.com/oembed"),
    ("https://x.com/team/status/123?s=1", "https://publish.x.com/oembed"),
    ("https://mobile.twitter.com/team/status/123", "https://publish.x.com/oembed"),
    ("https://www.tiktok.com/@creator/video/123", "https://www.tiktok.com/oembed"),
    ("https://open.spotify.com/track/example", "https://open.spotify.com/oembed"),
    ("https://vimeo.com/123", "https://vimeo.com/api/oembed.json"),
])
def test_prefers_registered_oembed_and_drops_embed_html(monkeypatch, link, endpoint):
    fetch = AsyncMock(return_value=embedded(title="A video", author_name="Creator",
                                           provider_name="Provider", thumbnail_url="https://example.com/thumb.jpg"))
    thumb = AsyncMock(return_value="safe thumbnail data")
    monkeypatch.setattr(link_previews, "safe_fetch", fetch)
    monkeypatch.setattr(link_previews, "_thumbnail", thumb)

    assert asyncio.run(link_previews._load_preview(link)) == {
        "url": link, "title": "A video", "description": "Creator", "site_name": "Provider",
        "image": "safe thumbnail data",
    }
    fetch.assert_awaited_once()
    endpoint_url = fetch.await_args.args[0]
    assert endpoint_url.split("?")[0] == endpoint
    assert parse_qs(urlsplit(endpoint_url).query) == {"url": [link]}
    thumb.assert_awaited_once_with("https://example.com/thumb.jpg")


def test_partial_oembed_fills_missing_title_and_thumbnail_from_open_graph(monkeypatch):
    page = response(b"""<head><meta property="og:title" content="Article title">
                    <meta property="og:image" content="/preview.jpg"></head>""", "text/html")
    fetch = AsyncMock(side_effect=[embedded(author_name="Author", provider_name="Provider"), page])
    monkeypatch.setattr(link_previews, "safe_fetch", fetch)
    thumb = AsyncMock(return_value="safe thumbnail data")
    monkeypatch.setattr(link_previews, "_thumbnail", thumb)
    link = "https://x.com/team/status/123"

    assert asyncio.run(link_previews._load_preview(link)) == {
        "url": link, "title": "Article title", "description": "Author", "site_name": "Provider",
        "image": "safe thumbnail data",
    }
    thumb.assert_awaited_once_with("https://example.com/preview.jpg")


def test_crawler_agent_for_oembed_page_and_thumbnail(monkeypatch):
    page = response(b"""<head><meta property="og:title" content="TikTok title">
        <meta property="og:image" content="https://example.com/cover.jpg"></head>""", "text/html")
    fetch = AsyncMock(side_effect=[embedded(provider_name="TikTok"), page, response(b"", "image/jpeg")])
    monkeypatch.setattr(link_previews, "safe_fetch", fetch)

    preview = asyncio.run(link_previews._load_preview("https://www.tiktok.com/@creator/video/123"))

    assert preview["title"] == "TikTok title"
    assert fetch.await_count == 3
    for call in fetch.await_args_list:
        assert call.kwargs["headers"]["User-Agent"] == "Twitterbot/1.0"


def test_falls_back_to_open_graph_when_oembed_is_unavailable(monkeypatch):
    page = response(b'<head><meta property="og:title" content="Open Graph title"></head>', "text/html")
    fetch = AsyncMock(side_effect=[httpx.ReadTimeout("provider timeout"), page])
    monkeypatch.setattr(link_previews, "safe_fetch", fetch)
    assert asyncio.run(link_previews._load_preview("https://youtu.be/example"))["title"] == "Open Graph title"


def test_discovered_oembed_uses_same_guard_and_page_base(monkeypatch):
    page = response(b"""<head><title>Page title</title>
        <link rel="alternate" type="application/json+oembed" href="../meta.json"></head>""",
                    "text/html", "https://example.com/items/item")
    fetch = AsyncMock(side_effect=[page, embedded(title="Discovered title")])
    monkeypatch.setattr(link_previews, "safe_fetch", fetch)
    assert asyncio.run(link_previews._load_preview("https://example.com/items/item"))["title"] == "Discovered title"
    discovered_call = fetch.await_args_list[1]
    assert discovered_call.args == ("https://example.com/meta.json",)
    assert discovered_call.kwargs["max_bytes"] == 64 * 1024
    assert discovered_call.kwargs["allow_encoded"] is False
    assert all(call.kwargs["headers"]["User-Agent"] == "Twitterbot/1.0" for call in fetch.await_args_list)


def test_discovered_private_endpoint_is_blocked(monkeypatch):
    page = link_previews._Head()
    page.feed(b'<head><title>Fallback</title><link rel="alternate" type="application/json+oembed" '
              b'href="http://127.0.0.1/"></head>'.decode())
    monkeypatch.setattr(link_previews, "_read_page", AsyncMock(return_value=(page, "https://example.com")))
    assert asyncio.run(link_previews._load_preview("https://example.com"))["title"] == "Fallback"


@pytest.mark.parametrize("link", [
    "https://www.instagram.com/p/example/",
    "https://www.facebook.com/share/p/1GrsbSwGPj/",
    "https://fb.watch/example/",
])
def test_skips_oembed_discovery_for_meta(monkeypatch, link):
    page = response(b"""<head><title>HTML fallback</title>
        <link rel="alternate" type="application/json+oembed" href="/oembed"></head>""", "text/html", link)
    fetch = AsyncMock(return_value=page)
    monkeypatch.setattr(link_previews, "safe_fetch", fetch)
    assert asyncio.run(link_previews._load_preview(link))["title"] == "HTML fallback"
    fetch.assert_awaited_once()
    assert fetch.await_args.kwargs["headers"]["User-Agent"] == "Twitterbot/1.0"
