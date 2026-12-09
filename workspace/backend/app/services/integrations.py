# -*- coding: utf-8 -*-
"""Platform API helpers and the legacy bridge entry points."""

import hashlib
import logging
from datetime import datetime, timezone
from typing import Optional

import httpx
from sqlalchemy import select

from app import cache
from app.business.bridges import (
    BridgedMessage, NamedSender, RelayMessage, _display_name as _display_name, channel_name_for as channel_name_for,
    conversation_key as conversation_key, parse_channel_name as parse_channel_name,
    split_conversation_key as split_conversation_key,
)
from app.database import SessionLocal
from app.models import IntegrationBinding

logger = logging.getLogger(__name__)


# Telegram hard limit is 4096 chars/message; we chunk up to 3 messages.
_TELEGRAM_CHUNK = 4000
_TELEGRAM_MAX_CHUNKS = 3
# Slack's hard limit is ~40k; stay well under it.
_SLACK_MAX_CHARS = 12000


def _seen_before(key: str) -> bool:
    """Best-effort webhook dedupe via Redis (platforms retry on slow acks).

    Not atomic (GET then SET) — a duplicate slipping through under a race is
    acceptable; with Redis down we process everything rather than nothing.
    """
    full = "integr:dedupe:" + key
    if cache.get_bytes(full) is not None:
        return True
    cache.set_bytes(full, b"1", ttl_seconds=600.0)
    return False


def _record_binding_result(binding_id: str, error: Optional[str]) -> None:
    """Persist last_event_at / last_error on the binding (own session)."""
    db = SessionLocal()
    try:
        binding = db.get(IntegrationBinding, binding_id)
        if binding is None:
            return
        binding.last_event_at = datetime.now(timezone.utc)
        binding.last_error = error[:500] if error else None
        db.commit()
    except Exception:
        logger.exception("integrations: failed to record result for %s", binding_id)
    finally:
        db.close()


def bind_bridge_entries(receive, relay):
    global _receive_bridge, _relay_bridge
    _receive_bridge, _relay_bridge = receive, relay


def ingest_external_message(binding_id: str, external_chat_id: str, chat_title: str,
                            sender_name: str, text: str, external_meta: Optional[dict] = None) -> None:
    _receive_bridge(BridgedMessage(
        binding_id, external_chat_id, NamedSender(sender_name, chat_title), text, external_meta or {},
    ))


def resolve_binding_for_channel(
    workspace_id: str, channel_name: str,
) -> Optional[tuple[IntegrationBinding, str]]:
    """The active binding an ``ext-…`` channel is bridged through.

    Returns ``(binding, external_chat_id)`` or ``None`` when the channel is
    not a bridged one, the binding is gone/disabled, or the lookup failed.
    Opens its own session (callers are background tasks) and never raises —
    a DB blip here must not surface into the request that scheduled the work.
    Shared by :func:`relay_for_event` and the browser-preview poster.
    """
    parsed = parse_channel_name(channel_name or "")
    if parsed is None:
        return None
    platform, binding8, chat_id = parsed
    db = SessionLocal()
    try:
        bindings = db.execute(
            select(IntegrationBinding).where(
                IntegrationBinding.workspace_id == workspace_id,
                IntegrationBinding.platform == platform,
                IntegrationBinding.status == "active",
            )
        ).scalars().all()
        binding = next((b for b in bindings if str(b.id)[:8] == binding8), None)
    except Exception:
        logger.exception("integrations: binding lookup failed for %s", channel_name)
        return None
    finally:
        db.close()
    if binding is None:
        return None
    return binding, chat_id


def relay_for_event(workspace_id: str, event: dict) -> None:
    _relay_bridge(RelayMessage(
        workspace_id, event.get("type"), event.get("source"), event.get("target"),
        event.get("payload"), event.get("metadata"),
    ))


def _send_telegram(bot_token: str, chat_id: str, sender: str, content: str) -> None:
    text = f"{sender}:\n{content}"
    chunks = [text[i:i + _TELEGRAM_CHUNK] for i in range(0, len(text), _TELEGRAM_CHUNK)]
    if len(chunks) > _TELEGRAM_MAX_CHUNKS:
        chunks = chunks[:_TELEGRAM_MAX_CHUNKS]
        chunks[-1] += "\n… (truncated)"
    with httpx.Client(timeout=15.0) as client:
        for chunk in chunks:
            resp = client.post(
                f"https://api.telegram.org/bot{bot_token}/sendMessage",
                json={"chat_id": chat_id, "text": chunk},
            )
            data = resp.json()
            if not data.get("ok"):
                raise RuntimeError(f"telegram sendMessage: {data.get('description', resp.status_code)}")


def _send_slack(bot_token: str, channel_id: str, sender: str, content: str,
                is_agent: bool, thread_ts: Optional[str] = None) -> None:
    if len(content) > _SLACK_MAX_CHARS:
        content = content[:_SLACK_MAX_CHARS] + "\n… (truncated)"
    headers = {"Authorization": f"Bearer {bot_token}"}
    thread = {"thread_ts": thread_ts} if thread_ts else {}
    body = {"channel": channel_id, "text": content, "username": sender, **thread}
    with httpx.Client(timeout=15.0) as client:
        resp = client.post("https://slack.com/api/chat.postMessage", headers=headers, json=body)
        data = resp.json()
        if data.get("ok"):
            return
        if data.get("error") == "missing_scope":
            # No chat:write.customize — post under the app's own identity
            # with the sender name inlined instead.
            fallback = {"channel": channel_id, "text": f"*{sender}*: {content}", **thread}
            resp = client.post("https://slack.com/api/chat.postMessage", headers=headers, json=fallback)
            data = resp.json()
            if data.get("ok"):
                return
        raise RuntimeError(f"slack chat.postMessage: {data.get('error', resp.status_code)}")


def slack_post_blocks(bot_token: str, channel_id: str, text: str, blocks: list,
                      thread_ts: Optional[str] = None) -> dict:
    """``chat.postMessage`` with a Block Kit body (``text`` is the notification
    fallback). Returns the Slack response; raises RuntimeError on ``ok: false``."""
    body: dict = {
        "channel": channel_id,
        "text": text,
        "blocks": blocks,
        "unfurl_links": False,
        "unfurl_media": False,
    }
    if thread_ts:
        body["thread_ts"] = thread_ts
    with httpx.Client(timeout=15.0) as client:
        resp = client.post(
            "https://slack.com/api/chat.postMessage",
            headers={"Authorization": f"Bearer {bot_token}"},
            json=body,
        )
        data = resp.json()
    if not data.get("ok"):
        raise RuntimeError(f"slack chat.postMessage: {data.get('error', resp.status_code)}")
    return data


def slack_upload_file(bot_token: str, channel_id: str, content: bytes, *,
                      filename: str, title: str, initial_comment: str,
                      thread_ts: Optional[str] = None,
                      content_type: str = "image/png") -> dict:
    """Share a file into a Slack conversation via the external-upload flow
    (``files.upload`` is retired): ``files.getUploadURLExternal`` → POST the
    bytes to the returned URL → ``files.completeUploadExternal`` with the
    channel + comment. Needs the ``files:write`` scope; a token without it
    fails at step 1 with ``missing_scope`` (raised as RuntimeError so the
    caller can fall back to a plain message). Returns the completion response.
    """
    headers = {"Authorization": f"Bearer {bot_token}"}
    with httpx.Client(timeout=30.0) as client:
        resp = client.get(
            "https://slack.com/api/files.getUploadURLExternal",
            headers=headers,
            params={"filename": filename, "length": len(content)},
        )
        data = resp.json()
        if not data.get("ok") or not data.get("upload_url") or not data.get("file_id"):
            raise RuntimeError(
                f"slack files.getUploadURLExternal: {data.get('error', resp.status_code)}"
            )
        upload_url, file_id = data["upload_url"], data["file_id"]

        up = client.post(upload_url, files={"file": (filename, content, content_type)})
        if up.status_code // 100 != 2:
            raise RuntimeError(f"slack upload_url: HTTP {up.status_code}")

        complete: dict = {
            "files": [{"id": file_id, "title": title}],
            "channel_id": channel_id,
            "initial_comment": initial_comment,
        }
        if thread_ts:
            complete["thread_ts"] = thread_ts
        resp = client.post(
            "https://slack.com/api/files.completeUploadExternal",
            headers=headers,
            json=complete,
        )
        data = resp.json()
    if not data.get("ok"):
        raise RuntimeError(f"slack files.completeUploadExternal: {data.get('error', resp.status_code)}")
    return data


# ---------------------------------------------------------------------------
# Platform API helpers used by the router (validation / webhook management)
# ---------------------------------------------------------------------------

def telegram_get_me(bot_token: str) -> dict:
    with httpx.Client(timeout=15.0) as client:
        resp = client.get(f"https://api.telegram.org/bot{bot_token}/getMe")
        data = resp.json()
    if not data.get("ok"):
        raise ValueError(f"Telegram rejected the bot token: {data.get('description', 'getMe failed')}")
    return data["result"]


def telegram_set_webhook(bot_token: str, url: str, secret: str) -> None:
    with httpx.Client(timeout=15.0) as client:
        resp = client.post(
            f"https://api.telegram.org/bot{bot_token}/setWebhook",
            json={"url": url, "secret_token": secret, "allowed_updates": ["message"]},
        )
        data = resp.json()
    if not data.get("ok"):
        raise ValueError(f"Telegram setWebhook failed: {data.get('description', 'unknown error')}")


def telegram_delete_webhook(bot_token: str) -> None:
    try:
        with httpx.Client(timeout=15.0) as client:
            client.post(f"https://api.telegram.org/bot{bot_token}/deleteWebhook")
    except Exception:
        logger.warning("integrations: deleteWebhook failed", exc_info=True)


def slack_oauth_access(code: str) -> dict:
    """Exchange an OAuth code for a bot token (official Slack app install)."""
    from app.config import config
    with httpx.Client(timeout=15.0) as client:
        resp = client.post(
            "https://slack.com/api/oauth.v2.access",
            data={
                "client_id": config.SLACK_CLIENT_ID,
                "client_secret": config.SLACK_CLIENT_SECRET,
                "code": code,
            },
        )
        data = resp.json()
    if not data.get("ok"):
        raise ValueError(f"Slack OAuth failed: {data.get('error', 'oauth.v2.access failed')}")
    return data


def slack_auth_test(bot_token: str) -> dict:
    with httpx.Client(timeout=15.0) as client:
        resp = client.post(
            "https://slack.com/api/auth.test",
            headers={"Authorization": f"Bearer {bot_token}"},
        )
        data = resp.json()
    if not data.get("ok"):
        raise ValueError(f"Slack rejected the bot token: {data.get('error', 'auth.test failed')}")
    return data


# ---------------------------------------------------------------------------
# Lark / Feishu
# ---------------------------------------------------------------------------
#
# Column mapping for platform="lark" (reuses the Slack/Telegram columns —
# no schema change needed):
#   bot_token       → App Secret
#   signing_secret  → event Verification Token
#   webhook_secret  → event Encrypt Key (optional; AES-256-CBC when set)
#   config          → {appId, domain ("feishu"|"lark"), botName, botOpenId}

LARK_DOMAINS = {
    "feishu": "https://open.feishu.cn",
    "lark": "https://open.larksuite.com",
}

# Lark's hard cap on a text message is ~150KB; stay far under it.
_LARK_MAX_CHARS = 20000


def lark_tenant_token(binding_id: str, app_id: str, app_secret: str, domain: str) -> str:
    """tenant_access_token for API calls, cached in Redis (~2h validity)."""
    cache_key = f"integr:larktok:{binding_id}"
    cached = cache.get_bytes(cache_key)
    if cached:
        return cached.decode("utf-8")
    base = LARK_DOMAINS.get(domain, LARK_DOMAINS["feishu"])
    with httpx.Client(timeout=15.0) as client:
        resp = client.post(
            f"{base}/open-apis/auth/v3/tenant_access_token/internal",
            json={"app_id": app_id, "app_secret": app_secret},
        )
        data = resp.json()
    if data.get("code") != 0 or not data.get("tenant_access_token"):
        raise ValueError(f"Lark auth failed: {data.get('msg', 'tenant_access_token error')}")
    token = data["tenant_access_token"]
    expire = int(data.get("expire") or 3600)
    cache.set_bytes(cache_key, token.encode("utf-8"), ttl_seconds=max(60, expire - 300))
    return token


def lark_validate_app(app_id: str, app_secret: str) -> tuple[str, dict]:
    """Validate credentials and detect the API domain.

    A Feishu (China) app's credentials only work on open.feishu.cn and a Lark
    (international) app's only on open.larksuite.com, so trying both is a
    reliable domain probe. Returns (domain, bot_info).
    """
    last_error: Optional[Exception] = None
    for domain, base in LARK_DOMAINS.items():
        try:
            with httpx.Client(timeout=15.0) as client:
                resp = client.post(
                    f"{base}/open-apis/auth/v3/tenant_access_token/internal",
                    json={"app_id": app_id, "app_secret": app_secret},
                )
                data = resp.json()
                if data.get("code") != 0:
                    last_error = ValueError(data.get("msg", "auth failed"))
                    continue
                token = data["tenant_access_token"]
                bot = client.get(
                    f"{base}/open-apis/bot/v3/info",
                    headers={"Authorization": f"Bearer {token}"},
                ).json()
            if bot.get("code") != 0:
                last_error = ValueError(bot.get("msg", "bot/v3/info failed — is the Bot capability enabled?"))
                continue
            return domain, bot.get("bot") or {}
        except ValueError as exc:
            last_error = exc
        except Exception as exc:  # network trouble on this domain — try the other
            last_error = exc
    raise ValueError(f"Lark/Feishu rejected the app credentials: {last_error}")


def lark_decrypt(encrypt_key: str, encrypted_b64: str) -> dict:
    """Decrypt a Lark encrypted event: AES-256-CBC, key=SHA256(encrypt_key),
    IV = first 16 bytes of the decoded payload, PKCS7 padding."""
    import base64
    import json as _json
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    data = base64.b64decode(encrypted_b64)
    key = hashlib.sha256(encrypt_key.encode("utf-8")).digest()
    decryptor = Cipher(algorithms.AES(key), modes.CBC(data[:16])).decryptor()
    plain = decryptor.update(data[16:]) + decryptor.finalize()
    plain = plain[: -plain[-1]]  # strip PKCS7 padding
    return _json.loads(plain.decode("utf-8"))


def _send_lark(binding, chat_id: str, sender: str, content: str,
               root_message_id: Optional[str] = None) -> None:
    import json as _json
    cfg = binding.config or {}
    app_id = cfg.get("appId")
    domain = cfg.get("domain", "feishu")
    if not app_id:
        raise RuntimeError("lark binding missing appId")
    token = lark_tenant_token(str(binding.id), app_id, binding.bot_token, domain)
    text = f"{sender}:\n{content}"
    if len(text) > _LARK_MAX_CHARS:
        text = text[:_LARK_MAX_CHARS] + "\n… (truncated)"
    base = LARK_DOMAINS.get(domain, LARK_DOMAINS["feishu"])
    body = {"msg_type": "text", "content": _json.dumps({"text": text})}
    with httpx.Client(timeout=15.0) as client:
        if root_message_id:
            # Answer inside the topic the conversation started in.
            resp = client.post(
                f"{base}/open-apis/im/v1/messages/{root_message_id}/reply",
                headers={"Authorization": f"Bearer {token}"},
                json={**body, "reply_in_thread": True},
            )
        else:
            resp = client.post(
                f"{base}/open-apis/im/v1/messages",
                params={"receive_id_type": "chat_id"},
                headers={"Authorization": f"Bearer {token}"},
                json={"receive_id": chat_id, **body},
            )
        data = resp.json()
    if data.get("code") != 0:
        raise RuntimeError(f"lark im/v1/messages: {data.get('msg', resp.status_code)}")


def lark_user_display_name(binding, open_id: str) -> str:
    """Resolve an open_id to a name (needs a contact scope; falls back to a
    short anonymous handle without it). Redis-cached for 1h."""
    cache_key = f"integr:larkuser:{open_id}"
    cached = cache.get_bytes(cache_key)
    if cached:
        return cached.decode("utf-8", "replace")
    name = f"user-{open_id[-6:]}"
    try:
        cfg = binding.config or {}
        token = lark_tenant_token(
            str(binding.id), cfg.get("appId"), binding.bot_token, cfg.get("domain", "feishu")
        )
        base = LARK_DOMAINS.get(cfg.get("domain", "feishu"), LARK_DOMAINS["feishu"])
        with httpx.Client(timeout=10.0) as client:
            resp = client.get(
                f"{base}/open-apis/contact/v3/users/{open_id}",
                params={"user_id_type": "open_id"},
                headers={"Authorization": f"Bearer {token}"},
            )
            data = resp.json()
        if data.get("code") == 0:
            user = (data.get("data") or {}).get("user") or {}
            name = user.get("name") or name
    except Exception:
        logger.debug("integrations: lark user lookup failed for %s", open_id, exc_info=True)
    cache.set_bytes(cache_key, name.encode("utf-8"), ttl_seconds=3600.0)
    return name


def slack_user_display_name(bot_token: str, user_id: str) -> str:
    """Resolve a Slack user id to a display name, cached in Redis for 1h."""
    cache_key = f"integr:slackuser:{user_id}"
    cached = cache.get_bytes(cache_key)
    if cached:
        return cached.decode("utf-8", "replace")
    name = user_id
    try:
        with httpx.Client(timeout=10.0) as client:
            resp = client.get(
                "https://slack.com/api/users.info",
                headers={"Authorization": f"Bearer {bot_token}"},
                params={"user": user_id},
            )
            data = resp.json()
        if data.get("ok"):
            profile = (data.get("user") or {}).get("profile") or {}
            name = (
                profile.get("display_name")
                or profile.get("real_name")
                or (data.get("user") or {}).get("name")
                or user_id
            )
    except Exception:
        logger.debug("integrations: users.info failed for %s", user_id, exc_info=True)
    cache.set_bytes(cache_key, name.encode("utf-8"), ttl_seconds=3600.0)
    return name
