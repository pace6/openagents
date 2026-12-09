# -*- coding: utf-8 -*-
"""Agent watches — bounded subscriptions that bring news back to the origin thread.

"""


class TestYumiTools:
    def test_tools_are_advertised(self):
        from app.services.yumi import build_tools
        names = {t["function"]["name"] for t in build_tools()}
        assert {"watch_thread", "watch_agent", "list_watches", "stop_watch"} <= names

    def test_system_sources_are_labelled_as_system(self):
        from app.services.cloud_agent import speaker_label
        assert speaker_label("system:watch", {}) == "system:watch"
        assert speaker_label("system:timer", {"sender_display_name": "x"}) == "system:timer"
        assert speaker_label("human:a", {"sender_display_name": "Raphael"}) == "Raphael"
