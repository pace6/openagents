from datetime import datetime, timedelta, timezone

from app.business.presence import online


def test_online_is_two_minutes():
    now = datetime.now(timezone.utc)
    assert online(now - timedelta(seconds=119), now)
    assert not online(now - timedelta(seconds=121), now)
    assert not online(None, now)
    assert online((now - timedelta(seconds=30)).replace(tzinfo=None), now)
