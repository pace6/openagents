"""Live preview probe rules with the external URL fetch replaced."""

import asyncio

import httpx
import pytest

from app.net_security import SafeFetchResult, UnsafeURLError
from app.routers import live_previews

URL = "https://ray-retired-actual-advocate.trycloudflare.com/signup-preview/index.html"


def fake_fetch(status=200, headers=None, error=None):
    async def fetch(url, **kwargs):
        if error: raise error
        return SafeFetchResult(content=b'', status_code=status, headers=httpx.Headers(headers or {}),
                               final_url=url, truncated=False)
    return fetch


@pytest.mark.parametrize('fetch,expected', [
    (fake_fetch(200), {'state': 'up', 'status_code': 200, 'embeddable': True}),
    (fake_fetch(404), {'state': 'up', 'status_code': 404, 'embeddable': True}),
    (fake_fetch(530), {'state': 'down', 'status_code': 530, 'embeddable': True}),
    (fake_fetch(200, {'X-Frame-Options': 'DENY'}), {'state': 'up', 'status_code': 200, 'embeddable': False}),
    (fake_fetch(200, {'Content-Security-Policy': "default-src 'self'; frame-ancestors 'self'"}), {'state': 'up', 'status_code': 200, 'embeddable': False}),
    (fake_fetch(200, {'Content-Security-Policy': 'frame-ancestors *'}), {'state': 'up', 'status_code': 200, 'embeddable': True}),
    (fake_fetch(error=httpx.ConnectError('refused')), {'state': 'down', 'status_code': None, 'embeddable': None}),
    (fake_fetch(error=UnsafeURLError('DNS_RESOLUTION_FAILED', 'gone')), {'state': 'down', 'status_code': None, 'embeddable': None}),
    (fake_fetch(error=UnsafeURLError('BLOCKED_PRIVATE_ADDRESS', 'private')), {'state': 'unknown', 'status_code': None, 'embeddable': None}),
])
def test_status_probe(monkeypatch, fetch, expected):
    monkeypatch.setattr(live_previews, "safe_fetch", fetch)
    assert asyncio.run(live_previews.probe(URL)) == expected


def test_status_does_not_probe_this_machine(monkeypatch):
    monkeypatch.setattr(live_previews, "safe_fetch", fake_fetch(error=AssertionError("must not fetch")))
    assert asyncio.run(live_previews.probe("http://localhost:3000/")) == {
        "state": "local", "status_code": None, "embeddable": None,
    }
