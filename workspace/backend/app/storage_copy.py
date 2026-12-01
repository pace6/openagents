# -*- coding: utf-8 -*-
"""Copy the files on the local disk into the S3 store, under the same keys.

    python -m app.storage_copy [--dry-run]

For moving a Workspace's uploads off its disk (README-erawan.md, Files). Reads
FILE_STORAGE_PATH and writes to the bucket the S3_* settings name. A key the
bucket already holds is left alone, so running it twice is safe; it never
deletes anything on either side. On Erawan, with the disk mounted read-only:

    erawan run --component web pixelteam-workspace python -m app.storage_copy
"""

import argparse
import sys
from pathlib import Path

from app.config import config
from app.storage import S3FileStore


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="count, copy nothing")
    args = parser.parse_args()

    root = Path(config.FILE_STORAGE_PATH)
    if not root.is_dir():
        print(f"no directory at {root}: nothing to copy")
        return 0
    if not (config.S3_BUCKET and config.S3_ENDPOINT):
        print("S3_ENDPOINT and S3_BUCKET are not set (add the `storage` add-on)", file=sys.stderr)
        return 1

    store = S3FileStore(
        bucket=config.S3_BUCKET,
        region=config.S3_REGION,
        endpoint=config.S3_ENDPOINT,
        access_key=config.S3_ACCESS_KEY,
        secret_key=config.S3_SECRET_KEY,
    )

    copied = skipped = failed = 0
    size = 0
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        key = path.relative_to(root).as_posix()
        if store.exists(key):
            skipped += 1
            continue
        if args.dry_run:
            copied += 1
            size += path.stat().st_size
            continue
        try:
            data = path.read_bytes()
            store.s3.put_object(Bucket=store.bucket, Key=key, Body=data)
            copied += 1
            size += len(data)
        except Exception as exc:  # keep going; the count says what is left
            failed += 1
            print(f"failed: {key}: {exc}", file=sys.stderr)

    verb = "would copy" if args.dry_run else "copied"
    print(f"{verb} {copied} file(s), {size} bytes; already there {skipped}; failed {failed}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
