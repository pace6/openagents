from types import SimpleNamespace
from unittest.mock import Mock

from app.business.agent_sharing import AgentSharing, RoomSharingView, SharingActor, SharingMemberships


def test_room_sharing_builds_its_response_from_the_row_after_commit():
    actor = SharingActor("human", "sharing-owner@issue.test", None)
    room = SimpleNamespace(id="room")
    setting = SimpleNamespace(enabled=True, mode="yes")
    access = Mock(spec=SharingMemberships)
    access.room.return_value = room
    access.people.return_value = (actor.email,)
    access.set_room_sharing.return_value = setting
    work = Mock()

    def later_write():
        setting.enabled = False
        setting.mode = "approval"

    work.commit.side_effect = later_write
    sharing = AgentSharing(work, access, None, None, None)

    result = sharing.set_room_sharing("workspace", actor, "sharing-readback", "yes", None)

    access.set_room_sharing.assert_called_once_with(room, actor.email, "yes")
    assert result == RoomSharingView(False, "approval")
