"""The number on the app's icon (Pixel Team)."""
import json
import uuid

from app.models import ApprovalRequest, NotificationRecord
from app.services import apns_client
from app.services.badge import badge_for
from app.services.fcm_client import PushAlert
from tests.test_visibility import people, no_push, _bearer  # noqa: F401


def _note(db, ws, email, kind, read=False, ref=None, status="active"):
    db.add(NotificationRecord(id=str(uuid.uuid4()), workspace_id=ws["id"], created_by="human:x@acme.test",
                              title="t", message="m", recipient_email=email, kind=kind, is_read=read,
                              action_ref=ref, status=status))


def test_the_badge_counts_unread_mentions_dms_and_pending_approvals(client, workspace, people, db):
    me = "mia@acme.test"
    _note(db, workspace, me, "mention")
    _note(db, workspace, me, "dm")
    _note(db, workspace, me, "mention", read=True)                 # read
    _note(db, workspace, me, "mention", status="dismissed")        # dismissed
    _note(db, workspace, "adam@acme.test", "mention")              # someone else's
    _note(db, workspace, me, "share")                              # not counted
    for i, status in enumerate(("pending", "approved")):
        aid = f"ap{i}"
        db.add(ApprovalRequest(id=aid, workspace_id=workspace["id"], status=status,
                               **{k: v for k, v in _approval_fields().items()}))
        _note(db, workspace, me, "approval", ref=aid)
        _note(db, workspace, "adam@acme.test", "approval", ref=aid)
    db.commit()
    assert badge_for(db, me) == 3            # 1 mention + 1 dm + 1 pending approval
    assert badge_for(db, "MIA@acme.test ") == 3
    r = client.get("/v1/account/badge", headers=_bearer("mia"))
    assert r.status_code == 200 and r.json()["data"] == {"count": 3}


def _approval_fields():
    from app.models import ApprovalRequest
    cols = {c.name: c for c in ApprovalRequest.__table__.columns}
    out = {}
    for name, col in cols.items():
        if name in ("id", "workspace_id", "status") or col.nullable or col.default is not None or col.server_default is not None:
            continue
        out[name] = {"agent_name": "nok", "kind": "spend", "title": "t"}.get(name, "x")
    return out


def test_an_iphone_push_carries_the_badge():
    alert = PushAlert(title="Somchai", body="@mia ดูหน่อย", thread_id="sales")
    assert apns_client.build_payload(alert, {}, badge=4)["aps"]["badge"] == 4
    assert "badge" not in apns_client.build_payload(alert, {})["aps"]
    json.dumps(apns_client.build_payload(alert, {"a": 1}, badge=0))


def test_each_persons_iphones_get_that_persons_number(client, workspace, people, db, monkeypatch):
    from types import SimpleNamespace

    from app.services import push
    _note(db, workspace, "mia@acme.test", "mention")
    _note(db, workspace, "mia@acme.test", "dm")
    _note(db, workspace, "adam@acme.test", "mention")
    db.commit()
    sent = []
    monkeypatch.setattr(push.apns_client, "send_push", lambda tokens, alert, data, badge=None: sent.append((tokens, badge)) or ([], []))
    devices = [SimpleNamespace(device_type=push.APNS_DEVICE_TYPE, fcm_token=t, user_email=e)
               for t, e in (("m1", "mia@acme.test"), ("m2", "Mia@acme.test"), ("a1", "adam@acme.test"))]
    push.send_to_devices(devices, PushAlert(title="t", body="b", thread_id=None), {}, db=db)
    assert sorted(sent) == [(["a1"], 1), (["m1", "m2"], 2)]
