"""Glance membership refusals at the HTTP entry."""

from tests.test_visibility import _bearer, _tok, no_push, people  # noqa: F401


def test_only_a_member_who_signed_in(client, workspace, people):
    assert client.get(f"/v1/glance?network={workspace['id']}", headers=_tok(workspace)).status_code == 403
    assert client.get(f"/v1/glance?network={workspace['id']}", headers=_bearer("vic", workspace)).status_code == 403
