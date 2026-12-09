# -*- coding: utf-8 -*-
"""
Truth-table tests for the per-device preference gate `_prefs_allow`.

Which push a message gets is decided in Business Logic
(tests/unit/test_post_audience.py); this gate is device delivery's.
"""

from app.services.push import _prefs_allow


class TestPrefsGate:
    def test_null_prefs_allows_everything(self):
        for reason in ("mention", "chat", "status", "task_completed", "error"):
            assert _prefs_allow(None, reason)

    def test_missing_key_allows(self):
        assert _prefs_allow({"mentions": False}, "chat")

    def test_switch_off_blocks_its_reason(self):
        assert not _prefs_allow({"allMessages": False}, "chat")
        assert not _prefs_allow({"mentions": False}, "mention")
        assert not _prefs_allow({"agentErrors": False}, "error")
        assert not _prefs_allow({"taskCompletions": False}, "task_completed")
        assert not _prefs_allow({"taskCompletions": False}, "status")

    def test_switch_on_allows(self):
        assert _prefs_allow({"allMessages": True}, "chat")

    def test_task_completion_survives_all_messages_off(self):
        # The default mobile config: firehose off, completions on.
        prefs = {"allMessages": False, "taskCompletions": True, "mentions": True}
        assert not _prefs_allow(prefs, "chat")
        assert _prefs_allow(prefs, "task_completed")
        assert _prefs_allow(prefs, "mention")

    def test_garbage_prefs_do_not_silence_a_device(self):
        assert _prefs_allow("not-a-dict", "chat")
        assert _prefs_allow({"allMessages": None}, "chat")
