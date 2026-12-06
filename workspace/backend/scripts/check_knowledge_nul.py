"""Read-only e108 preflight. Run with the pre-e108 Workspace's DB and file store.

Can be piped to Python on the old image, with the backend on PYTHONPATH.
Reports entry IDs only. A nonzero exit means the contents need checking.
"""

from pathlib import Path

from sqlalchemy import create_engine, text

from app.config import config
from app.storage import get_file_store


def scan_legacy_bodies(rows, accept=None):
    """Classify the legacy bodies identically for e108 and its read-only preflight."""
    keyed_count = sum(bool(key) for _, key in rows)
    if keyed_count and config.FILE_STORAGE_BACKEND != "s3":
        try:
            mounted = Path(config.FILE_STORAGE_PATH).is_dir()
        except OSError:
            mounted = False
        if not mounted:
            return [], ["The configured local knowledge file store path is missing or is not a readable directory"]

    nul_ids, invalid_ids, unreadable_ids, missing_ids = [], [], [], []
    for entry_id, key in rows:
        was_missing = False
        try:
            raw = get_file_store().read(key) if key else b""
        except FileNotFoundError:
            missing_ids.append(entry_id)
            raw = b""
            was_missing = True
        except Exception:
            unreadable_ids.append(entry_id)
            continue
        has_nul = b"\x00" in raw
        if has_nul:
            nul_ids.append(entry_id)
        try:
            content = raw.decode("utf-8")
        except UnicodeDecodeError:
            invalid_ids.append(entry_id)
            continue
        if accept is not None and not has_nul:
            accept(entry_id, content, was_missing)

    failures = []
    if keyed_count and len(missing_ids) == keyed_count:
        failures.append("The configured legacy knowledge file store looks absent: none of the keyed entries can be found")
    for label, ids in (
        ("Knowledge bodies containing NUL (U+0000)", nul_ids),
        ("Knowledge bodies with invalid UTF-8", invalid_ids),
        ("Unreadable legacy knowledge bodies", unreadable_ids),
    ):
        if ids:
            failures.append(f"{label}: {', '.join(ids)}")
    return missing_ids, failures


def main() -> int:
    engine = create_engine(config.DATABASE_URL)
    with engine.connect().execution_options(postgresql_readonly=True) as db:
        rows = db.execute(text("""
            SELECT id, storage_key FROM knowledge_entries
            WHERE storage_key IS NOT NULL AND storage_key <> '' ORDER BY id
        """)).all()
        missing_ids, failures = scan_legacy_bodies(rows)
    print(f"Checked {len(rows)} legacy file-backed knowledge entries.")
    for failure in failures:
        print(failure)
    if missing_ids:
        hint = " (will migrate as empty)" if len(missing_ids) < len(rows) else ""
        print(f"Missing legacy knowledge bodies{hint}: " + ", ".join(missing_ids))
    if not failures:
        print("No bodies that e108 would refuse.")
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
