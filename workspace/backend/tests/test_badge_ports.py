"""Separate APNs person grouping from the notification count query."""

from types import SimpleNamespace

from app.services import badge, push
from app.services.fcm_client import PushAlert


def test_apns_uses_each_persons_count_for_their_device_group(monkeypatch):
    counts = {"mia@acme.test": 2, "adam@acme.test": 1}
    monkeypatch.setattr(badge, "badge_for", lambda _db, email: counts[email])
    sent = []
    monkeypatch.setattr(push.apns_client, "send_push",
                        lambda tokens, alert, data, badge=None: sent.append((tokens, badge)) or ([], []))
    devices = [SimpleNamespace(device_type=push.APNS_DEVICE_TYPE, fcm_token=token, user_email=email)
               for token, email in (("m1", "mia@acme.test"), ("m2", "Mia@acme.test"), ("a1", "adam@acme.test"))]

    push.send_to_devices(devices, PushAlert(title="t", body="b", thread_id=None), {}, db=object())

    assert sorted(sent) == [(["a1"], 1), (["m1", "m2"], 2)]
