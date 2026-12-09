"""Identify a sender's delivery and check whether a retry matches it."""

import hashlib
import json
import uuid


class DeliveryConflict(ValueError):
    pass


def delivery_key_material(workspace: str, source: str, key: str) -> str:
    return json.dumps([workspace, source, str(key)], separators=(",", ":"))


def delivery_id(workspace: str, source: str, key: str) -> str:
    material = delivery_key_material(workspace, source, key)
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "openagents:message-delivery:" + material))


def delivery_fingerprint(message) -> str:
    metadata = {k: v for k, v in (message.metadata or {}).items()
                if k not in ("session_id", "_delivery_hash")}
    return hashlib.sha256(json.dumps(
        [message.type, message.target, message.payload, metadata, message.visibility],
        sort_keys=True, separators=(",", ":"), default=str,
    ).encode()).hexdigest()


def check_delivery_fingerprint(saved_metadata: dict | None, fingerprint: str) -> None:
    if (saved_metadata or {}).get("_delivery_hash") != fingerprint:
        raise DeliveryConflict("Idempotency key already used for a different message")
