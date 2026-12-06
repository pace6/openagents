import ast
from collections import deque
from importlib.util import resolve_name
from pathlib import Path


BACKEND = Path(__file__).resolve().parents[1]
ADAPTER_MODULES = (
    "app.infrastructure.direct_message_effects",
    "app.infrastructure.postgres.conversations",
    "app.infrastructure.postgres.direct_messages",
)
FORBIDDEN = ("app.boundary", "app.routers", "app.pipeline_factory")
LEGACY_EDGES = {
    ("app.services.access_model", "app.services.yumi"):
        "legacy Access → Yumi; removed by the Sharing/Access slice of #139",
    ("app.access", "app.services.yumi"):
        "legacy Access → Yumi; removed by the Sharing/Access slice of #139",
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
                        and (is_forbidden(candidate) or module_file(candidate) is not None)):
                    yield node.lineno, candidate


def forbidden_path(root):
    pending = deque([(root, ())])
    visited = set()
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
            if (module, imported) in LEGACY_EDGES:
                continue
            edge = f"{path.relative_to(BACKEND).as_posix()}:{line} -> {imported}"
            route = (*via, edge)
            if is_forbidden(imported):
                return route
            parts = imported.split(".")
            for length in range(1, len(parts) + 1):
                pending.append((".".join(parts[:length]), route))


def test_direct_message_adapters_do_not_import_boundary_or_routers():
    stale = []
    for (source, target), reason in LEGACY_EDGES.items():
        path = module_file(source)
        if path is None or not any(imported == target for _, imported in imported_modules(source, path)):
            stale.append(f"{source} -> {target}: {reason}")
    assert not stale, "Remove stale import exceptions:\n" + "\n".join(stale)

    violations = [path for root in ADAPTER_MODULES if (path := forbidden_path(root))]
    assert not violations, "\n\n".join("\n".join(path) for path in violations)
