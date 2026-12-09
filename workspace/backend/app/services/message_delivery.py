"""Idempotent message delivery using the existing event primary key (no migration)."""

import hashlib

from sqlalchemy import text


def claim_delivery_key(db, material: str) -> None:
    lock_id = int.from_bytes(hashlib.sha256(material.encode()).digest()[:8], "big", signed=True)
    db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_id})
