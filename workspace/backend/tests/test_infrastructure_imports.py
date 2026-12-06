import ast
import sys
from collections import deque
from functools import partial
from importlib.util import resolve_name
from inspect import getargvalues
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
    ("app.services.room_agents", "app.routers.network"): "Scoped agent workspace lookup, removed by the Sharing/Access slice.",
    ("app.services.service_requests", "app.routers.issues"): "Issue participation on an approval release, removed by the Issues slice.",
    ("app.services.agent_sharing_requests", "app.routers.sharing"): "Agent sharing request membership, removed by the Sharing/Access slice.",
    ("app.services.public_shares", "app.routers.web_projects"): "Shared project archive reads, removed by the Sharing/Access slice.",
    ("app.services.bot_files", "app.routers.network"): "Bot file posting, removed by the Files slice.",
    ("app.services.bot_issues", "app.routers.issues"): "Bot issue operations, removed by the Issues slice.",
    ("app.services.bot_knowledge", "app.routers.network"): "Bot knowledge posting, removed by the Knowledge slice.",
    ("app.services.bot_rooms", "app.boundary.conversations"): "Bot room reads, removed by the bot tools boundary slice.",
    ("app.services.grokbot_agent", "app.boundary.conversations"): "Grok context reads, removed by the agent runtimes slice.",
    ("app.services.hermes_agent", "app.boundary.conversations"): "Hermes context reads, removed by the agent runtimes slice.",
    ("app.services.hermes_agent", "app.routers.bot_mcp"): "Hermes MCP endpoint lookup, removed by the agent runtimes slice.",
}
LEGACY_ADAPTER_IMPORTS = {
    ("app.routers.workspaces", "app.infrastructure.postgres.network_events"): "W4/W5 model and skill commands.",
    ("app.services.guest_links", "app.infrastructure.postgres.network_events"): "Sharing relocation commands.",
}
MESSAGE_STAGING_OWNERS = {
    "app.services.approvals": "Approval/Sharing",
    "app.services.service_requests": "Approval/Sharing",
    "app.services.public_shares": "Approval/Sharing",
    "app.services.agent_sharing_requests": "Approval/Sharing",
    "app.services.guest_links": "Sharing/Access",
    "app.services.workflow": "Workflow",
    "app.services.watches": "Watch",
    "app.services.integrations": "Service integrations",
    "app.services.virtual_replies": "DM assistant notes",
    "app.main": "Routine (timer and routine loop)",
}
# Receiver and parameter name identify where startup supplies each callable.
LEGACY_STARTUP_BRIDGES = {
    # services.message_staging.stage_message
    ("app.services.message_staging.bind_message_writes", "entry",
     "app.boundary.conversations.stage_produced_message"): MESSAGE_STAGING_OWNERS,
    # services.cloud_agent._post_direct_reply, _post_room_reply, _route_room_completion, _classify_task_post
    ("app.services.cloud_agent.bind_direct_reply", "post",
     "app.boundary.conversations.post_hosted_direct_reply"): "Agent runtimes",
    ("app.services.cloud_agent.bind_room_reply", "post",
     "app.boundary.conversations.post_hosted_room_reply"): "Agent runtimes",
    ("app.services.cloud_agent.bind_room_reply", "route_completion",
     "app.boundary.conversations.route_room_completion"): "Agent runtimes",
    ("app.services.cloud_agent.bind_room_reply", "classify_task",
     "app.boundary.conversations.classify_task_post"): "Agent runtimes",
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
    for root in (*DIRECT_ADAPTERS, *ROOM_ADAPTERS, "app.infrastructure.postgres.network_events"):
        paths, used = forbidden_paths(root, exceptions if root in ROOM_ADAPTERS else ())
        violations.extend(paths)
        used_exceptions.update(used)
    assert not violations, "\n\n".join("\n".join(path) for path in violations)
    assert used_exceptions == exceptions.keys(), f"Remove stale import exceptions: {exceptions.keys() - used_exceptions}"


def sources_in(package):
    for path in (BACKEND / "app" / package).rglob("*.py"):
        module = ".".join(path.relative_to(BACKEND).with_suffix("").parts).removesuffix(".__init__")
        yield module, path


def assert_listed(actual, exceptions):
    unlisted = actual - exceptions.keys()
    stale = exceptions.keys() - actual
    assert not (unlisted or stale), f"Unlisted edges: {sorted(unlisted)}\nRemove stale edges: {sorted(stale)}"


def test_legacy_adapter_imports_are_listed():
    edges = {
        (module, imported)
        for package in ("routers", "boundary", "services")
        for module, path in sources_in(package)
        for _, imported in imported_modules(module, path)
        if imported == "app.infrastructure" or imported.startswith("app.infrastructure.")
    }
    assert_listed(edges, LEGACY_ADAPTER_IMPORTS)


def _boundary_callables(value):
    if isinstance(value, partial):
        yield from _boundary_callables(value.func)
        yield from _boundary_callables(value.args)
        yield from _boundary_callables(value.keywords)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _boundary_callables(item)
    elif isinstance(value, dict):
        for item in value.values():
            yield from _boundary_callables(item)
    elif callable(value):
        module = getattr(value, "__module__", "")
        if module and is_forbidden(module):
            name = getattr(value, "__qualname__", type(value).__qualname__)
            yield f"{module}.{name}"


def startup_bridges(bind):
    """See the arguments to real service and adapter calls during composition."""
    bridges = set()

    def observe(frame, event, arg):
        if event != "call":
            return
        module = frame.f_globals.get("__name__", "")
        if not module.startswith(("app.services.", "app.infrastructure.")):
            return
        receiver = f"{module}.{frame.f_code.co_qualname}"
        names, varargs, keywords, values = getargvalues(frame)
        for name in [*names, varargs, keywords]:
            if name and name != "self":
                bridges.update((receiver, name, target) for target in _boundary_callables(values[name]))

    previous = sys.getprofile()
    sys.setprofile(observe)
    try:
        bind()
    finally:
        sys.setprofile(previous)
    return bridges


def test_startup_boundary_bridges_are_listed(integration_app):
    from app.read_composition import bind_read_ports

    assert_listed(startup_bridges(bind_read_ports), LEGACY_STARTUP_BRIDGES)


def test_startup_audit_detects_a_boundary_callback_given_to_an_adapter():
    from app.boundary.conversations import route_room_completion
    from app.infrastructure.postgres.room_messages import PostgresRoomPosting

    bridges = startup_bridges(lambda: PostgresRoomPosting(partial(route_room_completion)))
    with pytest.raises(AssertionError, match=r"Unlisted edges:.*PostgresRoomPosting.__init__"):
        assert_listed(bridges, {})


def test_message_staging_bridge_owners_match_its_legacy_callers():
    callers = set()
    for module, path in (*sources_in("services"), ("app.main", BACKEND / "app" / "main.py")):
        if module == "app.services.message_staging":
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))):
            if (isinstance(node, ast.ImportFrom) and node.module == "app.services.message_staging"
                    and any(name.name in {"stage_message", "try_stage_message", "try_stage_message_blocking"}
                            for name in node.names)):
                callers.add(module)
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and isinstance(node.func.value, ast.Name) and node.func.value.id == "approvals"
                    and node.func.attr == "_emit"):
                callers.add(module)
    assert_listed(callers, MESSAGE_STAGING_OWNERS)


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
