import ast
import sys
from collections import defaultdict, deque
from dis import get_instructions
from functools import partial
from importlib.util import resolve_name
from inspect import getargvalues
from pathlib import Path
from types import FunctionType, MemberDescriptorType, MethodType, ModuleType

import pytest


BACKEND = Path(__file__).resolve().parents[1]
DIRECT_ADAPTERS = (
    "app.infrastructure.direct_message_effects",
    "app.infrastructure.postgres.conversations",
    "app.infrastructure.postgres.direct_messages",
)
FORBIDDEN = ("app.boundary", "app.main", "app.routers", "app.pipeline_factory")
IN_PROCESS_CLIENT = "Calls the HTTP Boundary in-process as a client, like a connector."
STANDING_EDGES = {
    ("app.services.yumi", "app.main"): IN_PROCESS_CLIENT,
    ("app.services.agent_hub", "app.routers.events"): IN_PROCESS_CLIENT,
    ("app.services.agent_hub", "app.routers.network"): IN_PROCESS_CLIENT,
}
LEGACY_EDGES = {
    ("app.browser_maintenance", "app.routers.network"): "Browser event recording, removed by #148 push 4.",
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
    ("app.mods.workspace_mod", "app.infrastructure.postgres.network_events"): "Room routing's legacy Stop reader.",
}
BRIDGE_RECEIVERS = ("app.services", "app.infrastructure", "app.business", "app.mods")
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
LEGACY_STARTUP_BRIDGES = {
    ("app.services.message_staging", "stage_message",
     "app.boundary.conversations.stage_produced_message"): ("bind_message_writes", "entry", MESSAGE_STAGING_OWNERS),
    ("app.services.cloud_agent", "_post_direct_reply",
     "app.boundary.conversations.post_hosted_direct_reply"): ("bind_direct_reply", "post", "Agent runtimes"),
    ("app.services.cloud_agent", "_post_room_reply",
     "app.boundary.conversations.post_hosted_room_reply"): ("bind_room_reply", "post", "Agent runtimes"),
    ("app.services.cloud_agent", "_route_room_completion",
     "app.boundary.conversations.route_room_completion"): ("bind_room_reply", "route_completion", "Agent runtimes"),
    ("app.services.cloud_agent", "_classify_task_post",
     "app.boundary.conversations.classify_task_post"): ("bind_room_reply", "classify_task", "Agent runtimes"),
}
# Ordinary imports also appear in the post-startup object graph.
LEGACY_IMPORTED_GLOBALS = {
    ("app.services.bot_rooms", "conversation_reads",
     "app.boundary.conversations.conversation_reads"): "Bot tools Boundary.",
    ("app.services.guest_links", "conversation_reads",
     "app.boundary.conversations.conversation_reads"): "Sharing/Access.",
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


def forbidden_paths(root, exceptions, imports=None):
    if imports is None:
        imports = {}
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
        if module not in imports:
            imports[module] = list(imported_modules(module, path))
        for line, imported in imports[module]:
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


def test_infrastructure_does_not_import_boundary_or_routers():
    exceptions = {**LEGACY_EDGES, **STANDING_EDGES}
    ordinary = [pair for pair in exceptions if not is_forbidden(pair[1])]
    assert not ordinary, f"Exceptions must end at a forbidden import: {ordinary}"
    violations = []
    strict = {*DIRECT_ADAPTERS, "app.infrastructure.postgres.network_events"}
    imports = {}
    for root, _ in sources_in("infrastructure"):
        paths, _ = forbidden_paths(root, () if root in strict else exceptions, imports)
        violations.extend(paths)
    assert not violations, "\n\n".join("\n".join(path) for path in violations)


def sources_in(package=""):
    location = BACKEND / "app" / package
    paths = location.rglob("*.py") if location.is_dir() else (location.with_suffix(".py"),)
    for path in paths:
        if not path.is_file():
            continue
        module = ".".join(path.relative_to(BACKEND).with_suffix("").parts).removesuffix(".__init__")
        yield module, path


def assert_listed(actual, exceptions):
    unlisted = actual - exceptions.keys()
    stale = exceptions.keys() - actual
    assert not (unlisted or stale), f"Unlisted edges: {sorted(unlisted)}\nRemove stale edges: {sorted(stale)}"


def direct_boundary_imports():
    excluded = ("app.boundary", "app.routers", "app.main", "app.read_composition")
    return {
        (module, imported)
        for module, path in sources_in()
        if not any(module == prefix or module.startswith(prefix + ".") for prefix in excluded)
        for _, imported in imported_modules(module, path)
        if is_forbidden(imported)
    }


def test_direct_boundary_imports_are_listed():
    assert_listed(direct_boundary_imports(), {**LEGACY_EDGES, **STANDING_EDGES})


def test_direct_scan_checks_a_service_callback_with_a_local_boundary_import(tmp_path, monkeypatch):
    from app.infrastructure.postgres.room_messages import PostgresRoomPosting

    monkeypatch.setattr(sys.modules[__name__], "BACKEND", tmp_path)
    package = tmp_path / "app" / "services"
    package.mkdir(parents=True)
    file = package / "probe.py"
    source = "def injected_callback():\n    from app.boundary import conversations\n"
    file.write_text(source, encoding="utf-8")
    probe = ModuleType("app.services.probe")
    exec(compile(source, str(file), "exec"), vars(probe))
    adapter = PostgresRoomPosting(probe.injected_callback)
    assert adapter.follow_ups is probe.injected_callback
    # This service module is a composition callback, so no adapter imports it.
    with pytest.raises(AssertionError, match=r"Unlisted edges:.*app.services.probe.*app.boundary"):
        assert_listed(direct_boundary_imports(), {})


def test_legacy_adapter_imports_are_listed():
    edges = {
        (module, imported)
        for package in ("routers", "boundary", "services", "mods", "main")
        for module, path in sources_in(package)
        for _, imported in imported_modules(module, path)
        if imported == "app.infrastructure" or imported.startswith("app.infrastructure.")
    }
    assert_listed(edges, LEGACY_ADAPTER_IMPORTS)


def _is_receiver(module):
    return any(module == prefix or module.startswith(prefix + ".") for prefix in BRIDGE_RECEIVERS)


def _function_references(function):
    cells = {}
    for name, cell in zip(function.__code__.co_freevars, function.__closure__ or ()):
        try:
            cells[name] = cell.cell_contents
        except ValueError:
            continue
    yield from cells.values()
    yield function.__defaults__
    yield function.__kwdefaults__
    yield function.__dict__

    owner = function.__globals__.get("__name__", "")
    if not owner.startswith(("app.", "tests.")):
        return
    instructions = tuple(get_instructions(function))
    for index, instruction in enumerate(instructions):
        if instruction.opname == "LOAD_GLOBAL":
            value = function.__globals__.get(instruction.argval)
            if _is_receiver(owner) and not isinstance(value, ModuleType):
                # The referenced variable is already an audited module root.
                continue
        elif instruction.opname == "LOAD_DEREF":
            value = cells.get(instruction.argval)
        else:
            continue
        offset = index + 1
        while (isinstance(value, ModuleType) and offset < len(instructions)
               and instructions[offset].opname in ("LOAD_ATTR", "LOAD_METHOD")):
            value = vars(value).get(instructions[offset].argval)
            offset += 1
        yield value


def _object_references(value):
    if isinstance(value, FunctionType):
        yield from _function_references(value)
    elif isinstance(value, MethodType):
        yield value.__func__
        yield value.__self__
    elif isinstance(value, partial):
        yield value.func
        yield value.args
        yield value.keywords
        yield vars(value)
    elif isinstance(value, dict):
        yield from value.keys()
        yield from value.values()
    elif isinstance(value, (tuple, list, set, frozenset)):
        yield from value
    elif isinstance(value, ModuleType):
        return
    elif isinstance(value, (staticmethod, classmethod)):
        yield value.__func__
    elif isinstance(value, type):
        if value.__module__.startswith(("app.", "tests.")):
            yield from (item for name, item in vars(value).items()
                        if not name.startswith("__") or isinstance(item, (FunctionType, staticmethod, classmethod)))
            yield from value.__bases__
    elif not isinstance(value, (str, bytes, int, float, complex, type(None))):
        try:
            yield object.__getattribute__(value, "__dict__")
        except AttributeError:
            pass
        for owner in type(value).__mro__:
            if owner.__module__.startswith(("app.", "tests.")):
                yield owner
            for descriptor in vars(owner).values():
                if isinstance(descriptor, MemberDescriptorType):
                    try:
                        yield descriptor.__get__(value)
                    except AttributeError:
                        continue


def _boundary_target(value):
    if isinstance(value, FunctionType):
        module = value.__globals__.get("__name__", "")
    elif isinstance(value, type):
        module = value.__module__
    else:
        return None
    if module in ("app.boundary", "app.routers") or module.startswith(("app.boundary.", "app.routers.")):
        return f"{module}.{value.__qualname__}"


def _receiver_node(value):
    if isinstance(value, FunctionType):
        return _is_receiver(value.__globals__.get("__name__", ""))
    return _is_receiver(type(value).__module__)


def startup_bridges(modules):
    """Find Boundary callables reachable through a receiver after startup.

    Roots include receiver globals and the Boundary and composition globals
    that retain composed objects. Follow stored Python references and named
    module lookups without executing callbacks, properties or computed lookups.
    Opaque native state and objects installed later by a request are out of scope.
    """
    roots = defaultdict(list)
    pending = []
    for module in modules:
        if module is None:
            continue
        module_name = module.__name__
        receiver_root = _is_receiver(module_name)
        if not (receiver_root or module_name in ("app.boundary", "app.read_composition")
                or module_name.startswith("app.boundary.")):
            continue
        for name, value in tuple(vars(module).items()):
            if not name.startswith("__"):
                roots[id(value)].append((module_name, name, receiver_root))
                pending.append(value)

    # Build the graph once. Walk backwards from each Boundary callable so
    # aliases and cycles don't hide a path or repeat the forward traversal.
    parents = defaultdict(set)
    objects = {}
    targets = []
    while pending:
        value = pending.pop()
        key = id(value)
        if key in objects:
            continue
        objects[key] = value
        if target := _boundary_target(value):
            targets.append((key, target))
            continue
        for child in _object_references(value):
            parents[id(child)].add(key)
            pending.append(child)

    bridges = set()
    for key, target in targets:
        todo = [(key, False)]
        reached = set()
        while todo:
            current, through_receiver = todo.pop()
            through_receiver = through_receiver or _receiver_node(objects[current])
            step = (current, through_receiver)
            if step in reached:
                continue
            reached.add(step)
            bridges.update((module, name, target) for module, name, receiver_root in roots.get(current, ())
                           if receiver_root or through_receiver)
            todo.extend((parent, through_receiver) for parent in parents.get(current, ()))
    return bridges


def _boundary_arguments(argument):
    """Find Boundary callbacks passed directly or packaged for a startup call."""
    pending = [argument]
    seen = set()
    while pending:
        value = pending.pop()
        if id(value) in seen:
            continue
        seen.add(id(value))
        if target := _boundary_target(value):
            yield target
        elif isinstance(value, MethodType):
            pending.append(value.__func__)
        elif isinstance(value, (partial, list, tuple, dict)):
            pending.extend(_object_references(value))


def profile_startup_bindings(bind):
    calls = set()

    def observe(frame, event, _arg):
        module = frame.f_globals.get("__name__", "")
        if event != "call" or not _is_receiver(module):
            return
        receiver = f"{module}.{frame.f_code.co_qualname}"
        names, varargs, keywords, values = getargvalues(frame)
        for name in (*names, varargs, keywords):
            if name and name != "self":
                calls.update((receiver, name, target) for target in _boundary_arguments(values[name]))

    previous = sys.getprofile()
    sys.setprofile(observe)
    try:
        bind()
    finally:
        sys.setprofile(previous)
    return calls


def test_startup_boundary_bridges_are_listed(integration_app):
    from app.read_composition import bind_read_ports

    expected_calls = {
        (f"{module}.{binder}", parameter, target): owners
        for (module, _, target), (binder, parameter, owners) in LEGACY_STARTUP_BRIDGES.items()
    }
    assert_listed(profile_startup_bindings(bind_read_ports), expected_calls)
    assert_listed(startup_bridges(tuple(sys.modules.values())), {**LEGACY_STARTUP_BRIDGES, **LEGACY_IMPORTED_GLOBALS})


def test_startup_audits_detect_a_boundary_callback_given_to_the_composed_adapter(integration_app, monkeypatch):
    from app import read_composition
    from app.boundary.conversations import route_room_completion

    construct = read_composition.PostgresRoomPosting

    def construct_with_boundary_callback(_follow_ups):
        return construct(partial(route_room_completion))

    try:
        with monkeypatch.context() as patch:
            patch.setattr(read_composition, "PostgresRoomPosting", construct_with_boundary_callback)
            calls = profile_startup_bindings(read_composition.bind_read_ports)
            retained = startup_bridges(tuple(sys.modules.values()))
    finally:
        read_composition.bind_read_ports()

    target = "app.boundary.conversations.route_room_completion"
    assert ("app.infrastructure.postgres.room_messages.PostgresRoomPosting.__init__", "follow_ups", target) in calls
    assert ("app.boundary.conversations", "_room_posts", target) in retained


@pytest.mark.parametrize("package", BRIDGE_RECEIVERS)
def test_startup_audit_detects_a_boundary_callback_assigned_to_a_module(package):
    from app.boundary.conversations import route_room_completion

    probe = ModuleType(f"{package}.startup_probe")
    setattr(probe, "assigned", route_room_completion)
    assert startup_bridges([probe]) == {
        (probe.__name__, "assigned", "app.boundary.conversations.route_room_completion"),
    }


_probe_boundary_module: ModuleType


def test_startup_audit_detects_a_boundary_callback_hidden_by_a_wrapper(monkeypatch):
    from app.boundary import conversations

    def forward(message):
        return _probe_boundary_module.route_room_completion(message)

    monkeypatch.setitem(globals(), "_probe_boundary_module", conversations)
    probe = ModuleType("app.services.startup_probe")
    probe.global_wrapper = forward
    probe.closure = lambda message: conversations.route_room_completion(message)
    probe.wrapped = lambda message: message
    probe.wrapped.__wrapped__ = conversations.route_room_completion
    assert startup_bridges([probe]) == {
        (probe.__name__, name, "app.boundary.conversations.route_room_completion")
        for name in ("closure", "global_wrapper", "wrapped")
    }


@pytest.mark.parametrize("root", ["app.boundary.startup_probe", "app.read_composition"])
def test_startup_audit_follows_a_context_manager_method_on_an_adapter(monkeypatch, root):
    from app.boundary import conversations

    class FollowUpScope:
        async def __aenter__(self):
            return await _probe_boundary_module.route_room_completion(None)

    monkeypatch.setitem(globals(), "_probe_boundary_module", conversations)
    FollowUpScope.__module__ = "app.infrastructure.startup_probe"
    probe = ModuleType(root)
    probe.adapter = FollowUpScope()
    probe.own_callback = conversations.route_room_completion
    assert startup_bridges([probe]) == {
        (probe.__name__, "adapter", "app.boundary.conversations.route_room_completion"),
    }


def test_startup_audit_detects_a_boundary_callback_stored_on_an_object():
    from dataclasses import dataclass
    from types import SimpleNamespace

    from app.boundary.conversations import route_room_completion

    @dataclass(slots=True)
    class Holder:
        callback: object

    probe = ModuleType("app.infrastructure.startup_probe")
    probe.holder = SimpleNamespace(slot=Holder(partial(route_room_completion)))
    probe.holder.cycle = probe.holder
    assert startup_bridges([probe]) == {
        (probe.__name__, "holder", "app.boundary.conversations.route_room_completion"),
    }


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
