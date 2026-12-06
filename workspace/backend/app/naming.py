# -*- coding: utf-8 -*-
"""Workspace member naming domain.

Agent names and display names share ONE namespace per workspace: display
names are routable aliases (the LLM router and the @mention picker resolve
them), so any writer of either field must go through these helpers — the
member PATCH, the agent-join event handler, cloud-agent creation, the OAuth
callback and the Yumi backfill.
"""

import unicodedata
from typing import Optional

from sqlalchemy import select

from app.business.agent_names import (
    ALLOWED_ROLES as ALLOWED_ROLES, MAX_AGENT_NAME_LENGTH as MAX_AGENT_NAME_LENGTH,
    MAX_DISPLAY_NAME_LENGTH as MAX_DISPLAY_NAME_LENGTH, agent_name_problem as agent_name_problem,
    has_unsafe_chars as has_unsafe_chars, sanitize_inline as sanitize_inline,
)


def lock_member_namespace(db, workspace_id) -> None:
    """Serialize concurrent namespace writers on the workspace row.

    Every check-then-write of agent_name/display_name must take this lock
    first, otherwise two concurrent writers can both pass the clash check and
    commit duplicate aliases. SELECT ... FOR UPDATE on PostgreSQL; a no-op on
    SQLite, whose single-writer model serializes anyway.
    """
    from app.models import Workspace
    db.execute(
        select(Workspace.id).where(Workspace.id == workspace_id).with_for_update()
    ).first()


def fold_alias(text: str) -> str:
    """Canonical form for namespace comparison.

    NFKC collapses compatibility forms — fullwidth ｙｕｍｉ becomes yumi — and
    casefold() handles the case pairs lower() misses (ẞ → ss, İ). Plain SQL
    lower() does neither, which let visually identical aliases coexist. Both
    sides of every namespace comparison must go through this.
    """
    return unicodedata.normalize("NFKC", text).casefold()


def find_alias_clash(db, workspace_id, name: str, exclude_agent: Optional[str] = None) -> Optional[str]:
    """Return the agent_name of a member whose agent_name OR display_name
    equals `name` under fold_alias(), or None. `exclude_agent` skips the
    member being edited / re-joining itself.

    Comparison happens in Python rather than SQL: the databases' lower() has
    no NFKC/casefold, and every caller already holds lock_member_namespace()
    over a member list that is small by construction.
    """
    from app.models import WorkspaceMember
    target = fold_alias(name)
    rows = db.execute(
        select(WorkspaceMember.agent_name, WorkspaceMember.display_name).where(
            WorkspaceMember.workspace_id == workspace_id,
        )
    ).all()
    for agent_name, display_name in rows:
        if exclude_agent is not None and agent_name == exclude_agent:
            continue
        if fold_alias(agent_name) == target:
            return agent_name
        if display_name and fold_alias(display_name) == target:
            return agent_name
    return None
