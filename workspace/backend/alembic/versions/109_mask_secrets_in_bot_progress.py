"""Mask keys and tokens in bot progress stored before v93 (Pixel Team #174).

Since v93 the server masks status and thinking text as it is posted
(services/secret_redaction.py). This runs the same rules over what was
stored before. Data only: every version reads the masked text as it read
the original, and a version from before v93 keeps posting what its
connectors send, so the step is safe to run under either.

It walks the progress rows in id order, a batch at a time, each write
committed as it goes, and writes only rows the rules change, so a run cut
short and started again finds nothing left to do in what it already did. Masked text cannot be unmasked: downgrade
does nothing.
"""

import logging

import sqlalchemy as sa
from alembic import context, op

revision = "e109"
down_revision = "e108"
branch_labels = None
depends_on = None
deployment_backward_compatible = True

logger = logging.getLogger("alembic.runtime.migration")

BATCH = 2000

_PAGE = sa.text("""
    SELECT id, payload ->> 'content' AS content FROM events
    WHERE type = 'workspace.message.posted'
      AND payload ->> 'message_type' IN ('status', 'thinking')
      AND id > :after
    ORDER BY id
    LIMIT :n
""")

_WRITE = sa.text("""
    UPDATE events SET payload = jsonb_set(payload, '{content}', to_jsonb(CAST(:content AS text)))
    WHERE id = :id
""")


def upgrade():
    if context.is_offline_mode():
        raise RuntimeError("e109 masks text in Python and needs a live database")
    from app.services.secret_redaction import redact_secrets

    seen = masked = 0
    after = ""
    with op.get_context().autocommit_block():
        bind = op.get_bind()
        while True:
            rows = bind.execute(_PAGE, {"after": after, "n": BATCH}).all()
            if not rows:
                break
            changes = []
            for event_id, content in rows:
                if isinstance(content, str):
                    cleaned = redact_secrets(content)
                    if cleaned != content:
                        changes.append({"id": event_id, "content": cleaned})
            if changes:
                bind.execute(_WRITE, changes)
            seen += len(rows)
            masked += len(changes)
            after = rows[-1][0]
    # Counts only: the text is what people and bots wrote.
    logger.info("e109: masked secrets in %d of %d progress messages", masked, seen)


def downgrade():
    pass
