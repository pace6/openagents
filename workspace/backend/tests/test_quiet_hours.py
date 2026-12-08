"""Pushes in a person's quiet hours arrive silently (Pixel Team #176)."""

from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from app.services import apns_client, push
from app.services.fcm_client import PushAlert, _build_message
from app.services.quiet_hours import quiet_now

NIGHT = {"quiet": {"from": "22:00", "to": "07:00", "days": None, "timezone": "Asia/Bangkok",
                   "except": ["mention", "approval"]}}


def bkk(day, hour, minute=0):
    # December 2026 on Bangkok's clock: the 7th is a Monday.
    return datetime(2026, 12, day, hour, minute, tzinfo=ZoneInfo("Asia/Bangkok"))


@pytest.mark.parametrize("day, hour, minute, quiet", [
    (7, 21, 59, False), (7, 22, 0, True), (8, 3, 0, True), (8, 6, 59, True), (8, 7, 0, False), (8, 12, 0, False),
])
def test_an_overnight_window_on_bangkoks_clock(day, hour, minute, quiet):
    assert quiet_now(NIGHT, "chat", bkk(day, hour, minute)) is quiet


def test_a_mention_and_an_approval_still_ring_unless_not_excepted():
    at = bkk(8, 1)
    assert not quiet_now(NIGHT, "mention", at)
    assert not quiet_now(NIGHT, "approval", at)
    strict = {"quiet": {**NIGHT["quiet"], "except": []}}
    assert quiet_now(strict, "mention", at)


def test_days_are_the_days_a_window_starts_on():
    weekdays = {"quiet": {**NIGHT["quiet"], "days": [0, 1, 2, 3, 4]}}
    assert quiet_now(weekdays, "chat", bkk(12, 2))      # Saturday 02:00: Friday's night
    assert not quiet_now(weekdays, "chat", bkk(13, 2))  # Sunday 02:00: Saturday's night is not quiet
    assert not quiet_now(weekdays, "chat", bkk(12, 23))  # Saturday evening


@pytest.mark.parametrize("prefs", [
    None, {}, {"quiet": None}, {"quiet": {"from": "22:00"}}, {"quiet": {**NIGHT["quiet"], "on": False}},
    {"quiet": {**NIGHT["quiet"], "from": "25:00"}}, {"quiet": {**NIGHT["quiet"], "timezone": "Mars/Base"}},
    {"quiet": {**NIGHT["quiet"], "to": "22:00"}}, {"quiet": {**NIGHT["quiet"], "days": "weekdays"}},
])
def test_nothing_malformed_silences_a_phone(prefs):
    assert not quiet_now(prefs, "chat", bkk(8, 1))


def test_a_quiet_push_to_an_iphone_is_passive_and_silent():
    loud = apns_client.build_payload(PushAlert("t", "b"), {})
    quiet = apns_client.build_payload(PushAlert("t", "b", quiet=True), {"quiet": "1"})
    assert loud["aps"]["sound"] == "default" and "interruption-level" not in loud["aps"]
    assert "sound" not in quiet["aps"] and quiet["aps"]["interruption-level"] == "passive"
    assert quiet["body"]["quiet"] == "1"


def test_a_quiet_push_over_fcm_has_no_sound():
    message = _build_message(PushAlert("t", "b", quiet=True), {"quiet": "1"}, ["tok"])
    assert message.android.notification.sound is None and message.android.priority == "normal"
    assert message.apns.payload.aps.sound is None


def test_send_to_devices_splits_quiet_and_loud_devices(monkeypatch):
    sent = []
    monkeypatch.setattr(push.apns_client, "send_push",
                        lambda tokens, alert, data, badge=None: sent.append((tokens, alert.quiet, data.get("quiet"))) or (tokens, []))
    monkeypatch.setattr("app.services.quiet_hours.quiet_now", lambda prefs, reason, now=None: bool(prefs))
    devices = [SimpleNamespace(device_type="apns", fcm_token="a", user_email="x@example.com", prefs=None),
               SimpleNamespace(device_type="apns", fcm_token="b", user_email="y@example.com", prefs=NIGHT)]
    push.send_to_devices(devices, PushAlert("t", "b"), {"reason": "chat"})
    assert (["a"], False, None) in sent and (["b"], True, "1") in sent
