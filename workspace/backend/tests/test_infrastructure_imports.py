import ast
import re
import subprocess
import sys
from collections import defaultdict, deque
from dis import get_instructions
from functools import partial
from importlib.util import resolve_name
from inspect import getargvalues
from pathlib import Path
from types import FunctionType, MemberDescriptorType, MethodType, ModuleType, SimpleNamespace

import pytest


BACKEND = Path(__file__).resolve().parents[1]
COMPOSITION = "app.read_composition"
FORBIDDEN = ("app.boundary", "app.main", "app.routers", "app.pipeline_factory", COMPOSITION)
IN_PROCESS_CLIENT = "Calls the HTTP Boundary in-process as a client, like a connector."
STANDING_EDGES = {
    ("app.main", COMPOSITION): "Binds ports at application startup.",
    ("app.services.yumi", "app.main"): IN_PROCESS_CLIENT,
    ("app.services.agent_hub", "app.routers.events"): IN_PROCESS_CLIENT,
    ("app.services.agent_hub", "app.routers.network"): IN_PROCESS_CLIENT,
}
LEGACY_EDGES = {
    ("app.services.guest_links", "app.boundary.conversations"): "Guest chat reads, removed by the Sharing/Access slice.",
    ("app.services.grokbot_agent", "app.boundary.conversations"): "Grok thread-history reads through conversation_reads; removed with the agent runtimes slice.",
    ("app.services.hermes_agent", "app.boundary.conversations"): "Hermes context reads and read receipts; removed with the hosted-agent runtime slice.",
    ("app.services.hermes_agent", "app.routers.bot_mcp"): "Hermes MCP endpoint lookup, removed by the agent runtimes slice.",
    ("app.services.message_attachments", "app.boundary.files"): "Attached-file reads for hosted runs, removed by the hosted-agent runtime slice.",
    ("app.services.virtual_replies", "app.boundary.files"): "The assistant-note reply's recipient file check, removed by the DM assistant notes work.",
}
# These entry imports converge on the same legacy routing and agent services.
# Each allowance applies only to the named first import and terminal edge.
ROOM_ROUTING_EDGES = (
    ("app.services.grokbot_agent", "app.boundary.conversations"),
    ("app.services.guest_links", "app.boundary.conversations"),
    ("app.services.hermes_agent", "app.boundary.conversations"),
    ("app.services.hermes_agent", "app.routers.bot_mcp"),
    ("app.services.message_attachments", "app.boundary.files"),
    ("app.services.virtual_replies", "app.boundary.files"),
    ("app.services.yumi", "app.main"),
)
WORKFLOW_ROOM_ROUTING_EDGES = tuple(
    edge for edge in ROOM_ROUTING_EDGES
    if edge[0] != "app.services.guest_links"
)
ADAPTER_ENTRY_OWNERS = {
    ("room_messages", "app.services.workflow"): "Workflow slice.",
}
ADAPTER_EDGE_EXCEPTIONS = {
    (f"app.infrastructure.postgres.{root}", first_import, edge): owner
    for (root, first_import), owner in ADAPTER_ENTRY_OWNERS.items()
    for edge in (WORKFLOW_ROOM_ROUTING_EDGES if first_import == "app.services.workflow" else ROOM_ROUTING_EDGES)
}
# The approved bot tool bridges reach only these existing terminal edges.
BOT_TOOL_ADAPTER_EDGE_EXCEPTIONS = {
    ("app.infrastructure.bot_post_runtime", "app.services.grokbot_agent",
     ("app.services.grokbot_agent", "app.boundary.conversations")): "Agent runtimes (P23–P25).",
    ("app.infrastructure.bot_post_runtime", "app.services.grokbot_agent",
     ("app.services.hermes_agent", "app.boundary.conversations")): "Agent runtimes (P23–P25).",
    ("app.infrastructure.bot_post_runtime", "app.services.grokbot_agent",
     ("app.services.hermes_agent", "app.routers.bot_mcp")): "Agent runtimes (P23–P25).",
    ("app.infrastructure.bot_post_runtime", "app.services.grokbot_agent",
     ("app.services.message_attachments", "app.boundary.files")): "Agent runtimes (P23–P25).",
    ("app.infrastructure.bot_post_runtime", "app.services.grokbot_agent",
     ("app.services.virtual_replies", "app.boundary.files")): "Agent runtimes (P23–P25).",
    ("app.infrastructure.bot_post_runtime", "app.services.grokbot_agent",
     ("app.services.yumi", "app.main")): "Agent runtimes (P23–P25).",
    ("app.infrastructure.bot_post_runtime", "app.services.cloud_agent",
     ("app.services.grokbot_agent", "app.boundary.conversations")): "Agent runtimes (P23–P25).",
    ("app.infrastructure.bot_post_runtime", "app.services.cloud_agent",
     ("app.services.hermes_agent", "app.boundary.conversations")): "Agent runtimes (P23–P25).",
    ("app.infrastructure.bot_post_runtime", "app.services.cloud_agent",
     ("app.services.hermes_agent", "app.routers.bot_mcp")): "Agent runtimes (P23–P25).",
    ("app.infrastructure.bot_post_runtime", "app.services.cloud_agent",
     ("app.services.message_attachments", "app.boundary.files")): "Agent runtimes (P23–P25).",
    ("app.infrastructure.bot_post_runtime", "app.services.cloud_agent",
     ("app.services.virtual_replies", "app.boundary.files")): "Agent runtimes (P23–P25).",
    ("app.infrastructure.bot_post_runtime", "app.services.cloud_agent",
     ("app.services.yumi", "app.main")): "Agent runtimes (P23–P25).",
    ("app.infrastructure.postgres.bot_tools", "app.services.message_attachments",
     ("app.services.message_attachments", "app.boundary.files")): "Sharing/Workspace push 2.",
}
ADAPTER_EDGE_EXCEPTIONS.update(BOT_TOOL_ADAPTER_EDGE_EXCEPTIONS)
LEGACY_ADAPTER_IMPORTS = {
    ("app.routers.workspaces", "app.infrastructure.postgres.network_events"): "W4/W5 model and skill commands.",
    ("app.services.guest_links", "app.infrastructure.postgres.network_events"): "Sharing relocation commands.",
    ("app.services.notify", "app.infrastructure.postgres.notifications"):
        "Stage notification rows in legacy producers' sessions. Removal owner: Workflow.",
    ("app.services.badge", "app.infrastructure.postgres.notifications"):
        "Read the Notifications badge in the APNs fanout session. Removal owner: push delivery, not yet in a slice.",
}
# These imports are permitted by the tier rules and tracked until their owners move them.
TEMPORARY_IMPORTS = {
    ("app.infrastructure.postgres.bot_tools", "app.services.message_attachments", "resolve_sender"):
        "Sharing/Workspace push 2: project the signed sender for BotRoomReadFacts.rooms.",
    ("app.infrastructure.postgres.bot_tools", "app.services.visibility", "can_view_channel"):
        "Sharing/Workspace push 2: read the requester's existing room visibility for BotRoomReadFacts.rooms.",
    ("app.infrastructure.bot_post_runtime", "app.services.grokbot_agent", "touch_contact"):
        "Agent runtimes (P23–P25): commit contact before dispatching a tool with free context.",
    ("app.infrastructure.bot_post_runtime", "app.services.cloud_agent", "_post_response"):
        "Agent runtimes (P23–P25): deliver free posts and context replies through the hosted runtime.",
    ("app.infrastructure.postgres.room_messages", "app.services", "room_routing"):
        "Room recipient selection (P21): get deterministic and model-based targets from the legacy routing service.",
    ("app.infrastructure.postgres.room_messages", "app.services.room_notices", "stage_system_notice"):
        "Router provider and notices (P28): append quiet notices in the room post's transaction.",
    ("app.infrastructure.postgres.deferred_routing", "app.services", "room_routing"):
        "Room recipient selection (P21): ask the legacy recipient model before applying a deferred choice.",
    ("app.infrastructure.postgres.room_completion", "app.services", "room_completion"):
        "Room recipient selection (P21): prepare and apply the continuation of a saved answer.",
    ("app.routers.events", "app.services.room_completion", "latest_human"):
        "Room recipient selection (P21): check the current root before manual continuation.",
    ("app.infrastructure.postgres.room_messages", "app.services.review_handoff", "reviewer_targets"):
        "Workflow slice: review handoff reads the owned request right.",
    ("app.infrastructure.postgres.scheduled_messages", "app.access", "verify_workspace_access"):
        "Sharing/Workspace push 2: the Access fact for scheduled event writes.",
    ("app.infrastructure.postgres.access", "app.access", "approval_decision_actor"):
        "Sharing/Workspace push 2: the role and profile fact after the approval lock.",
    ("app.infrastructure.postgres.access", "app.access", "verify_workspace_access"):
        "Sharing/Workspace push 2: Workspace facts for policy replacement, notification id operations, Routine requests and shared event staging.",
    ("app.infrastructure.postgres.approvals", "app.access", "resolve_current_user"):
        "Sharing/Workspace push 2: the profile read for the policy editor.",
    ("app.infrastructure.postgres.approvals", "app.services.approval_cards", "linked_task"):
        "Tasks slice: the linked task read before approval parking or restoration.",
    ("app.infrastructure.postgres.held_work", "app.services.approval_cards", "linked_task"):
        "Tasks slice: look up the linked task before parking or releasing held work.",
    ("app.infrastructure.postgres.agent_sharing", "app.services.access_model", "can_manage"):
        "Sharing/Workspace push 2: the resource-management fact for grant operations.",
    ("app.infrastructure.postgres.agent_sharing", "app.services.access_model", "grantee_label"):
        "Sharing/Workspace push 2: the grantee label and identifier fallback for grant previews.",
    ("app.infrastructure.postgres.held_work", "app.services.access_model", "can_use_service"):
        "Sharing/Workspace push 2: the fresh service act fact before held release.",
    ("app.infrastructure.postgres.request_rights", "app.services.access_model", "can_use_service"):
        "Sharing/Workspace push 2: service act for starter authorization and service listings.",
    ("app.infrastructure.postgres.room_messages", "app.services.access_model", "can_use_service"):
        "Sharing/Workspace push 2: service act for room message routing.",
    ("app.infrastructure.postgres.request_rights", "app.services.access_model", "can_start_agent_thread"):
        "Sharing/Workspace push 2: the explicit-start fact for agent starter authorization.",
    ("app.routers.events", "app.services.access_model", "can_start_agent_thread"):
        "Sharing/Workspace push 2: explicit start for raw room creation.",
    ("app.routers.network", "app.services.access_model", "can_start_agent_thread"):
        "Sharing/Workspace push 2: explicit start in discovery capabilities.",
    ("app.infrastructure.postgres.request_rights", "app.services.access_model", "explicit_agent_access"):
        "Sharing/Workspace push 2: explicit act facts for the bulk room roster.",
    ("app.infrastructure.postgres.request_rights", "app.services.access_model", "explain"):
        "Sharing/Workspace push 2: explicit act without room sharing for a single room request.",
    ("app.infrastructure.postgres.watches", "app.services.access_model", "can_use_agent"):
        "Sharing/Workspace push 2: the agent act fact used by Watch.",
    ("app.routers.network", "app.services.access_model", "agent_usable_by"):
        "Sharing/Workspace push 2: bulk live act in discovery.",
    ("app.routers.sharing", "app.services.access_model", "agent_usable_by"):
        "Sharing/Workspace push 2: bulk live act in the room roster and agent directory.",
    ("app.routers.agent_profile", "app.services.access_model", "agent_usable_by"):
        "Sharing/Workspace push 2: bulk live act for the agent profile.",
    ("app.routers.agent_profile", "app.services.visibility", "can_use_agent"):
        "Sharing/Workspace push 2: generic agent act for the agent profile.",
    ("app.routers.sharing", "app.services.visibility", "can_use_agent"):
        "Sharing/Workspace push 2: generic agent act for pinning an agent.",
    ("app.infrastructure.postgres.rooms", "app.services.access_model", "can_use_agent"):
        "Sharing/Workspace push 2: generic agent act for room lifecycle and raw room members.",
    ("app.services.bot_reactions", "app.services.access_model", "can_use_agent"):
        "Sharing/Workspace push 2: generic agent act at the bot reaction entry.",
    ("app.infrastructure.postgres.issue_discussion", "app.services.access_model", "explain"):
        "Sharing/Workspace push 2: the explicit agent act fact used by Issues.",
    ("app.routers.network", "app.services.visibility", "hidden_agent_names"):
        "Sharing/Workspace push 2: bulk directory visibility in discovery.",
    ("app.routers.sharing", "app.services.visibility", "hidden_agent_names"):
        "Sharing/Workspace push 2: bulk visibility in the agent directory.",
    ("app.routers.workspaces", "app.services.access_model", "hidden_agent_names"):
        "Sharing/Workspace push 2: bulk visibility in Workspace reads.",
    ("app.infrastructure.postgres.room_messages", "app.services.visibility", "hidden_agent_names"):
        "Sharing/Workspace push 2: bulk visibility in room routing.",
    ("app.infrastructure.postgres.access", "app.services.room_agent_event_access", "scoped_node"):
        "Sharing/Workspace push 2: the scoped connection lookup for an event write.",
    ("app.infrastructure.postgres.notifications", "app.services.visibility", "hidden_channel_names"):
        "Sharing/Workspace push 2: the room visibility fact for the notification inbox.",
    ("app.infrastructure.postgres.public_shares", "app.services.workspace_directory", "resolve_workspace"):
        "Sharing/Workspace push 2: locate the named Workspace before checking artifact credentials.",
    ("app.infrastructure.postgres.public_shares", "app.services.access_model", "workspace_human_role"):
        "Sharing/Workspace push 2: current membership of the link creator or approver.",
    ("app.infrastructure.postgres.public_shares", "app.services.access_model", "can_manage"):
        "Sharing/Workspace push 2: the artifact and embedded-image management facts.",
    ("app.infrastructure.postgres.public_shares", "app.services.access_model", "can_read_file"):
        "Sharing/Workspace push 2: file readability in the artifact link and embedded-image checks.",
    ("app.infrastructure.postgres.public_shares", "app.services.access_model", "can_read_knowledge"):
        "Knowledge slice: entry readability in the artifact link check.",
    ("app.infrastructure.postgres.public_shares", "app.services.knowledge_body", "read"):
        "Knowledge slice: the current entry body for copies and digests.",
    ("app.infrastructure.postgres.files", "app.access", "verify_workspace_access"):
        "Sharing/Workspace push 2: the Access facts for a file event's credential (FileEvents) "
        "and a file move's member check (FileAccess.credential_holds).",
    ("app.infrastructure.postgres.files", "app.services.access_model", "workspace_human_roles"):
        "Access: the PreviewTickets adapter reads a person's Workspace role itself, to rebuild a "
        "preview ticket's reader (PreviewTickets.role).",
    ("app.infrastructure.postgres.files", "app.models", "WorkspaceMember"):
        "Access: the PreviewTickets adapter reads an agent's membership itself, to rebuild a "
        "preview ticket's reader (PreviewTickets.agent_owner).",
    ("app.services.web_project_archive", "app.business.file_publications", "open_bundle"):
        "Sharing/Workspace: public shares open a web project's bundle through this forwarding module "
        "until they read bundles through Files' port.",
    ("app.services.web_project_archive", "app.business.file_publications", "valid_project_path"):
        "Sharing/Workspace: public shares check a bundle path through this forwarding module "
        "until they read bundles through Files' port.",
}
BRIDGE_RECEIVERS = ("app.services", "app.infrastructure", "app.business", "app.mods")
MESSAGE_STAGING_OWNERS = {
    "app.services.guest_links": "Sharing/Access",
    "app.services.workflow": "Workflow",
    "app.services.integrations": "Service integrations",
    "app.services.virtual_replies": "DM assistant notes",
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
# The hosted post callbacks also hand a composed dependency back at request time.
LEGACY_HOSTED_POST_BRIDGES = {
    ("app.services.cloud_agent.HostedPost", "watches",
     "app.read_composition.WatchFollowUpRunner"): "Agent runtimes",
}
HOSTED_POST_BINDINGS = ("_post_direct_reply", "_post_room_reply")
# Ordinary imports also appear in the post-startup object graph.
LEGACY_IMPORTED_GLOBALS = {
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


class AuditSource:
    """Share the production source snapshot across the static audits."""

    def __init__(self):
        self.paths = {}
        self.trees = {}
        self.imports = {}
        self.edges = {}

    def file(self, module):
        if module not in self.paths:
            self.paths[module] = module_file(module)
        return self.paths[module]

    def nodes(self, path):
        if path not in self.trees:
            source = path.read_text(encoding="utf-8-sig")
            self.trees[path] = tuple(ast.walk(ast.parse(source, filename=str(path))))
        return self.trees[path]

    def imports_from(self, module, path):
        if (module, path) not in self.imports:
            self.imports[module, path] = tuple(imported_modules(module, path, self))
        return self.imports[module, path]

    def edges_from(self, module):
        if module not in self.edges:
            edges = []
            if (path := self.file(module)) is not None:
                relative = path.relative_to(BACKEND).as_posix()
                for line, imported in self.imports_from(module, path):
                    if imported == "app" or imported.startswith("app."):
                        parts = imported.split(".")
                        parents = tuple(".".join(parts[:length]) for length in range(1, len(parts) + 1))
                        edges.append((imported, f"{relative}:{line} -> {imported}", is_forbidden(imported), parents))
            self.edges[module] = edges
        return self.edges[module]


@pytest.fixture(scope="module")
def audit_source():
    return AuditSource()


def imported_modules(module, path, source):
    package = module if path.name == "__init__.py" else module.rpartition(".")[0]
    nodes = source.nodes(path)
    loaders = {
        "__import__": "__import__",
        "builtins.__import__": "__import__",
        "importlib.import_module": "import_module",
    }
    for node in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "importlib":
                    loaders[f"{alias.asname or alias.name}.import_module"] = "import_module"
                if alias.name == "builtins":
                    loaders[f"{alias.asname or alias.name}.__import__"] = "__import__"
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if (node.module, alias.name) in (("importlib", "import_module"), ("builtins", "__import__")):
                    loaders[alias.asname or alias.name] = alias.name

    for node in nodes:
        if isinstance(node, ast.Call):
            function = node.func
            if isinstance(function, ast.Name):
                loader = loaders.get(function.id)
            elif isinstance(function, ast.Attribute) and isinstance(function.value, ast.Name):
                loader = loaders.get(f"{function.value.id}.{function.attr}")
            else:
                loader = None
            if loader:
                yield from string_imports(node, loader, module, package, path, source)
        elif isinstance(node, ast.Import):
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
                        and (candidate in FORBIDDEN or source.file(candidate) is not None)):
                    yield node.lineno, candidate


def string_imports(node, loader, module, package, path, source):
    keywords = {keyword.arg: keyword.value for keyword in node.keywords}
    name = node.args[0] if node.args else keywords.get("name")
    location = f"{path}:{node.lineno}"
    assert isinstance(name, ast.Constant) and isinstance(name.value, str), f"{location}: non-literal import"
    imported = name.value
    if loader == "import_module" and imported.startswith("."):
        relative_to = node.args[1] if len(node.args) > 1 else keywords.get("package")
        if isinstance(relative_to, ast.Name) and relative_to.id in ("__package__", "__name__"):
            relative_to = package if relative_to.id == "__package__" else module
        else:
            assert isinstance(relative_to, ast.Constant) and isinstance(relative_to.value, str), (
                f"{location}: non-literal import package"
            )
            relative_to = relative_to.value
        imported = resolve_name(imported, relative_to)

    if loader == "__import__":
        level = node.args[4] if len(node.args) > 4 else keywords.get("level", ast.Constant(0))
        assert isinstance(level, ast.Constant) and isinstance(level.value, int), f"{location}: non-literal import level"
        if level.value:
            imported = resolve_name("." * level.value + imported, package)
        fromlist = node.args[3] if len(node.args) > 3 else keywords.get("fromlist", ast.Tuple(elts=[]))
        if not (isinstance(fromlist, ast.Constant) and fromlist.value is None):
            assert isinstance(fromlist, (ast.List, ast.Tuple)), f"{location}: non-literal import fromlist"
            for item in fromlist.elts:
                assert isinstance(item, ast.Constant) and isinstance(item.value, str), f"{location}: non-literal import member"
                candidate = f"{imported}.{item.value}"
                if is_forbidden(candidate) or source.file(candidate) is not None:
                    yield node.lineno, candidate
    yield node.lineno, imported


def forbidden_paths(root, exceptions, source=None):
    if source is None:
        source = AuditSource()
    pending = deque([(root, None, ())])
    visited = set()
    violations = []
    used_exceptions = set()
    while pending:
        module, first_import, via = pending.popleft()
        state = (module, first_import)
        if state in visited or (module == root and first_import is not None):
            continue
        visited.add(state)
        for imported, edge, forbidden, parents in source.edges_from(module):
            route = (*via, edge)
            entry = first_import or imported
            dependency = (entry, (module, imported))
            if forbidden:
                if dependency in exceptions:
                    used_exceptions.add(dependency)
                else:
                    violations.append(route)
                continue
            pending.extend((parent, entry, route) for parent in parents)
    return violations, used_exceptions


def test_infrastructure_does_not_import_boundary_or_routers(audit_source):
    exceptions = {**LEGACY_EDGES, **STANDING_EDGES}
    ordinary = [pair for pair in exceptions if not is_forbidden(pair[1])]
    assert not ordinary, f"Exceptions must end at a forbidden import: {ordinary}"
    assert all(edge in exceptions for _, _, edge in ADAPTER_EDGE_EXCEPTIONS)
    violations, used = adapter_boundary_imports(audit_source)
    assert_listed(used, ADAPTER_EDGE_EXCEPTIONS)
    assert not violations, "\n\n".join("\n".join(path) for path in violations)


def adapter_boundary_imports(source=None):
    if source is None:
        source = AuditSource()
    violations = []
    used = set()
    for root, _ in sources_in("infrastructure"):
        paths, edges = forbidden_paths(
            root, {(entry, edge) for allowed_root, entry, edge in ADAPTER_EDGE_EXCEPTIONS if allowed_root == root}, source,
        )
        violations.extend(paths)
        used.update((root, entry, edge) for entry, edge in edges)
    return violations, used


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


def direct_boundary_imports(source=None):
    if source is None:
        source = AuditSource()
    boundary_modules = ("app.boundary", "app.routers", "app.main", COMPOSITION)
    return {
        (module, imported)
        for module, path in sources_in()
        for _, imported in source.imports_from(module, path)
        if is_forbidden(imported) and (
            imported == COMPOSITION or imported.startswith(COMPOSITION + ".")
            or not any(module == prefix or module.startswith(prefix + ".") for prefix in boundary_modules)
        )
    }


def test_direct_boundary_imports_are_listed(audit_source):
    assert_listed(direct_boundary_imports(audit_source), {**LEGACY_EDGES, **STANDING_EDGES})


REMOVED_WORKSPACE_PIPELINE = re.compile(
    r"\b(?:pipeline_factory|AuthMod|WorkspaceMod|PersistenceMod|_emit_event_blocking|_route_with_llm)\b"
    r"|\bapp\.mods\b|\bfrom\s+app\s+import\s+mods\b|\bapp[/\\]mods[/\\]"
)
LEGACY_EMITTER = re.compile(r"\b_emit_event\b")
PIPELINE_COMPONENT = re.compile(
    r"\b(?:onm_pipeline|PipelineContext|Pipeline|GuardMod|TransformMod|ObserveMod)\b",
)
SOURCE_SUFFIXES = {".py", ".pyw", ".sh", ".bash", ".zsh", ".ps1", ".psm1", ".cmd", ".bat",
                   ".js", ".mjs", ".cjs", ".ts", ".tsx", ".yml", ".yaml", ".fsx"}


def pipeline_references(root, paths):
    for path in paths:
        relative = path.as_posix()
        if (path.suffix not in SOURCE_SUFFIXES and path.name not in {"Dockerfile", "Makefile"}
                or relative == "workspace/backend/tests/test_infrastructure_imports.py" or not (root / path).is_file()):
            continue
        for number, line in enumerate((root / path).read_text(encoding="utf-8-sig").splitlines(), 1):
            if (REMOVED_WORKSPACE_PIPELINE.search(line)
                    or (not relative.startswith("sdk/") and LEGACY_EMITTER.search(line))
                    or (relative.startswith("workspace/backend/app/") and PIPELINE_COMPONENT.search(line))):
                yield f"{relative}:{number}"


def test_workspace_production_has_no_event_pipeline():
    root = BACKEND.parents[1]
    files = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
                           cwd=root, check=True, capture_output=True).stdout.decode().split("\0")
    references = list(pipeline_references(root, map(Path, filter(None, files))))
    assert not references, "Workspace event pipeline references: " + ", ".join(references)


def test_pipeline_scan_catches_a_retired_import_in_an_operations_script(tmp_path):
    script = Path("workspace/operations/digitalocean/probe_router.py")
    sdk = Path("sdk/src/openagents/sdk/onm_pipeline.py")
    for path in (script, sdk):
        (tmp_path / path).parent.mkdir(parents=True)
    (tmp_path / script).write_text("def probe():\n    from app.mods.workspace_mod import _route_with_llm\n",
                                   encoding="utf-8")
    (tmp_path / sdk).write_text("from openagents.sdk.onm_mods import PipelineContext\n", encoding="utf-8")
    assert list(pipeline_references(tmp_path, [script, sdk])) == [f"{script.as_posix()}:2"]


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
    adapter = PostgresRoomPosting(probe.injected_callback, object(), object())
    assert adapter.follow_ups is probe.injected_callback
    # This service module is a composition callback, so no adapter imports it.
    with pytest.raises(AssertionError, match=r"Unlisted edges:.*app.services.probe.*app.boundary"):
        assert_listed(direct_boundary_imports(), {})


def test_legacy_adapter_imports_are_listed(audit_source):
    edges = {
        (module, imported)
        for package in ("routers", "boundary", "services", "mods", "main")
        for module, path in sources_in(package)
        for _, imported in audit_source.imports_from(module, path)
        if imported == "app.infrastructure" or imported.startswith("app.infrastructure.")
    }
    assert_listed(edges, LEGACY_ADAPTER_IMPORTS)


def test_temporary_import_inventory_has_no_stale_entries(audit_source):
    for source, module, name in TEMPORARY_IMPORTS:
        path = audit_source.file(source)
        assert path is not None, f"Remove stale temporary import: {source}"
        imports = audit_source.nodes(path)
        assert any(isinstance(node, ast.ImportFrom) and node.module == module and node.level == 0
                   and any(alias.name == name for alias in node.names) for node in imports), (
            f"Remove stale temporary import: {source} -> {module}.{name}"
        )


def _is_receiver(module):
    return any(module == prefix or module.startswith(prefix + ".") for prefix in BRIDGE_RECEIVERS)


def _function_references(function, *, follow_receiver_globals=False):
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
            if not follow_receiver_globals and _is_receiver(owner) and not isinstance(value, ModuleType):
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


def _object_references(value, *, follow_receiver_globals=False):
    if isinstance(value, FunctionType):
        yield from _function_references(value, follow_receiver_globals=follow_receiver_globals)
    elif isinstance(value, MethodType):
        yield value.__func__
        yield value.__self__
    elif isinstance(value, partial):
        yield value.func
        yield value.args
        yield value.keywords
        yield vars(value)
    elif isinstance(value, (dict, tuple, list, set, frozenset)):
        if isinstance(value, dict):
            snapshot = dict.copy(value)
            yield from snapshot.keys()
            yield from snapshot.values()
        else:
            yield from value
        if type(value) not in (dict, tuple, list, set, frozenset):
            yield from _stored_references(value)
    elif isinstance(value, ModuleType):
        return
    elif isinstance(value, (staticmethod, classmethod)):
        yield value.__func__
    elif isinstance(value, type):
        if value.__module__.startswith(("app.", "tests.")):
            yield from (item for name, item in vars(value).copy().items()
                        if not name.startswith("__") or isinstance(item, (FunctionType, staticmethod, classmethod)))
            yield from value.__bases__
    elif not isinstance(value, (str, bytes, int, float, complex, type(None))):
        yield from _stored_references(value)


def _stored_references(value):
    try:
        yield object.__getattribute__(value, "__dict__")
    except AttributeError:
        pass
    for owner in type(value).__mro__:
        if owner.__module__.startswith(("app.", "tests.")):
            yield owner
    yield from (field for _, field in _slot_fields(value))


def test_object_references_snapshots_dictionary_before_yielding_children():
    bindings = {"existing": object()}
    existing = bindings["existing"]
    references = _object_references(bindings)

    assert next(references) == "existing"
    bindings["imported_during_walk"] = object()

    assert list(references) == [existing]


def _slot_fields(value):
    for owner in type(value).__mro__:
        for name, descriptor in vars(owner).copy().items():
            if isinstance(descriptor, MemberDescriptorType):
                try:
                    yield name, descriptor.__get__(value)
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

    # Build the reverse graph once, stopping at Boundary callables.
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

    # Propagate Boundary targets together. A path through a receiver counts
    # for any root, while a path without one counts only for receiver roots.
    receivers = {key for key, value in objects.items() if _receiver_node(value)}
    reached = {}
    queued = {}
    todo = deque()

    def propagate(key, through_receiver, targets_mask):
        step = key, through_receiver or key in receivers
        known = reached.get(step, 0)
        added = targets_mask & ~known
        if added:
            reached[step] = known | added
            if step not in queued:
                todo.append(step)
            queued[step] = queued.get(step, 0) | added

    target_labels = list(dict.fromkeys(target for _, target in targets))
    target_bits = {label: 1 << index for index, label in enumerate(target_labels)}
    for key, target in targets:
        propagate(key, False, target_bits[target])
    while todo:
        step = todo.popleft()
        current, through_receiver = step
        added = queued.pop(step)
        for parent in parents.get(current, ()):
            propagate(parent, through_receiver, added)

    bridges = set()
    for key, aliases in roots.items():
        via_receiver = reached.get((key, True), 0)
        for module, name, receiver_root in aliases:
            mask = via_receiver | reached.get((key, False), 0) if receiver_root else via_receiver
            while mask:
                lowest = mask & -mask
                bridges.add((module, name, target_labels[lowest.bit_length() - 1]))
                mask ^= lowest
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


def _request_bridge_target(value):
    if isinstance(value, ModuleType):
        return value.__name__ if is_forbidden(value.__name__) else None
    if isinstance(value, MethodType):
        value = value.__func__
    if isinstance(value, FunctionType):
        module = value.__globals__.get("__name__", "")
        name = value.__qualname__
    else:
        owner = value if isinstance(value, type) else type(value)
        module, name = owner.__module__, owner.__qualname__
    return f"{module}.{name}" if is_forbidden(module) else None


def _request_bridge_targets(value):
    """Follow stored Python references and named globals without calling the returned dependencies."""
    pending = [value]
    seen = {}
    while pending:
        value = pending.pop()
        if id(value) in seen:
            continue
        seen[id(value)] = value
        if target := _request_bridge_target(value):
            yield target
        else:
            pending.extend(_object_references(value, follow_receiver_globals=True))


def _hosted_post_bridges(result):
    receiver = f"{type(result).__module__}.{type(result).__qualname__}"
    fields = (*getattr(result, "__dict__", {}).items(), *_slot_fields(result))
    return {(receiver, field, target) for field, value in fields
            for target in _request_bridge_targets(value)}


async def _post_hosted_reply(db, workspace, binding):
    from app.event_context import EventContext
    from app.models import Workspace
    from app.services import cloud_agent
    from openagents.core.onm_events import Event

    direct = binding == "_post_direct_reply"
    workspace_id = workspace["id"]
    sender = "openagents:agent-alpha"
    target = "human:test@example.com" if direct else "channel/" + workspace["channel"]["name"]
    event = Event(type="workspace.message.posted", source=sender, target=target,
                  payload={"content": "Hosted reply", "message_type": "chat"}, metadata={},
                  visibility="direct" if direct else "channel", network=workspace_id)
    context = EventContext(network_id=workspace_id, agent_address=sender, db=db,
                           workspace=db.get(Workspace, workspace_id), token=workspace["token"])
    return await getattr(cloud_agent, binding)(event, context)


@pytest.mark.asyncio
@pytest.mark.parametrize("binding", HOSTED_POST_BINDINGS)
async def test_hosted_post_request_bridges_are_listed(db, workspace, binding):
    result = await _post_hosted_reply(db, workspace, binding)
    assert_listed(_hosted_post_bridges(result), LEGACY_HOSTED_POST_BRIDGES)


@pytest.mark.asyncio
@pytest.mark.parametrize("binding", HOSTED_POST_BINDINGS)
@pytest.mark.parametrize("storage", ("method", "attribute", "slot"))
async def test_hosted_post_request_audit_rejects_an_extra_bound_method(db, workspace, monkeypatch, binding, storage):
    from app.services import cloud_agent

    original = getattr(cloud_agent, binding)

    class AttributeHooks(dict):
        pass

    class SlotHooks(dict):
        __slots__ = ("wake",)

    async def hand_off_extra_method(event, context):
        result = await original(event, context)
        method = result.watches.wake_watchers
        if storage == "method":
            extra = method
        else:
            extra = AttributeHooks() if storage == "attribute" else SlotHooks()
            extra.wake = method
        object.__setattr__(result, "extra", extra)
        return result

    monkeypatch.setattr(cloud_agent, binding, hand_off_extra_method)
    result = await _post_hosted_reply(db, workspace, binding)
    with pytest.raises(AssertionError, match=r"Unlisted edges:.*'extra'.*WatchFollowUpRunner\.wake_watchers"):
        assert_listed(_hosted_post_bridges(result), LEGACY_HOSTED_POST_BRIDGES)


def test_hosted_post_request_audit_follows_wrapped_callable_and_object(integration_app):
    from app.boundary.conversations import post_hosted_room_reply
    from app.boundary.watches import watch_follow_up
    from app.routers.watches import CreateWatchRequest

    runner = watch_follow_up()

    def wrapper():
        return runner.wake_watchers

    class SlottedResult:
        __slots__ = ("extra",)

    result = SlottedResult()
    result.extra = {"callbacks": [partial(post_hosted_room_reply), wrapper],
                    "request": SimpleNamespace(type=CreateWatchRequest)}
    assert {(field, target) for _, field, target in _hosted_post_bridges(result)} == {
        ("extra", "app.boundary.conversations.post_hosted_room_reply"),
        ("extra", "app.read_composition.WatchFollowUpRunner"),
        ("extra", "app.routers.watches.CreateWatchRequest"),
    }


def test_startup_audits_detect_a_boundary_callback_given_to_the_composed_adapter(integration_app, monkeypatch):
    from app import read_composition
    from app.boundary.conversations import route_room_completion

    construct = read_composition.PostgresRoomPosting

    def construct_with_boundary_callback(_follow_ups, approvals, notifications):
        return construct(partial(route_room_completion), approvals, notifications)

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


def test_message_staging_bridge_owners_match_its_legacy_callers(audit_source):
    callers = set()
    for module, path in (*sources_in("services"), ("app.main", BACKEND / "app" / "main.py")):
        if module == "app.services.message_staging":
            continue
        for node in audit_source.nodes(path):
            if (isinstance(node, ast.ImportFrom) and node.module == "app.services.message_staging"
                    and any(name.name in {"stage_message", "try_stage_message", "try_stage_message_blocking"}
                            for name in node.names)):
                callers.add(module)
    assert_listed(callers, MESSAGE_STAGING_OWNERS)


@pytest.mark.parametrize("target", ["boundary", "main"])
def test_ordinary_imports_are_walked_even_if_listed_as_exceptions(tmp_path, monkeypatch, target):
    monkeypatch.setattr(sys.modules[__name__], "BACKEND", tmp_path)
    package = tmp_path / "app"
    package.mkdir()
    (package / "adapter.py").write_text("from app import helper\n", encoding="utf-8")
    (package / "helper.py").write_text(f"def load():\n    from app import {target}\n", encoding="utf-8")

    violations, used = forbidden_paths("app.adapter", {("app.helper", ("app.adapter", "app.helper"))})

    assert violations == [("app/adapter.py:1 -> app.helper", f"app/helper.py:2 -> app.{target}")]
    assert not used


@pytest.mark.parametrize("statement", [
    'import importlib; importlib.import_module("app.boundary")',
    'from importlib import import_module as load; load("..boundary", __package__)',
    'import builtins as py; py.__import__("app", fromlist=["boundary"])',
    '__import__("app.boundary")',
])
def test_both_static_scans_follow_string_imports_through_a_service(tmp_path, monkeypatch, statement):
    monkeypatch.setattr(sys.modules[__name__], "BACKEND", tmp_path)
    app = tmp_path / "app"
    (app / "services").mkdir(parents=True)
    (app / "infrastructure").mkdir()
    (app / "services" / "probe.py").write_text(f"def load_boundary():\n    {statement}\n", encoding="utf-8")
    (app / "infrastructure" / "probe.py").write_text("import app.services.probe\n", encoding="utf-8")

    assert direct_boundary_imports() == {("app.services.probe", "app.boundary")}
    violations, used = adapter_boundary_imports()
    assert violations == [
        ("app/infrastructure/probe.py:1 -> app.services.probe", "app/services/probe.py:2 -> app.boundary"),
    ]
    assert not used


def test_a_legacy_edge_only_applies_to_its_listed_adapter(tmp_path, monkeypatch):
    monkeypatch.setattr(sys.modules[__name__], "BACKEND", tmp_path)
    owned = "app.infrastructure.old_adapter"
    edge = ("app.services.old_service", "app.boundary")
    allowance = (owned, "app.services.old_service", edge)
    monkeypatch.setattr(sys.modules[__name__], "ADAPTER_EDGE_EXCEPTIONS", {allowance: "Legacy slice"})
    app = tmp_path / "app"
    (app / "services").mkdir(parents=True)
    (app / "infrastructure").mkdir()
    (app / "services" / "old_service.py").write_text("import app.boundary\n", encoding="utf-8")
    for name in ("old_adapter", "new_adapter"):
        (app / "infrastructure" / f"{name}.py").write_text("import app.services.old_service\n", encoding="utf-8")

    violations, used = adapter_boundary_imports()
    assert used == {allowance}
    assert violations == [
        ("app/infrastructure/new_adapter.py:1 -> app.services.old_service", "app/services/old_service.py:1 -> app.boundary"),
    ]


@pytest.mark.parametrize("importer", [
    "app.probe", "app.services.probe", "app.mods.probe", "app.routers.probe", "app.boundary.probe",
])
def test_only_main_can_import_the_composition_module(tmp_path, monkeypatch, importer):
    monkeypatch.setattr(sys.modules[__name__], "BACKEND", tmp_path)
    file = tmp_path.joinpath(*importer.split(".")).with_suffix(".py")
    file.parent.mkdir(parents=True)
    file.write_text("def bind():\n    from app import read_composition\n", encoding="utf-8")
    (tmp_path / "app" / "main.py").write_text("import app.read_composition\n", encoding="utf-8")

    actual = direct_boundary_imports()
    startup = ("app.main", COMPOSITION)
    assert startup in STANDING_EDGES
    assert actual == {startup, (importer, COMPOSITION)}
    with pytest.raises(AssertionError, match=r"Unlisted edges:.*app\.read_composition"):
        assert_listed(actual, {startup: STANDING_EDGES[startup]})

    if importer == "app.services.probe":
        infrastructure = tmp_path / "app" / "infrastructure"
        infrastructure.mkdir()
        (infrastructure / "probe.py").write_text("import app.services.probe\n", encoding="utf-8")
        violations, _ = adapter_boundary_imports()
        assert violations == [
            ("app/infrastructure/probe.py:1 -> app.services.probe", "app/services/probe.py:2 -> app.read_composition"),
        ]


def test_adapter_allowance_requires_its_own_first_import(tmp_path, monkeypatch):
    monkeypatch.setattr(sys.modules[__name__], "BACKEND", tmp_path)
    app = tmp_path / "app"
    (app / "services").mkdir(parents=True)
    (app / "infrastructure").mkdir()
    root = "app.infrastructure.old_adapter"
    adapter = app / "infrastructure" / "old_adapter.py"
    allowance = (root, "app.services.original_route", ("app.services.shared_service", "app.boundary"))
    listed = {allowance: "Legacy slice"}
    monkeypatch.setattr(sys.modules[__name__], "ADAPTER_EDGE_EXCEPTIONS", listed)

    (app / "services" / "shared_service.py").write_text("import app.boundary\n", encoding="utf-8")
    for route in ("original_route", "new_route"):
        (app / "services" / f"{route}.py").write_text("import app.services.shared_service\n", encoding="utf-8")

    adapter.write_text("import app.services.original_route\nimport app.services.new_route\n", encoding="utf-8")
    violations, used = adapter_boundary_imports()
    assert_listed(used, listed)
    assert violations == [(
        "app/infrastructure/old_adapter.py:2 -> app.services.new_route",
        "app/services/new_route.py:1 -> app.services.shared_service",
        "app/services/shared_service.py:1 -> app.boundary",
    )]

    adapter.write_text("import app.services.new_route\n", encoding="utf-8")
    _, used = adapter_boundary_imports()
    with pytest.raises(AssertionError, match=r"Remove stale edges:.*app\.services\.original_route"):
        assert_listed(used, listed)
