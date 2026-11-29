"""Pictures for rooms, people and bots (Pixel Team #31)."""
import base64
import io

from PIL import Image
from sqlalchemy import select

from app.models import Channel, Picture, User, WorkspaceMember
from tests.test_visibility import people, no_push, _bearer, _create_thread  # noqa: F401


def _png(size=(900, 600), color=(20, 120, 200)) -> str:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


def _upload(client, workspace, who="mia", data=None):
    return client.post(f"/v1/pictures?network={workspace['id']}", headers=_bearer(who), json={"data": data or _png()})


def test_an_upload_becomes_a_square_jpeg_anyone_can_load_by_its_url(client, workspace, people, db):
    r = _upload(client, workspace)
    assert r.status_code == 200, r.text
    url = r.json()["data"]["url"]
    assert url.startswith("https://") and "/v1/pictures/" in url and url.endswith(".jpg")
    from urllib.parse import urlsplit
    got = client.get(urlsplit(url).path)
    assert got.status_code == 200 and got.headers["content-type"] == "image/jpeg"
    assert "immutable" in got.headers["cache-control"]
    with Image.open(io.BytesIO(got.content)) as im:
        assert im.size == (256, 256) and im.format == "JPEG"
    assert client.get("/v1/pictures/" + "0" * 32 + ".jpg").status_code == 404
    assert client.get("/v1/pictures/../../etc/passwd").status_code == 404


def test_an_upload_that_is_not_a_picture_or_not_a_member_is_refused(client, workspace, people, db):
    assert _upload(client, workspace, data="data:image/png;base64," + base64.b64encode(b"not a png").decode()).status_code == 400
    assert _upload(client, workspace, data="https://example.com/x.png").status_code == 400
    assert _upload(client, workspace, who="vic").status_code == 403  # a viewer
    assert db.execute(select(Picture)).scalars().all() == []


def test_a_room_takes_waves_an_uploaded_picture_or_an_old_emoji_and_nothing_else(client, workspace, people, db):
    _create_thread(client, workspace, name="pics", by="mia", visibility="public")
    url = _upload(client, workspace).json()["data"]["url"]
    patch = lambda icon: client.patch("/v1/channels/pics", headers=_bearer("mia"), json={"network": workspace["id"], "icon": icon})
    for icon in ("waves:a1b2c3", url, "🚀"):
        assert patch(icon).status_code == 200, icon
        db.expire_all()
        assert db.execute(select(Channel).where(Channel.name == "pics")).scalar_one().icon == icon
    for icon in ("https://tracker.example/v1/pictures/" + "a" * 32 + ".jpg", "waves:has space", "javascript:alert(1)"):
        assert patch(icon).status_code == 400, icon
    assert patch("").status_code == 200
    db.expire_all()
    assert db.execute(select(Channel).where(Channel.name == "pics")).scalar_one().icon is None


def test_a_person_takes_a_beam_seed_as_their_picture(client, workspace, people, db):
    r = client.patch("/v1/account/profile", headers=_bearer("mia"), json={"avatar_url": "beam:mia-2"})
    assert r.status_code == 200, r.text
    db.expire_all()
    assert db.execute(select(User).where(User.email == "mia@acme.test")).scalar_one().avatar_url == "beam:mia-2"
    assert client.patch("/v1/account/profile", headers=_bearer("mia"), json={"avatar_url": "beam:"}).status_code == 400


def test_a_bot_gets_its_own_picture_and_lists_show_it(client, workspace, people, db):
    db.add(WorkspaceMember(workspace_id=workspace["id"], agent_name="nok", owner_email="mia@acme.test", status="online"))
    db.commit()
    url = _upload(client, workspace).json()["data"]["url"]
    member = lambda: client.patch(f"/v1/workspaces/{workspace['id']}/members/nok", headers=_bearer("mia"),
                                  json={"avatar": avatar})
    for avatar in ("beam:nok-7", url):
        r = member()
        assert r.status_code == 200, r.text
        assert r.json()["data"]["avatar"] == avatar
    agents = client.get(f"/v1/discover?network={workspace['id']}", headers=_bearer("mia")).json()["data"]["agents"]
    assert next(a for a in agents if a["address"] == "openagents:nok")["avatar"] == url
    avatar = "https://elsewhere.example/face.png"
    assert member().status_code == 400
    avatar = ""
    assert member().status_code == 200
    db.expire_all()
    assert db.get(WorkspaceMember, (workspace["id"], "nok")).avatar is None
