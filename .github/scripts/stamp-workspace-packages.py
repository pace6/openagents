"""Give this deployment its own Debian package install layer, even for the same commit."""
from pathlib import Path
import uuid

Path("workspace/apt-build-id").write_text(f"{uuid.uuid4()}\n", encoding="ascii")
