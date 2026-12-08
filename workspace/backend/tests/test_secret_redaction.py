"""A bot's progress lines are stored with keys and tokens masked."""

import pytest

from app.services.message_attachments import payload_without_credentials
from app.services.secret_redaction import redact_secrets

# Shaped like real credentials, built at run time so no scanner takes them for one.
GH = "ghp_" + "a1B2c3D4e5" * 4
SK = "sk-or-v1-" + "0123456789abcdef" * 4
JWT = "eyJhbGciOiJIUzI1NiJ9." + "eyJzdWIiOiIxMjMifQ" + ".abcdefghijkl"
ERW = "erw_at_" + "Xy9" * 8


@pytest.mark.parametrize("line, secret", [
    (f'Bash › curl -H "Authorization: Bearer {JWT}" https://api.example.com', JWT),
    (f"Bash › curl -H 'Authorization: token {GH}' https://api.github.com", GH),
    (f"Bash › export OPENROUTER_API_KEY={SK}", SK),
    ('Bash › DB_PASSWORD="hunter2hunter2" npm start', "hunter2hunter2"),
    ("Bash › psql postgres://app:s3cretpass@db.internal:5432/app", "s3cretpass"),
    (f"Bash › erawan login --token {ERW}", ERW),
    ("WebFetch › https://api.example.com/v1/items?api_key=abcd1234efgh&limit=5", "abcd1234efgh"),
    ('Write › {"api_key": "plainvalue123"}', "plainvalue123"),
])
def test_masks_the_secret(line, secret):
    out = redact_secrets(line)
    assert secret not in out
    assert "REDACTED" in out


@pytest.mark.parametrize("line", [
    "Read › /Users/me/app/src/lib/agent-steps.ts",
    "The token limit is close, so I will summarise the file first.",
    "The password is wrong in the test fixture; I will fix the test.",
    "Bash › npm run typecheck",
    "Grep › secretValues",
])
def test_leaves_ordinary_text(line):
    assert redact_secrets(line) == line


def test_a_status_line_is_stored_masked():
    payload = {"message_type": "status", "content": f"Bash › gh auth login --with-token {GH}"}
    stored = payload_without_credentials(payload)
    assert GH not in stored["content"]
    assert payload["content"].endswith(GH)  # the caller's dict is not changed


def test_thinking_is_stored_masked():
    stored = payload_without_credentials({"message_type": "thinking", "content": f"I will use {SK} to call it"})
    assert SK not in stored["content"]


def test_an_answer_is_stored_as_written():
    payload = {"message_type": "chat", "content": f"Your key starts with {SK[:12]}"}
    assert payload_without_credentials(payload) is payload


def test_clean_progress_is_the_same_object():
    payload = {"message_type": "status", "content": "Read › README.md"}
    assert payload_without_credentials(payload) is payload


def test_keeps_the_scheme_word():
    assert redact_secrets(f'curl -H "Authorization: Bearer {GH}"') == 'curl -H "Authorization: Bearer [REDACTED]"'


def test_keeps_a_long_tool_name():
    line = "mcp__openagents-workspace__workspace_status › {}"
    assert redact_secrets(line) == line


def test_masks_a_long_random_key():
    key = "Zx9" + "kQ2mP7vL" * 5
    assert key not in redact_secrets(f"Bash › ./deploy --key {key}")
