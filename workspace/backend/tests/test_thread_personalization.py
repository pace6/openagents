"""Personal navigation never grants access or changes other people's preferences."""
from sqlalchemy import select
from app.models import Channel
from tests.test_visibility import _bearer, _create_thread, people, no_push  # noqa: F401


def test_thread_icon_owner_only_and_reset(client, workspace, people, db):
    _create_thread(client,workspace,name='icon-thread',by='mia',visibility='public')
    def change(user, icon):
        return client.patch('/v1/channels/icon-thread', headers=_bearer(user,workspace), json={'network':workspace['id'],'icon':icon})
    assert change('vic','🚀').status_code == 403
    assert change('adam','🚀').status_code == 403
    assert change('mia','🚀').status_code == 200
    channel=db.execute(select(Channel).where(Channel.name=='icon-thread')).scalar_one()
    db.refresh(channel)
    assert channel.icon == '🚀'
    # Longer than an emoji and neither waves:<seed> nor a picture uploaded here (Pixel Team #31).
    assert change('mia','x'*33).status_code == 400
    assert change('mia','x'*301).status_code == 422
    assert change('mia',None).status_code == 200
    db.refresh(channel)
    assert channel.icon is None
