"""Idempotent message delivery using the existing event primary key (no migration)."""

from dataclasses import dataclass
import hashlib
import json
import uuid

from sqlalchemy import text

from app.services.event_store import EventStore, ReceiptId, Service


@dataclass(frozen=True)
class DeliveryIdentity:
    message_id: str
    fingerprint: str
    lock_id: int


def describe_delivery(workspace_id, message, key) -> DeliveryIdentity:
    identity = json.dumps([workspace_id, message.source, str(key)], separators=(",", ":"))
    message_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "openagents:message-delivery:" + identity))
    metadata = {k: v for k, v in (message.metadata or {}).items()
                if k not in ("session_id", "_delivery_hash")}
    fingerprint = hashlib.sha256(json.dumps(
        [message.type, message.target, message.payload, metadata, message.visibility],
        sort_keys=True, separators=(",", ":"), default=str,
    ).encode()).hexdigest()
    lock_id = int.from_bytes(hashlib.sha256(identity.encode()).digest()[:8], "big", signed=True)
    return DeliveryIdentity(message_id, fingerprint, lock_id)


def find_delivery(db, workspace_id, identity, *, claim=False):
    if claim and db.get_bind().dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": identity.lock_id})
    existing = EventStore(db, workspace_id, Service()).get_events(
        ReceiptId(identity.message_id),
    ).get(identity.message_id)
    if existing and (existing.metadata_ or {}).get("_delivery_hash") != identity.fingerprint:
        raise ValueError("Idempotency key already used for a different message")
    return existing


def prepare_delivery(db, event, key):
    """Lock an authenticated delivery through commit and return any existing receipt."""
    identity = describe_delivery(event.network, event, key)
    event.id = identity.message_id
    existing = find_delivery(db, event.network, identity, claim=True)
    event.metadata["_delivery_hash"] = identity.fingerprint
    return existing
