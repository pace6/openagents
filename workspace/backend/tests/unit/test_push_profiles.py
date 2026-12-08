from app.services.push import sender_fields


def test_system_notification_has_no_sender_fields():
    assert sender_fields(None, "workspace", "system:routine") == {}
