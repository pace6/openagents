"""SQLite cases set aside when the app code dropped its SQLite support (#139).

Each entry maps a test id to the app place it broke on. The case is skipped with
reason "sqlite-removed: <place>". It comes back as a unit test when its scenario
moves to three tiers; then its entry is deleted here.
"""

SQLITE_REMOVED = {
    "tests/test_approval_commit_characterization.py::test_guest_share_notification_push_keeps_its_own_link": "app/db_timeouts.py:35",
    "tests/test_share_links.py::test_adding_the_conversation_to_an_existing_workspace": "app/database.py:58",
    "tests/test_share_links.py::test_owner_can_require_approval_before_a_guest_request_runs": "app/database.py:58",
}
