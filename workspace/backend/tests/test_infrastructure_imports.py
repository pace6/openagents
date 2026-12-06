import subprocess
import sys
from pathlib import Path


def test_direct_message_adapters_do_not_load_boundary_or_routers():
    program = """\
import sys

import app.infrastructure.direct_message_effects
import app.infrastructure.postgres.conversations
import app.infrastructure.postgres.direct_messages

assert {"app.services.agent_sessions", "app.services.guest_identity",
        "app.services.service_request_gate"} <= sys.modules.keys()
unexpected = sorted(name for name in sys.modules if
                    name.split(".")[:2] in (["app", "boundary"], ["app", "routers"]))
assert not unexpected, unexpected
"""
    result = subprocess.run(
        [sys.executable, "-B", "-c", program],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr or result.stdout
