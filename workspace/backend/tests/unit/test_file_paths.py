"""Personal folder names and the local-day choice without a Workspace."""

from datetime import datetime, timezone

from app.services.chat_files import day
from app.services.personal_files import personal_folder


def test_the_day_is_bangkoks():
    assert day(datetime(2026, 12, 6, 18, 30, tzinfo=timezone.utc)) == "2026-12-07"
    assert day(datetime(2026, 12, 6, 16, 59, tzinfo=timezone.utc)) == "2026-12-06"


def test_personal_paths_are_stable_and_escape_separators():
    assert personal_folder(" Maya@Example.com ") == "people/maya@example.com"
    assert personal_folder("a/b@example.com") == "people/a%2Fb@example.com"
