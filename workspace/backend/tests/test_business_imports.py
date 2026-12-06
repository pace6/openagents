import ast
from importlib.util import resolve_name
from pathlib import Path


BUSINESS = Path(__file__).resolve().parents[1] / "app" / "business"
IO_LIBRARIES = {
    "aiohttp", "aiosqlite", "alembic", "anthropic", "asyncpg", "boto3", "botocore",
    "fastapi", "firebase_admin", "flask", "google", "grpc", "h2", "http", "httpx",
    "importlib", "jwt", "kafka", "kombu", "nats", "openagents", "openai", "pika",
    "playwright", "psycopg", "psycopg2", "redis", "requests", "smtplib", "sqlalchemy",
    "sqlite3", "starlette", "urllib", "urllib3", "uvicorn", "websockets",
}


def forbidden_imports(source, package):
    for node in ast.walk(ast.parse(source)):
        if ((isinstance(node, ast.Name) and node.id == "__import__") or
                (isinstance(node, ast.Attribute) and node.attr == "__import__")):
            yield node.lineno, "__import__"
        if isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:
                module = resolve_name("." * node.level + module, package)
            if module == "builtins" and any(alias.name == "__import__" for alias in node.names):
                yield node.lineno, "__import__"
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


def test_rule_identifies_web_messaging_and_dynamic_imports():
    source = """\
import http.client
import openai
from redis.asyncio import Redis
from importlib import import_module
from builtins import __import__ as load
__import__("app.services")
builtins.__import__("app.services")
"""
    assert set(forbidden_imports(source, "app.business")) == {
        (1, "http.client"), (2, "openai"), (3, "redis.asyncio"), (4, "importlib"),
        (5, "__import__"), (6, "__import__"), (7, "__import__"),
    }
