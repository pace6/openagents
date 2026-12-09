"""The picture strings rooms, people and bots carry (see services/pictures.py)."""

import re

_SEED = r"[^\s]{1,64}"
WAVES = re.compile(rf"^waves:{_SEED}$")
BEAM = re.compile(rf"^beam:{_SEED}$")
