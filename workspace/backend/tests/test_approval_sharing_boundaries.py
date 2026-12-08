"""Room-sharing response readback at the HTTP Boundary."""

from contextlib import nullcontext
from unittest.mock import Mock

from app.boundary import sharing as boundary
from app.business.agent_sharing import AgentSharingPort, RoomSharingView, SharingActor
from tests.characterization_helpers import sign_in  # noqa: F401
from tests.test_notification_boundaries import inbox_workspace  # noqa: F401


def test_room_sharing_route_returns_the_operation_value_after_a_different_write(
        client, inbox_workspace, sign_in, monkeypatch):
    port = Mock(spec=AgentSharingPort)
    port.set_room_sharing.return_value = RoomSharingView(False, "approval")
    monkeypatch.setattr(boundary, "_agent_sharing", port)
    monkeypatch.setattr(boundary, "_agent_sharing_scope", lambda *args, **kwargs: nullcontext())
    headers = sign_in(inbox_workspace, "sharing-owner")

    response = client.patch("/v1/channels/sharing-readback/my-agent-sharing", headers=headers,
                            json={"network": inbox_workspace["id"], "mode": "yes"})

    assert response.json()["data"] == {"enabled": False, "mode": "approval"}
    port.set_room_sharing.assert_called_once_with(
        inbox_workspace["id"], SharingActor("human", "sharing-owner@issue.test", None), "sharing-readback", "yes", None,
    )
