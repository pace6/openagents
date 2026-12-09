from types import SimpleNamespace

import pytest

from app.business.access import (
    Principal, ResourceRead, allows_workspace, explain_resource, manages_resource, owns_resource,
)
from app.business.sharing import directory_hidden_agents
from tests.fakes.access import MemoryResourceRights, MemoryWorkspaceCredentials


@pytest.mark.parametrize(
    ("open_without_token", "allowed"),
    [(True, True), (False, False)],
    ids=["grandfathered", "login-required"],
)
def test_anonymous_access_depends_on_the_workspace_open_fact(open_without_token, allowed):
    assert allows_workspace(MemoryWorkspaceCredentials(open_without_token), minimum_role=None) is allowed


@pytest.mark.parametrize(("authoritative_bearer", "token_matches", "role", "minimum_role", "allowed"), [
    pytest.param(True, True, "viewer", None, True, id="viewer"),
    pytest.param(True, True, None, None, False, id="invalid-bearer"),
    pytest.param(False, True, None, "member", True, id="current-workspace-token"),
    pytest.param(True, False, "owner", "member", True, id="signed-creator"),
    pytest.param(False, False, None, "member", False, id="rotated-workspace-token"),
])
def test_workspace_credential_gate_decides_access(authoritative_bearer, token_matches, role, minimum_role, allowed):
    facts = MemoryWorkspaceCredentials(authoritative_bearer=authoritative_bearer, token_matches=token_matches, role=role)
    assert allows_workspace(facts, minimum_role=minimum_role) is allowed


ADAM = Principal("human", email="adam@acme.test", role="admin")
MIA = Principal("human", email="mia@acme.test", role="member")
VIC = Principal("human", email="vic@acme.test", role="viewer")
GUS = Principal("human", email="gus@acme.test", role="guest")
MACHINE = Principal("machine")
BOT = Principal("agent", agent_name="deploy-bot", owner_email="mia@acme.test")


@pytest.mark.parametrize(("caller", "owns", "participant", "visibility", "right", "allowed", "reason"), [
    pytest.param(MIA, True, True, "private", "read", None, "owner", id="owner"),
    pytest.param(VIC, False, True, "private", "read", None, "participant", id="participant"),
    pytest.param(ADAM, False, False, "private", "read", False, "admin_metadata", id="admin-metadata"),
    pytest.param(GUS, False, False, "private", "read", False, "denied", id="nonparticipant"),
    pytest.param(MACHINE, False, False, "private", "read", None, "machine", id="machine"),
    pytest.param(GUS, False, False, "public", "read", None, "public", id="public-read"),
    pytest.param(GUS, False, False, "public", "share", False, None, id="public-share"),
])
def test_channel_read_explanation_follows_ownership_participation_and_public_visibility(
    caller, owns, participant, visibility, right, allowed, reason,
):
    """Distinct explanation branches covered by the private and public room cases."""
    resource = ResourceRead("channel", visibility, False)
    facts = MemoryResourceRights(owns=owns, participant=participant)
    result = explain_resource(facts, caller, resource, right, workspace=True, depth=0, include_thread_sharing=True)
    if allowed is not None:
        assert result.allowed is allowed
    if reason is not None:
        assert result.reason == reason


@pytest.mark.parametrize(("caller", "allowed"), [(ADAM, True), (VIC, False)], ids=["admin", "participant"])
def test_admin_manages_a_private_room_but_a_participant_does_not(caller, allowed):
    """Management permission is separate from read participation."""
    assert manages_resource(MemoryResourceRights(participant=caller is VIC), caller, "channel", workspace=True) is allowed


@pytest.mark.parametrize(("caller", "is_owner"), [(MIA, True), (BOT, True), (VIC, False)],
                         ids=["human-owner", "agent-owner", "other-member"])
def test_agent_owned_file_explanation_matches_the_callers_ownership(caller, is_owner):
    """Both the bot and its owner may access the bot's private file."""
    own = owns_resource(caller, "openagents:deploy-bot", lambda _: MIA.email)
    facts = MemoryResourceRights(owns=own)
    visible = explain_resource(facts, caller, ResourceRead("file", "private", False), "read",
                               workspace=True, depth=0, include_thread_sharing=True)
    if is_owner:
        assert visible.reason == "owner"
    else:
        assert visible.allowed is False


def test_an_agent_can_manage_its_own_file():
    """An identified agent can manage a resource it owns."""
    assert manages_resource(MemoryResourceRights(owns=True), BOT, "file", workspace=True)


@pytest.mark.parametrize("has_grant", [True, False], ids=["granted", "revoked"])
def test_direct_read_grant_removes_an_agent_from_the_hidden_directory(has_grant):
    """An unrelated person sees the private agent only while granted."""
    agent = SimpleNamespace(agent_name="deploy-bot", owner_email="mia@acme.test", status="online")
    grants = {"deploy-bot"} if has_grant else set()
    hidden = directory_hidden_agents([agent], grants, {"vic@acme.test"}, "human", None)
    assert ("deploy-bot" not in hidden) is has_grant
