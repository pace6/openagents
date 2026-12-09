"""SQLite cases set aside when the app code dropped its SQLite support (#139).

Each entry maps a test id to the app place it broke on. The case is skipped with
reason "sqlite-removed: <place>". It comes back as a unit test when its scenario
moves to three tiers; then its entry is deleted here.
"""

SQLITE_REMOVED = {}
