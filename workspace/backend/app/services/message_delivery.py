"""Idempotent message delivery using the existing event primary key (no migration)."""

from dataclasses import dataclass
import hashlib

from sqlalchemy import text

from app.business.message_delivery import (
    check_delivery_fingerprint, delivery_fingerprint, delivery_id, delivery_key_material,
)
from app.services.event_store import EventStore, ReceiptId, Service


@dataclass(frozen=True)
class DeliveryIdentity:
    message_id: str
    fingerprint: str
    key_material: str


def describe_delivery(workspace_id, message, key) -> DeliveryIdentity:
    return DeliveryIdentity(
        delivery_id(workspace_id, message.source, key),
        delivery_fingerprint(message),
        delivery_key_material(workspace_id, message.source, key),
    )


def claim_delivery_key(db, material: str) -> None:
    lock_id = int.from_bytes(hashlib.sha256(material.encode()).digest()[:8], "big", signed=True)
    db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_id})


def find_delivery(db, workspace_id, identity, *, claim=False):
    if claim:
        claim_delivery_key(db, identity.key_material)
    existing = EventStore(db, workspace_id, Service()).get_events(
        ReceiptId(identity.message_id),
    ).get(identity.message_id)
    if existing is not None:
        check_delivery_fingerprint(existing.metadata_, identity.fingerprint)
    return existing


def prepare_delivery(db, event, key):
    """Lock an authenticated delivery through commit and return any existing receipt."""
    identity = describe_delivery(event.network, event, key)
    event.id = identity.message_id
    existing = find_delivery(db, event.network, identity, claim=True)
    event.metadata["_delivery_hash"] = identity.fingerprint
    return existing
