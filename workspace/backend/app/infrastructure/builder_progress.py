"""Send a coding worker's progress line to Erawan's control plane (routers/erawan_builder.py)."""

import httpx

from app.business.workspace_clients import BuilderProgressLine


class HttpBuilderProgress:
    def send(self, url: str, key: str, progress: BuilderProgressLine) -> None:
        httpx.post(url, timeout=5.0,
                   headers={"Authorization": f"Bearer {key}"},
                   json={"channel": progress.channel, "agent": progress.agent, "text": progress.text})
