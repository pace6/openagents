"""Masks keys and tokens in a bot's progress text before it is stored.

A connector posts each tool call as a status line (`Bash › curl -H
"Authorization: Bearer …"`) and its reasoning as thinking text, both as the
model wrote them. Everyone in the room reads those lines, on the web and on the
phone, and they are kept in the event log, so a key a bot typed into a command
would sit there in the clear. The patterns follow the connector's own
`redactSecrets` (packages/agent-connector/src/adapters/utils.js), which only
ever ran on its error messages.

Only progress is masked: a bot's answer is what it chose to say, and masking
it would rewrite code people asked for.
"""

import re

PROGRESS_TYPES = ("status", "thinking")

_KEY_NAMES = r"authorization|api[_-]?key|x-api-key|access[_-]?token|token|secret|password|passwd"

_RULES: list[tuple[re.Pattern, object]] = [
    # scheme://user:password@host, and scheme://token@host.
    (re.compile(r"(\b[a-z][a-z0-9+.-]*://)[^/\s@?#]+@", re.I), r"\1[REDACTED]@"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{6,}"), "sk-[REDACTED]"),
    (re.compile(r"\b(?:github_pat|gh[pousr])_[A-Za-z0-9_]{10,}"), "[REDACTED_TOKEN]"),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{8,}"), "[REDACTED_TOKEN]"),
    (re.compile(r"\berw_[a-z]{2,4}_[A-Za-z0-9_-]{8,}"), "[REDACTED_TOKEN]"),
    (re.compile(r"\bAKIA[0-9A-Z]{12,}"), "[REDACTED_KEY]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}"), "[REDACTED_JWT]"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{30,}"), "[REDACTED_KEY]"),
    (re.compile(r"\bya29\.[0-9A-Za-z_-]{20,}"), "[REDACTED_TOKEN]"),
    # NAME=value in a shell line or .env: OPENROUTER_API_KEY=…, DB_PASSWORD="…".
    (re.compile(r"\b([A-Z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIALS?)[A-Z0-9_]*)=(\"[^\"]*\"|'[^']*'|[^\s\"';&|]+)"),
     lambda m: f"{m.group(1)}=[REDACTED]" if m.group(2) not in ('""', "''") else m.group(0)),
    # key: value, key=value, "key": "value". An Authorization value is
    # "<scheme> <credential>", so the scheme word is kept and the
    # credential behind it masked. The separator must hold ':' or '=', so
    # prose ("the token limit", "password is wrong") stays as written.
    (re.compile(rf"({_KEY_NAMES})([\"']?[ \t]*[:=][ \t\"']*)((?:bearer|basic|token)[ \t]+)?([^\s\"',}}]+)", re.I),
     lambda m: f"{m.group(1)}{m.group(2)}{m.group(3) or ''}[REDACTED]"),
    # A bare "Bearer <credential>", as in curl -H "Authorization: Bearer …"
    # already caught above, or a header built some other way.
    (re.compile(r"\b(bearer)[ \t]+(?!\[REDACTED)[A-Za-z0-9._~+/=-]{8,}", re.I), r"\1 [REDACTED]"),
    (re.compile(r"\b(basic)[ \t]+(?:[A-Za-z0-9+/]{16,}={0,2}|[A-Za-z0-9+/]{4,}={1,2})", re.I), r"\1 [REDACTED]"),
    (re.compile(r"([?&](?:api[_-]?key|key|token|access_token|secret)=)[^&\s\"']+", re.I), r"\1[REDACTED]"),
    # A long random run: upper, lower and digits all in it, so long names
    # (mcp__openagents-workspace__workspace_status, file slugs) stay.
    (re.compile(r"\b(?=[A-Za-z0-9_-]*[0-9])(?=[A-Za-z0-9_-]*[a-z])(?=[A-Za-z0-9_-]*[A-Z])[A-Za-z0-9_-]{40,}\b"), "[REDACTED]"),
    (re.compile(r"\b[0-9a-f]{32,}(?:\.[A-Za-z0-9]{8,})?\b", re.I), "[REDACTED]"),
]


def redact_secrets(text: str) -> str:
    """`text` with anything shaped like a key, token or password masked."""
    for pattern, replacement in _RULES:
        text = pattern.sub(replacement, text)
    return text


def progress_without_secrets(payload):
    """A message payload whose progress text carries no secret; the same object when none did."""
    if not isinstance(payload, dict) or payload.get("message_type") not in PROGRESS_TYPES:
        return payload
    content = payload.get("content")
    if not isinstance(content, str):
        return payload
    cleaned = redact_secrets(content)
    return payload if cleaned == content else {**payload, "content": cleaned}
