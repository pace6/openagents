import ast
import sys
from collections import deque
from importlib.util import resolve_name
from pathlib import Path

import pytest


BACKEND = Path(__file__).resolve().parents[1]
DIRECT_ADAPTERS = (
    "app.infrastructure.direct_message_effects",
    "app.infrastructure.postgres.conversations",
    "app.infrastructure.postgres.direct_messages",
)
ROOM_ADAPTERS = (
    "app.infrastructure.postgres.room_messages",
    "app.infrastructure.postgres.room_completion",
    "app.infrastructure.postgres.deferred_routing",
    "app.infrastructure.postgres.task_progress",
    "app.infrastructure.room_delivery",
)
FORBIDDEN = ("app.boundary", "app.main", "app.routers", "app.pipeline_factory")
STANDING_EDGES = {
    ("app.services.yumi", "app.main"): "An agent runtime calls the HTTP Boundary as a client, like a connector.",
}
LEGACY_EDGES = {
    ("app.services.thread_agent_requests", "app.routers.issues"): "Issue participation reads, removed by the Issues slice.",
    ("app.services.guest_links", "app.boundary.conversations"): "Guest chat reads, removed by the Sharing/Access slice.",
    ("app.services.guest_links", "app.routers.network"): "Guest workspace lookup and presence, removed by the Sharing/Access slice.",
    ("app.services.guest_links", "app.routers.workspaces"): "Guest agent control, removed by the Sharing/Access slice.",
    ("app.services.room_agents", "app.routers.network"): "Scoped agent workspace lookup, removed by the Sharing/Access slice.",
    ("app.services.service_requests", "app.pipeline_factory"): "Legacy approval card and release posts, removed by push 4.",
    ("app.services.service_requests", "app.routers.issues"): "Issue participation on an approval release, removed by the Issues slice.",
    ("app.services.approvals", "app.pipeline_factory"): "Legacy approval posts, removed by push 4.",
    ("app.services.approvals", "app.routers.network"): "Legacy approval dispatch, removed by push 4.",
    ("app.services.agent_sharing_requests", "app.routers.sharing"): "Agent sharing request membership, removed by the Sharing/Access slice.",
    ("app.services.public_shares", "app.routers.web_projects"): "Shared project archive reads, removed by the Sharing/Access slice.",
    ("app.services.workflow", "app.routers.network"): "Legacy workflow posts, removed by push 4.",
    ("app.services.bot_files", "app.routers.network"): "Bot file posting, removed by the Files slice.",
    ("app.services.bot_issues", "app.routers.issues"): "Bot issue operations, removed by the Issues slice.",
    ("app.services.bot_knowledge", "app.routers.network"): "Bot knowledge posting, removed by the Knowledge slice.",
    ("app.services.bot_rooms", "app.boundary.conversations"): "Bot room reads, removed by the bot tools boundary slice.",
    ("app.services.grokbot_agent", "app.boundary.conversations"): "Grok context reads, removed by the agent runtimes slice.",
    ("app.services.hermes_agent", "app.boundary.conversations"): "Hermes context reads, removed by the agent runtimes slice.",
    ("app.services.hermes_agent", "app.routers.bot_mcp"): "Hermes MCP endpoint lookup, removed by the agent runtimes slice.",
    ("app.services.integrations", "app.pipeline_factory"): "Legacy integration posts, removed by push 4.",
    ("app.services.virtual_replies", "app.pipeline_factory"): "Legacy assistant relay posts, removed by push 4.",
    ("app.services.watches", "app.pipeline_factory"): "Legacy watch posts, removed by push 4.",
}


def is_forbidden(module):
    return any(module == prefix or module.startswith(prefix + ".") for prefix in FORBIDDEN)


def module_file(module):
    location = BACKEND.joinpath(*module.split("."))
    for path in (location / "__init__.py", location.with_suffix(".py")):
        if path.is_file():
            return path


def imported_modules(module, path):
    package = module if path.name == "__init__.py" else module.rpartition(".")[0]
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                base = resolve_name("." * node.level + base, package)
            yield node.lineno, base
            for alias in node.names:
                candidate = f"{base}.{alias.name}"
                if (candidate.startswith("app.") and alias.name != "*"
                        and (candidate in FORBIDDEN or module_file(candidate) is not None)):
                    yield node.lineno, candidate


def forbidden_paths(root, exceptions):
    pending = deque([(root, ())])
    visited = set()
    violations = []
    used_exceptions = set()
    while pending:
        module, via = pending.popleft()
        if module in visited:
            continue
        visited.add(module)
        path = module_file(module)
        if path is None:
            continue
        for line, imported in imported_modules(module, path):
            if imported != "app" and not imported.startswith("app."):
                continue
            edge = f"{path.relative_to(BACKEND).as_posix()}:{line} -> {imported}"
            route = (*via, edge)
            pair = (module, imported)
            if is_forbidden(imported):
                if pair in exceptions:
                    used_exceptions.add(pair)
                else:
                    violations.append(route)
                continue
            parts = imported.split(".")
            for length in range(1, len(parts) + 1):
                pending.append((".".join(parts[:length]), route))
    return violations, used_exceptions


def test_conversation_adapters_do_not_import_boundary_or_routers():
    exceptions = {**LEGACY_EDGES, **STANDING_EDGES}
    ordinary = [pair for pair in exceptions if not is_forbidden(pair[1])]
    assert not ordinary, f"Exceptions must end at a forbidden import: {ordinary}"
    violations = []
    used_exceptions = set()
    for root in (*DIRECT_ADAPTERS, *ROOM_ADAPTERS):
        paths, used = forbidden_paths(root, exceptions if root in ROOM_ADAPTERS else ())
        violations.extend(paths)
        used_exceptions.update(used)
    assert not violations, "\n\n".join("\n".join(path) for path in violations)
    assert used_exceptions == exceptions.keys(), f"Remove stale import exceptions: {exceptions.keys() - used_exceptions}"


@pytest.mark.parametrize("target", ["boundary", "main"])
def test_ordinary_imports_are_walked_even_if_listed_as_exceptions(tmp_path, monkeypatch, target):
    monkeypatch.setattr(sys.modules[__name__], "BACKEND", tmp_path)
    package = tmp_path / "app"
    package.mkdir()
    (package / "adapter.py").write_text("from app import helper\n", encoding="utf-8")
    (package / "helper.py").write_text(f"def load():\n    from app import {target}\n", encoding="utf-8")

    violations, used = forbidden_paths("app.adapter", {("app.adapter", "app.helper")})

    assert violations == [("app/adapter.py:1 -> app.helper", f"app/helper.py:2 -> app.{target}")]
    assert not used
