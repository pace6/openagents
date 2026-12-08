"""Full-stack happy path for uploading and posting a room attachment."""

import pytest
from sqlalchemy import select

from app.models import EventRecord
from tests.characterization_helpers import machine, saved
from tests.files_helpers import file_events, row, store  # noqa: F401

pytestmark = pytest.mark.smoke


def test_a_base64_upload_posted_to_the_room_commits_the_file_then_the_message(client, db, workspace, store):
    room = workspace["channel"]["name"]
    got = saved(client.post("/v1/files/base64", headers=machine(workspace), json={
        "network": workspace["id"], "filename": "chart.png", "content_base64": "iVBORw==",
        "content_type": "image/png", "channel_name": room, "source": "openagents:agent-alpha",
        "post_to_channel": True, "caption": "Q3 chart",
    }))
    record = row(db, got["id"])
    assert got["posted_to_channel"] is True
    assert (record.filename.endswith("/chart.png"), record.channel_name, record.owner, record.uploaded_by) == (
        True, room, "openagents:agent-alpha", "openagents:agent-alpha")
    assert file_events(db, workspace) == [("workspace.file.uploaded", "openagents:agent-alpha", f"channel/{room}", {
        "file_id": got["id"], "filename": record.filename, "content_type": "image/png", "size": 4,
    })]
    message = db.scalars(select(EventRecord).where(EventRecord.network_id == workspace["id"],
                                                   EventRecord.type == "workspace.message.posted",
                                                   EventRecord.source == "openagents:agent-alpha")).one()
    assert message.target == f"channel/{room}"
    assert message.payload["content"] == "Q3 chart"
    assert message.payload["attachments"] == [{"file_id": got["id"], "filename": record.filename,
                                               "content_type": "image/png", "size": 4}]
