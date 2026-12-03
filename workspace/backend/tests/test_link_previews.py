import asyncio
import io
from unittest.mock import AsyncMock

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
