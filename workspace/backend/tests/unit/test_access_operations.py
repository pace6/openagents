import pytest

from app.business.access import ConnectionTrust, allows_workspace


class AnonymousWorkspace:
    def __init__(self, open_without_token: bool):
        self._open_without_token = open_without_token

    def deleted(self) -> bool:
        return False

    def uses_authoritative_bearer(self) -> bool:
        return False

    def shared_token_matches(self) -> bool:
        return False

    def signed_role(self) -> None:
        return None

    def connection_trust(self) -> ConnectionTrust:
        return ConnectionTrust.MISSING

    def open_without_token(self) -> bool:
        return self._open_without_token


@pytest.mark.parametrize(
    ("open_without_token", "allowed"),
    [(True, True), (False, False)],
    ids=["grandfathered", "login-required"],
)
def test_anonymous_access_depends_on_the_workspace_open_fact(open_without_token, allowed):
    assert allows_workspace(AnonymousWorkspace(open_without_token), minimum_role=None) is allowed
