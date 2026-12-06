import ast
from importlib.util import resolve_name
from pathlib import Path


BUSINESS = Path(__file__).resolve().parents[1] / "app" / "business"
IO_LIBRARIES = {
    "aiosqlite", "alembic", "asyncpg", "boto3", "fastapi", "flask", "httpx",
    "kafka", "kombu", "nats", "openagents", "pika", "psycopg", "psycopg2",
    "redis", "requests", "sqlalchemy", "sqlite3", "starlette", "websockets",
}


def forbidden_imports(source, package):
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:
                module = resolve_name("." * node.level + module, package)
            modules = [f"app.{alias.name}" for alias in node.names] if module == "app" else [module]
        else:
            continue
        for module in modules:
            if module.split(".")[0] in IO_LIBRARIES or (
                module.startswith("app.") and module.split(".")[1] != "business"
            ):
                yield node.lineno, module


def test_business_does_not_import_adapters():
    files = tuple(BUSINESS.rglob("*.py"))
    assert files
    violations = []
    for file in files:
        package = ".".join(("app", "business", *file.relative_to(BUSINESS).parent.parts))
        violations.extend(f"{file}:{line}: {name}" for line, name in forbidden_imports(file.read_text("utf-8"), package))
    assert not violations, "\n".join(violations)


def test_rule_identifies_sqlalchemy_and_absolute_and_relative_adapter_imports():
    source = "from sqlalchemy import select\nimport app.boundary\nfrom .. import infrastructure\nfrom . import shared"
    assert set(forbidden_imports(source, "app.business")) == {
        (1, "sqlalchemy"), (2, "app.boundary"), (3, "app.infrastructure"),
    }
