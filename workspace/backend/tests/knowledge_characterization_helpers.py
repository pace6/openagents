"""Stored Knowledge facts and real credentials for the characterization routes."""

from uuid import uuid4

from sqlalchemy import select

from app.models import CloudAgentConfig, EventRecord, KnowledgeBody, KnowledgeEntry, Workspace, WorkspaceMember
from app.services.bot_issues import run_reference


def seed_workspace(db, name, **fields):
    """Create a Workspace and return its identity and shared test credential."""
    row = Workspace(id=str(uuid4()), slug=name, name=name, password_hash=f"test-{name}", **fields)
    db.add(row)
    result = {"id": row.id, "slug": row.slug, "token": row.password_hash}
    db.commit()
    return result


def seed_entry(db, workspace, key, *, body="Stored Markdown", **fields):
    """Stage one metadata and Markdown pair without calling the operation under test."""
    entry = KnowledgeEntry(
        workspace_id=workspace["id"], id=key, slug=fields.pop("slug", key),
        title=fields.pop("title", key), created_by="human:writer@issue.test",
        content_size=len(body.encode("utf-8")), **fields,
    )
    db.add(entry)
    db.flush()
    db.add(KnowledgeBody(entry_id=key, content=body))
    return entry


def seed_bot(db, workspace, owner="writer@issue.test", provider="hermes"):
    """Persist the config and membership the real signed entries resolve."""
    cfg = CloudAgentConfig(
        workspace_id=workspace["id"], agent_name="knowledge-bot",
        model="knowledge-test", provider=provider, api_key="",
    )
    db.add_all([
        cfg,
        WorkspaceMember(workspace_id=workspace["id"], agent_name=cfg.agent_name, owner_email=owner, status="online"),
    ])
    db.commit()
    return cfg


def bot_token(cfg, source="human:writer@issue.test"):
    """Mint a production run reference for the persisted bot."""
    return run_reference(cfg, "channel/general", source)


def bot_call(client, token, operation, args):
    """Send a signed run tool invocation through HTTP."""
    return client.post("/v1/bot-tools", json={
        "reference": token, "tool": f"workspace_{operation}_knowledge", "args": args,
    })


def mcp_call(client, path, headers, tool, args):
    """Send a real JSON-RPC MCP invocation and return its tool result."""
    response = client.post(path, headers=headers, json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args},
    })
    assert response.status_code == 200, response.text
    return response.json()["result"]


def entry_events(db, workspace):
    """Read stored Knowledge events without relying on fan-out or cache hints."""
    return db.scalars(select(EventRecord).where(
        EventRecord.network_id == workspace["id"], EventRecord.type.like("workspace.knowledge.%"),
    )).all()
