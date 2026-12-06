import ast
from collections import deque
from importlib.util import resolve_name
from pathlib import Path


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
FORBIDDEN = ("app.boundary", "app.routers", "app.pipeline_factory")
LEGACY_EDGES = {
    ("app.services.thread_agent_requests", "app.routers.issues"): "Issue participation reads, removed by the Issues slice.",
    ("app.services.guest_links", "app.boundary.conversations"): "Guest chat reads, removed by the Sharing/Access slice.",
    ("app.services.guest_links", "app.routers.network"): "Guest workspace lookup and presence, removed by the Sharing/Access slice.",
    ("app.services.guest_links", "app.routers.workspaces"): "Guest agent control, removed by the Sharing/Access slice.",
    ("app.services.guest_links", "app.services.onboarding"): "Guest copy provisions Yumi through the legacy runtime, removed by the Sharing/Access slice.",
    ("app.services.room_agents", "app.routers.network"): "Scoped agent workspace lookup, removed by the Sharing/Access slice.",
    ("app.services.service_requests", "app.pipeline_factory"): "Legacy approval card and release posts, removed by push 4.",
    ("app.services.service_requests", "app.routers.issues"): "Issue participation on an approval release, removed by the Issues slice.",
    ("app.services.approvals", "app.pipeline_factory"): "Legacy approval posts, removed by push 4.",
    ("app.services.approvals", "app.routers.network"): "Legacy approval dispatch, removed by push 4.",
    ("app.services.agent_sharing_requests", "app.routers.sharing"): "Agent sharing request membership, removed by the Sharing/Access slice.",
    ("app.services.public_shares", "app.routers.web_projects"): "Shared project archive reads, removed by the Sharing/Access slice.",
    ("app.services.workflow", "app.routers.network"): "Legacy workflow posts, removed by push 4.",
    ("app.services.workflow", "app.services.cloud_agent"): "Legacy workflow invocation reaches the runtime and bot entry paths, removed by the Workflow slice.",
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
            if pair in exceptions:
                used_exceptions.add(pair)
                continue
            if is_forbidden(imported):
                violations.append(route)
                continue
            parts = imported.split(".")
            for length in range(1, len(parts) + 1):
                pending.append((".".join(parts[:length]), route))
    return violations, used_exceptions


def test_conversation_adapters_do_not_import_boundary_or_routers():
    violations = []
    used_exceptions = set()
    for root in (*DIRECT_ADAPTERS, *ROOM_ADAPTERS):
        paths, used = forbidden_paths(root, LEGACY_EDGES if root in ROOM_ADAPTERS else ())
        violations.extend(paths)
        used_exceptions.update(used)
    assert not violations, "\n\n".join("\n".join(path) for path in violations)
    assert used_exceptions == LEGACY_EDGES.keys(), f"Remove stale import exceptions: {LEGACY_EDGES.keys() - used_exceptions}"
