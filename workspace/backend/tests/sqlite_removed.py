"""SQLite cases set aside when the app code dropped its SQLite support (#139).

Each entry maps a test id to the app place it broke on. The case is skipped with
reason "sqlite-removed: <place>". It comes back as a unit test when its scenario
moves to three tiers; then its entry is deleted here.
"""

SQLITE_REMOVED = {
    "tests/test_approval_commit_characterization.py::test_guest_share_notification_push_keeps_its_own_link": "app/db_timeouts.py:35",
    "tests/test_database_recovery.py::test_readiness_fails_for_exhausted_pool_while_liveness_remains_responsive": "app/main.py:572",
    "tests/test_deferred_routing.py::test_deferred_routing_releases_the_request_worker_before_the_hosted_run": "app/db_timeouts.py:35",
    "tests/test_share_links.py::test_adding_the_conversation_to_an_existing_workspace": "app/database.py:58",
    "tests/test_share_links.py::test_invite_only_rooms_need_an_invited_sign_in": "app/database.py:58",
    "tests/test_share_links.py::test_messages_page_forward_with_after": "app/database.py:58",
    "tests/test_share_links.py::test_older_messages_page_backwards_with_before": "app/database.py:58",
    "tests/test_share_links.py::test_owner_can_require_approval_before_a_guest_request_runs": "app/database.py:58",
    "tests/test_share_links.py::test_owner_can_switch_access_and_posting_later": "app/database.py:58",
    "tests/test_yumi.py::TestBuiltinPresence::test_integration_feed_keeps_the_notice_after_its_parent_with_the_real_worker": "app/db_timeouts.py:35",
}
