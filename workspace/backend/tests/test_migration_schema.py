# -*- coding: utf-8 -*-
"""Regression tests for keeping ORM models and Alembic in sync."""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import Path

import app.models  # noqa: F401 - populate Base.metadata with every ORM table
from app.database import Base

BACKEND_DIR = Path(__file__).resolve().parents[1]
ALEMBIC_VERSIONS_DIR = BACKEND_DIR / "alembic" / "versions"


@dataclass(frozen=True)
class SchemaShape:
    tables: frozenset[str]
    columns: frozenset[tuple[str, str]]
    indexes: frozenset[str]
    unique_constraints: frozenset[str]


def _column_name(column_call: ast.Call) -> str | None:
    if (
        column_call.args
        and isinstance(column_call.args[0], ast.Constant)
        and isinstance(column_call.args[0].value, str)
    ):
        return column_call.args[0].value
    return None


def _literal_arg(call: ast.Call, index: int) -> str | None:
    if len(call.args) <= index:
        return None
    value = call.args[index]
    if isinstance(value, ast.Constant) and isinstance(value.value, str):
        return value.value
    return None


def _keyword_literal(call: ast.Call, name: str) -> object | None:
    for keyword in call.keywords:
        if keyword.arg == name and isinstance(keyword.value, ast.Constant):
            return keyword.value.value
    return None


def _is_call(node: ast.AST, dotted_name: str) -> bool:
    parts = dotted_name.split(".")
    current = node
    for expected in reversed(parts):
        if isinstance(current, ast.Call):
            current = current.func
        if isinstance(current, ast.Attribute):
            if current.attr != expected:
                return False
            current = current.value
        elif isinstance(current, ast.Name):
            return current.id == expected
        else:
            return False
    return True


def _metadata_shape() -> SchemaShape:
    tables = set(Base.metadata.tables)
    columns = {
        (table.name, column.name)
        for table in Base.metadata.tables.values()
        for column in table.columns
    }
    indexes = {
        index.name
        for table in Base.metadata.tables.values()
        for index in table.indexes
        if index.name
    }
    unique_constraints = {
        constraint.name
        for table in Base.metadata.tables.values()
        for constraint in table.constraints
        if constraint.__class__.__name__ == "UniqueConstraint" and constraint.name
    }
    return SchemaShape(
        frozenset(tables),
        frozenset(columns),
        frozenset(indexes),
        frozenset(unique_constraints),
    )


def _revisions() -> tuple[list[ast.Module], str]:
    """Every migration's tree, in the order Alembic applies them."""
    trees: dict[str, ast.Module] = {}
    parent: dict[str, tuple[str, ...]] = {}
    for path in ALEMBIC_VERSIONS_DIR.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        revision, down = None, ()
        for node in tree.body:
            if not isinstance(node, ast.Assign):
                continue
            names = {target.id for target in node.targets if isinstance(target, ast.Name)}
            value = ast.literal_eval(node.value) if isinstance(node.value, (ast.Constant, ast.Tuple)) else None
            if "revision" in names:
                revision = value
            if "down_revision" in names and value:
                down = tuple(value) if isinstance(value, tuple) else (value,)
        assert revision and revision not in trees, f"missing or repeated revision in {path.name}"
        trees[revision], parent[revision] = tree, down
    heads = set(trees) - {p for downs in parent.values() for p in downs}
    assert len(heads) == 1, f"expected one Alembic head, got {sorted(heads)}"
    ordered: list[str] = []

    def visit(revision: str) -> None:
        if revision in ordered:
            return
        for down in parent[revision]:
            visit(down)
        ordered.append(revision)

    for revision in sorted(trees):
        visit(revision)
    return [trees[revision] for revision in ordered], next(iter(heads))


def _upgrade_calls(tree: ast.Module) -> list[ast.Call]:
    """The calls in upgrade(), in source order (create-then-drop matters)."""
    upgrade = next((node for node in tree.body
                    if isinstance(node, ast.FunctionDef) and node.name == "upgrade"), None)
    if upgrade is None:
        return []
    calls = [node for node in ast.walk(upgrade) if isinstance(node, ast.Call)]
    return sorted(calls, key=lambda call: (call.lineno, call.col_offset))


_SQL = [
    (re.compile(r"CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:CONCURRENTLY\s+)?(?:IF\s+NOT\s+EXISTS\s+)?(\w+)", re.I), "add_index"),
    (re.compile(r"DROP\s+INDEX\s+(?:CONCURRENTLY\s+)?(?:IF\s+EXISTS\s+)?(\w+)", re.I), "drop_index"),
]


def _alembic_shape() -> tuple[SchemaShape, str]:
    tables: set[str] = set()
    columns: set[tuple[str, str]] = set()
    indexes: set[str] = set()
    unique_constraints: set[str] = set()

    trees, head = _revisions()
    for tree in trees:
        for call in _upgrade_calls(tree):
            if _is_call(call, "op.create_table"):
                table = _literal_arg(call, 0)
                if not table:
                    continue
                tables.add(table)
                for arg in call.args[1:]:
                    if isinstance(arg, ast.Call) and _is_call(arg, "sa.Column"):
                        column = _column_name(arg)
                        if column:
                            columns.add((table, column))
                            if _keyword_literal(arg, "index") is True:
                                indexes.add(f"ix_{table}_{column}")
                    if isinstance(arg, ast.Call) and _is_call(arg, "sa.UniqueConstraint"):
                        name = _keyword_literal(arg, "name")
                        if isinstance(name, str):
                            unique_constraints.add(name)
                    if isinstance(arg, ast.Call) and _is_call(arg, "sa.Index"):
                        name = _literal_arg(arg, 0)
                        if name:
                            indexes.add(name)
            elif _is_call(call, "op.drop_table"):
                table = _literal_arg(call, 0)
                tables.discard(table)
                columns = {(t, c) for t, c in columns if t != table}
            elif _is_call(call, "op.drop_column"):
                columns.discard((_literal_arg(call, 0), _literal_arg(call, 1)))
            elif _is_call(call, "op.create_index"):
                name = _literal_arg(call, 0)
                if name:
                    indexes.add(name)
            elif _is_call(call, "op.drop_index"):
                indexes.discard(_literal_arg(call, 0))
            elif _is_call(call, "op.create_unique_constraint"):
                name = _literal_arg(call, 0)
                if name:
                    unique_constraints.add(name)
            elif _is_call(call, "op.drop_constraint"):
                unique_constraints.discard(_literal_arg(call, 0))
            elif _is_call(call, "op.execute"):
                if any(isinstance(n, ast.JoinedStr) for n in ast.walk(call)):
                    continue  # an f-string's names are not in the source
                for text in (n.value for n in ast.walk(call)
                             if isinstance(n, ast.Constant) and isinstance(n.value, str)):
                    for pattern, action in _SQL:
                        for name in pattern.findall(text):
                            (indexes.add if action == "add_index" else indexes.discard)(name)
            elif not _is_call(call, "sa.Column"):
                # op.add_column and the migrations' own helpers alike
                # (`_add(bind, "table", sa.Column(...))`): a known table, then a column.
                table = None
                for arg in call.args:
                    if isinstance(arg, ast.Constant) and arg.value in tables:
                        table = arg.value
                    elif table and isinstance(arg, ast.Call) and _is_call(arg, "sa.Column"):
                        column = _column_name(arg)
                        if column:
                            columns.add((table, column))

    return (
        SchemaShape(
            frozenset(tables),
            frozenset(columns),
            frozenset(indexes),
            frozenset(unique_constraints),
        ),
        head,
    )


# What the migrations make that no model declares any more. Upgrades never
# dropped them, and a migration is not rewritten (AGENTS.md).
LEFT_IN_DATABASE = SchemaShape(
    # campaign_* went with the hosted credits campaign (044); file_share_links
    # was replaced by public_shares (098).
    tables=frozenset({"campaign_accounts", "campaign_grants", "file_share_links"}),
    columns=frozenset(
        {("campaign_accounts", c) for c in ("api_key", "created_at", "gateway_key_id", "user_id")}
        | {("campaign_grants", c) for c in ("amount_usd", "created_at", "id", "milestone", "new_limit_usd", "user_id")}
        | {("file_share_links", c) for c in ("created_at", "created_by", "file_id", "id", "revoked_at", "token", "workspace_id")}
    ),
    indexes=frozenset({"idx_campaign_grants_user", "idx_file_share_links_file", "uq_file_share_links_live",
                       # made by 046 and 042; the models do not declare them
                       "idx_feedback_created_at", "ix_model_access_workspace"}),
    unique_constraints=frozenset({"uq_campaign_grants_user_milestone"}),
)

# What the migrations make in a way this reader cannot follow: a helper that
# holds the table name (026), a loop over names (080), an f-string (083), a
# shared module (migration_support/ownership_v11, from 067 and 081).
NOT_READ = SchemaShape(
    tables=frozenset(),
    columns=frozenset(
        {("browser_tabs", c) for c in ("bf_key_fingerprint", "bf_key_source", "close_attempts", "close_status",
                                       "last_close_attempt_at", "last_close_error", "last_error", "session_closed")}
        | {("issues", "file_ids"), ("issues", "knowledge_ids"),
           ("nodes", "legacy_workspace_token"), ("workspaces", "legacy_machine_access")}
    ),
    indexes=frozenset({"idx_events_poll_control", "idx_events_poll_message", "idx_events_poll_tool_result"}),
    unique_constraints=frozenset(),
)


def test_models_and_alembic_have_the_same_schema_shape():
    # The InsForge init SQL (scripts/insforge-migration) is a one-off import
    # stamped at revision 015; nothing builds a database from it, so it is not
    # compared here.
    alembic, _head = _alembic_shape()
    models = _metadata_shape()
    for field in ("tables", "columns", "indexes", "unique_constraints"):
        made = getattr(alembic, field) - getattr(LEFT_IN_DATABASE, field)
        declared = getattr(models, field) - getattr(NOT_READ, field)
        assert made == declared, (field, sorted(made - declared), sorted(declared - made))
        # A listed exception that no longer applies is taken off its list.
        assert getattr(LEFT_IN_DATABASE, field) <= getattr(alembic, field), field
        assert not getattr(NOT_READ, field) & getattr(alembic, field), field
        assert getattr(NOT_READ, field) <= getattr(models, field), field
