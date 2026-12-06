"""Run the existing HTTP and hosted delivery sequences after a direct post."""

import asyncio

from starlette.background import BackgroundTasks

from app.boundary.conversations import event_payload


class HttpDirectMessageEffects:
    def notify(self, message):
        from app.routers.events import _notify_posted_people

        _notify_posted_people(message.network_id, event_payload(message))

    def deliver(self, posted):
        from app.routers.events import _publish_event_snapshot, _schedule_event_fanout, _schedule_message_followups

        message = posted.message
        snapshot = event_payload(message)
        _publish_event_snapshot(message.network_id, snapshot, posted.notices)
        tasks = BackgroundTasks()
        _schedule_event_fanout(tasks, message.network_id, snapshot)
        _schedule_message_followups(tasks, message.network_id, snapshot)
        asyncio.run(tasks())


class HostedDirectMessageEffects:
    def notify(self, message):
        from app.services.cloud_agent import _notify_cloud_reply

        _notify_cloud_reply(message.network_id, event_payload(message))

    def deliver(self, posted):
        from app.services.cloud_agent import _deliver_cloud_reply

        message = posted.message
        asyncio.run(_deliver_cloud_reply(message.network_id, event_payload(message)))
