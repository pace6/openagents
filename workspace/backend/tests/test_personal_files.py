"""The hosted image writer still uses Files placement with the actual wake history."""

import pytest

from app.models import EventRecord

pytestmark = pytest.mark.smoke


@pytest.mark.smoke
def test_generated_cloud_image_uses_requester_folder(db, workspace, monkeypatch, tmp_path):
    """Waits for the hosted-agent runtime, which owns the generated-image entry."""
    import asyncio
    from app.storage import LocalFileStore
    from app.services.cloud_agent import _upload_image
    from app.models import FileRecord
    monkeypatch.setattr('app.storage.get_file_store', lambda: LocalFileStore(str(tmp_path)))
    db.add(EventRecord(id='image-request', network_id=workspace['id'], type='workspace.message.posted',
        source='human:sifan@example.com', target='channel/general', timestamp=100,
        payload={'content':'Draw a picture'}, metadata_={'target_agents':['artist']}))
    db.flush()
    file_id = asyncio.run(_upload_image(db, workspace['id'], 'channel/general', 'artist', b'png', 'png', 'Draw a picture'))
    record = db.get(FileRecord, file_id)
    assert record.filename.startswith('people/sifan@example.com/')
    assert record.visibility is None
    assert record.channel_name == 'general'
