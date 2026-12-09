"""Knowledge read ports opened on the session of the current request."""

from contextlib import contextmanager

from app.business.files import AgentReader, reader_of
from app.business.knowledge import KnowledgePort
from app.business.knowledge_writes import KnowledgeWritePort
from app.services.bot_paging import Document, Page


_operations: KnowledgePort


def bind_knowledge(operations: KnowledgePort, open_scope):
    global _operations, _open_scope
    _operations, _open_scope = operations, open_scope


@contextmanager
def knowledge_reads(db, workspace_id):
    with _open_scope(db, workspace_id):
        yield _operations


def bind_knowledge_writes(operations: KnowledgeWritePort, open_scope):
    global _writes, _open_write_scope
    _writes, _open_write_scope = operations, open_scope


@contextmanager
def knowledge_writes(db, workspace=None, *, bot_workspace=None):
    with _open_write_scope(db, workspace, bot_workspace=bot_workspace):
        yield _writes


def knowledge_reader(viewer):
    return reader_of(viewer.kind, email=viewer.email, role=viewer.role, agent_name=viewer.agent_name,
                     owner_email=viewer.owner_email)


def search_knowledge_tool(db, workspace_id, agent_name, owner_email, args):
    with knowledge_reads(db, workspace_id) as knowledge:
        search = knowledge.tool_search(AgentReader(agent_name, owner_email), args.get("query"))
        page = Page.open(args, "knowledge-search", workspace_id, agent_name, owner_email, search.words)

        def items():
            for hit in search.from_offset(page.offset):
                entry = hit.entry
                description = hit.description()
                folder = f" · {entry.folder_path}" if entry.folder_path else ""
                yield f"- id {entry.id} · {entry.title}{folder}" + (f"\n  {description}" if description else "")

        empty = ("Nothing in the knowledge base you may read matches that."
                 if search.words else "The knowledge base has nothing you may read.")
        return page.render(items(), remaining="knowledge entries", empty=empty)


def read_knowledge_tool(db, workspace_id, agent_name, owner_email, args):
    with knowledge_reads(db, workspace_id) as knowledge:
        opened = knowledge.tool_read(AgentReader(agent_name, owner_email), args.get("id"))
        if opened is None:
            return None
        entry = opened.entry
        page = Page.open(args, "knowledge", workspace_id, agent_name, owner_email, entry.id, entry.updated_at)
        header = f"# {entry.title} (id {entry.id})" + (f"\nFolder: {entry.folder_path}" if entry.folder_path else "")
        return page.render([Document(opened.read_body())] if not page.offset else [], header=header,
                           remaining="knowledge text")
