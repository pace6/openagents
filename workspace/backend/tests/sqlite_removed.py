"""SQLite cases set aside when the app code dropped its SQLite support (#139).

Each entry maps a test id to the app place it broke on. The case is skipped with
reason "sqlite-removed: <place>". It comes back as a unit test when its scenario
moves to three tiers; then its entry is deleted here.
"""

SQLITE_REMOVED = {
    "tests/test_approval_commit_characterization.py::test_guest_share_notification_push_keeps_its_own_link": "app/db_timeouts.py:35",
    "tests/test_browser_artifacts.py::test_reopen_preserves_browser_artifact_identity[False]": "app/routers/browser.py:683",
    "tests/test_browser_artifacts.py::test_reopen_preserves_browser_artifact_identity[True]": "app/routers/browser.py:683",
    "tests/test_browser_contexts.py::TestCloseTabWithContext::test_close_persistent_tab_preserves_context": "app/routers/browser.py:683",
    "tests/test_browser_contexts.py::TestOpenTabWithContext::test_open_tab_with_context": "app/routers/browser.py:683",
    "tests/test_browser_contexts.py::TestPersistTab::test_persist_tab_creates_context": "app/services/event_store.py:616",
    "tests/test_browser_contexts.py::test_browser_close_survives_rejected_best_effort_event": "app/routers/browser.py:683",
    "tests/test_browser_saved_defaults.py::test_legacy_reconnect_save_failure_does_not_close_current_session": "app/routers/browser.py:683",
    "tests/test_browser_saved_defaults.py::test_reconnect_reuses_saved_login_and_stable_tab_id": "app/routers/browser.py:683",
    "tests/test_browser_session_recovery.py::test_replacement_requires_confirmation_and_current_identity": "app/routers/browser.py:683",
    "tests/test_browser_session_recovery.py::test_restore_persists_created_identity_when_validation_overwrites_cache[False]": "app/routers/browser.py:683",
    "tests/test_browser_session_recovery.py::test_restore_persists_created_identity_when_validation_overwrites_cache[True]": "app/routers/browser.py:683",
    "tests/test_browser_tab_leak.py::TestCredentialReference::test_close_after_rotation_fails_loudly_not_with_new_key": "app/routers/browser.py:683",
    "tests/test_browser_tab_leak.py::TestOrphanTombstones::test_reconnect_with_confirmed_old_close_leaves_no_tombstone": "app/routers/browser.py:683",
    "tests/test_browser_tab_leak.py::TestOrphanTombstones::test_reconnect_with_failed_old_close_leaves_tombstone": "app/routers/browser.py:683",
    "tests/test_browser_tab_leak.py::TestRouterOpenClose::test_failed_bf_close_keeps_session_open_in_db": "app/routers/browser.py:683",
    "tests/test_browser_tab_leak.py::TestRouterOpenClose::test_successful_close_marks_session_closed": "app/routers/browser.py:683",
    "tests/test_database_recovery.py::test_readiness_fails_for_exhausted_pool_while_liveness_remains_responsive": "app/main.py:572",
    "tests/test_deferred_routing.py::test_deferred_routing_releases_the_request_worker_before_the_hosted_run": "app/db_timeouts.py:35",
    "tests/test_live_previews.py::test_posting_a_preview_closes_agent_tabs_on_that_site": "app/routers/browser.py:683",
    "tests/test_live_previews.py::test_publish_into_thread_inherits_access_and_update_keeps_the_pin": "app/services/event_store.py:616",
    "tests/test_production_500_regressions.py::test_confirmed_reconnect_recovers_chromium_error_page": "app/routers/browser.py:683",
    "tests/test_production_500_regressions.py::test_reconnect_without_confirmation_replaces_nothing": "app/routers/browser.py:683",
    "tests/test_production_500_regressions.py::test_unsafe_saved_target_returns_400[chrome://settings/]": "app/routers/browser.py:683",
    "tests/test_production_500_regressions.py::test_unsafe_saved_target_returns_400[file:///etc/passwd]": "app/routers/browser.py:683",
    "tests/test_production_500_regressions.py::test_unsafe_saved_target_returns_400[http://127.0.0.1/]": "app/routers/browser.py:683",
    "tests/test_production_500_regressions.py::test_unsafe_saved_target_returns_400[javascript:alert(1)]": "app/routers/browser.py:683",
    "tests/test_share_links.py::test_adding_the_conversation_to_an_existing_workspace": "app/database.py:58",
    "tests/test_share_links.py::test_invite_only_rooms_need_an_invited_sign_in": "app/database.py:58",
    "tests/test_share_links.py::test_messages_page_forward_with_after": "app/database.py:58",
    "tests/test_share_links.py::test_older_messages_page_backwards_with_before": "app/database.py:58",
    "tests/test_share_links.py::test_owner_can_require_approval_before_a_guest_request_runs": "app/database.py:58",
    "tests/test_share_links.py::test_owner_can_switch_access_and_posting_later": "app/database.py:58",
    "tests/test_web_projects.py::test_bundle_preview_assets_and_stable_pin_update": "app/services/event_store.py:616",
    "tests/test_yumi.py::TestBuiltinPresence::test_integration_feed_keeps_the_notice_after_its_parent_with_the_real_worker": "app/db_timeouts.py:35",
}
