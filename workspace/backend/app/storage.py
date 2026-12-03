# -*- coding: utf-8 -*-
"""
Pluggable file storage backends.

FILE_STORAGE_BACKEND=local  → LocalFileStore (default, saves to disk)
FILE_STORAGE_BACKEND=s3     → S3FileStore (production, saves to AWS S3 or,
                              with S3_ENDPOINT, an S3-compatible store; the
                              default whenever S3_ENDPOINT is set)
"""

import os
from pathlib import Path
from typing import BinaryIO, Protocol


class StoredSizeMismatch(OSError):
    """The object cannot supply the representation described by its record."""


class FileStore(Protocol):
    """Protocol for file blob storage."""

    def save(self, workspace_id: str, file_id: str, filename: str, data: bytes) -> str:
        """Save file data. Returns the storage key."""
        ...

    def read(self, storage_key: str) -> bytes:
        """Read file data by storage key."""
        ...

    def open_stream(self, storage_key: str, span: tuple[int, int] | None, expected_size: int | None = None) -> BinaryIO:
        """Open at the first requested byte. Caller limits reads to span and closes."""
        ...

    def delete(self, storage_key: str) -> None:
        """Delete file data by storage key."""
        ...

    def exists(self, storage_key: str) -> bool:
        """Check if file exists at storage key."""
        ...

    def save_artifact(self, sha256: str, filename: str, data: bytes) -> str:
        """Save an immutable registry artifact outside any workspace."""
        ...


class LocalFileStore:
    """Store files on the local filesystem."""

    def __init__(self, base_dir: str):
        self.base_dir = Path(base_dir)
        self.base_dir.mkdir(parents=True, exist_ok=True)

    def save(self, workspace_id: str, file_id: str, filename: str, data: bytes) -> str:
        # Reject filenames containing any directory component.
        # Path(x).name strips POSIX dirs, so if it differs from the input the
        # caller passed a path (e.g. "../../etc/passwd", "/etc/passwd",
        # "sub/file.txt"). Also reject Windows-style backslash separators
        # explicitly — they're not path separators on POSIX but can be on
        # Windows, so cross-platform we always treat them as disallowed.
        if "\\" in filename:
            raise ValueError(f"Filename must not contain directory components: {filename!r}")
        safe_filename = Path(filename).name
        if safe_filename != filename:
            raise ValueError(f"Filename must not contain directory components: {filename!r}")
        if not safe_filename or safe_filename in (".", ".."):
            raise ValueError(f"Invalid filename: {filename!r}")

        key = f"{workspace_id}/{file_id}/{safe_filename}"
        path = self.base_dir / key

        # Belt-and-suspenders: verify the resolved path stays inside base_dir.
        try:
            path.resolve().relative_to(self.base_dir.resolve())
        except ValueError:
            raise ValueError(f"Path traversal detected for filename: {filename!r}")

        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return key

    def save_artifact(self, sha256: str, filename: str, data: bytes) -> str:
        if not sha256 or len(sha256) != 64 or any(c not in "0123456789abcdef" for c in sha256):
            raise ValueError("Invalid artifact sha256")
        if "\\" in filename or Path(filename).name != filename or filename in ("", ".", ".."):
            raise ValueError(f"Invalid artifact filename: {filename!r}")
        key = f"registry/artifacts/sha256/{sha256[:2]}/{sha256}/{filename}"
        path = self.base_dir / key
        try:
            path.resolve().relative_to(self.base_dir.resolve())
        except ValueError:
            raise ValueError("Artifact path traversal detected")
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.read_bytes() != data:
            raise ValueError("Artifact digest collision")
        if not path.exists():
            path.write_bytes(data)
        return key

    def read(self, storage_key: str) -> bytes:
        path = self.base_dir / storage_key
        if not path.exists():
            raise FileNotFoundError(f"File not found: {storage_key}")
        return path.read_bytes()

    def open_stream(self, storage_key: str, span: tuple[int, int] | None, expected_size: int | None = None) -> BinaryIO:
        body = (self.base_dir / storage_key).open("rb")
        if expected_size is not None and os.fstat(body.fileno()).st_size != expected_size:
            body.close()
            raise StoredSizeMismatch(storage_key)
        if span:
            body.seek(span[0])
        return body

    def delete(self, storage_key: str) -> None:
        path = self.base_dir / storage_key
        if path.exists():
            path.unlink()

    def exists(self, storage_key: str) -> bool:
        return (self.base_dir / storage_key).exists()


class S3FileStore:
    """Store files in AWS S3, or an S3-compatible store (MinIO, RustFS)."""

    def __init__(
        self,
        bucket: str,
        region: str = "us-east-1",
        endpoint: str = "",
        access_key: str = "",
        secret_key: str = "",
    ):
        import boto3
        from botocore.config import Config

        self.bucket = bucket
        self.static_credentials = bool(access_key and secret_key)
        kwargs: dict = {"region_name": region}
        if endpoint:
            # Self-hosted S3 servers serve buckets by path, not as a subdomain.
            kwargs["endpoint_url"] = endpoint
            kwargs["config"] = Config(s3={"addressing_style": "path"})
        if access_key and secret_key:
            kwargs["aws_access_key_id"] = access_key
            kwargs["aws_secret_access_key"] = secret_key
        self.s3 = boto3.client("s3", **kwargs)

    def save(self, workspace_id: str, file_id: str, filename: str, data: bytes) -> str:
        key = f"{workspace_id}/{file_id}/{filename}"
        self.s3.put_object(Bucket=self.bucket, Key=key, Body=data)
        return key

    def save_artifact(self, sha256: str, filename: str, data: bytes) -> str:
        if not sha256 or len(sha256) != 64 or any(c not in "0123456789abcdef" for c in sha256):
            raise ValueError("Invalid artifact sha256")
        if "/" in filename or "\\" in filename or filename in ("", ".", ".."):
            raise ValueError(f"Invalid artifact filename: {filename!r}")
        key = f"registry/artifacts/sha256/{sha256[:2]}/{sha256}/{filename}"
        self.s3.put_object(Bucket=self.bucket, Key=key, Body=data)
        return key

    def read(self, storage_key: str) -> bytes:
        try:
            resp = self.s3.get_object(Bucket=self.bucket, Key=storage_key)
        except self.s3.exceptions.NoSuchKey:
            # Callers handle a missing file as LocalFileStore reports it.
            raise FileNotFoundError(f"File not found: {storage_key}")
        return resp["Body"].read()

    def open_stream(self, storage_key: str, span: tuple[int, int] | None, expected_size: int | None = None) -> BinaryIO:
        args = {"Range": f"bytes={span[0]}-{span[1]}"} if span else {}
        from botocore.exceptions import ClientError
        try:
            obj = self.s3.get_object(Bucket=self.bucket, Key=storage_key, **args)
        except self.s3.exceptions.NoSuchKey as exc:
            raise FileNotFoundError(storage_key) from exc
        except ClientError as exc:
            if span and expected_size is not None and exc.response.get("Error", {}).get("Code") == "InvalidRange":
                raise StoredSizeMismatch(storage_key) from exc
            raise
        if expected_size is not None:
            complete = (obj.get("ContentRange") == f"bytes {span[0]}-{span[1]}/{expected_size}" if span
                        else obj["ContentLength"] == expected_size)
            if not complete:
                obj["Body"].close()
                raise StoredSizeMismatch(storage_key)
        return obj["Body"]

    def delete(self, storage_key: str) -> None:
        self.s3.delete_object(Bucket=self.bucket, Key=storage_key)

    def exists(self, storage_key: str) -> bool:
        try:
            self.s3.head_object(Bucket=self.bucket, Key=storage_key)
            return True
        except Exception:
            return False


class FallbackFileStore:
    """Write to `primary`; read a file `primary` lacks from `fallback`.

    For moving files from the app's disk to S3 without a moment where old
    files are missing: new files go to S3, old ones are still read from the
    disk until they are copied (app.storage_copy) and the disk is gone.
    """

    def __init__(self, primary: FileStore, fallback: FileStore):
        self.primary = primary
        self.fallback = fallback

    def save(self, workspace_id: str, file_id: str, filename: str, data: bytes) -> str:
        return self.primary.save(workspace_id, file_id, filename, data)

    def save_artifact(self, sha256: str, filename: str, data: bytes) -> str:
        return self.primary.save_artifact(sha256, filename, data)

    def read(self, storage_key: str) -> bytes:
        try:
            return self.primary.read(storage_key)
        except FileNotFoundError:
            return self.fallback.read(storage_key)

    def open_stream(self, storage_key: str, span: tuple[int, int] | None, expected_size: int | None = None) -> BinaryIO:
        try:
            return self.primary.open_stream(storage_key, span, expected_size)
        except FileNotFoundError:
            return self.fallback.open_stream(storage_key, span, expected_size)

    def delete(self, storage_key: str) -> None:
        self.primary.delete(storage_key)
        self.fallback.delete(storage_key)

    def exists(self, storage_key: str) -> bool:
        return self.primary.exists(storage_key) or self.fallback.exists(storage_key)


_store: FileStore | None = None


def get_file_store() -> FileStore:
    """Get the configured file store singleton."""
    global _store
    if _store is not None:
        return _store

    from app.config import config

    if config.FILE_STORAGE_BACKEND == "s3":
        _store = S3FileStore(
            bucket=config.S3_BUCKET,
            region=config.S3_REGION,
            endpoint=config.S3_ENDPOINT,
            access_key=config.S3_ACCESS_KEY,
            secret_key=config.S3_SECRET_KEY,
        )
        # Files from before the move stay readable while a disk still holds them.
        local = Path(config.FILE_STORAGE_PATH)
        if local.is_dir() and any(local.iterdir()):
            _store = FallbackFileStore(_store, LocalFileStore(base_dir=str(local)))
    else:
        _store = LocalFileStore(base_dir=config.FILE_STORAGE_PATH)

    return _store
