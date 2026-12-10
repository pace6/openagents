# -*- coding: utf-8 -*-
"""
The workspace's tools for bots that call no MCP server of ours.

POST /v1/bot-tools                    {reference, tool, args}: a run of Hermes or
                                      Pixel Bot, with the reference its input
                                      carried (services/bot_issues.py)
POST /v1/bot-tools/agent?network=     {agent_name, channel, requester, tool, args}:
                                      an agent through the connector, with its
                                      machine token (X-Workspace-Token)

Both answer {ok, text}: the text is what the bot reads back. The tools are the
issue tools Grok Bot and ChatGPT dots have over MCP.
"""

from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.boundary.bot_tool_dispatch import call_run_tool, connector_tool_access
from app.boundary.issue_tools import call_issue_tool
from app.business.bot_tools import ConnectorAccess
from app.database import get_db
from app.response import ResponseCode, json_response, success_response
from app.routers.network import _resolve_workspace, _verify_workspace_access
from app.services import bot_issues

router = APIRouter(prefix="/v1", tags=["Bot tools"])


class RunCall(BaseModel):
    reference: str = Field(max_length=2000)
    tool: str = Field(max_length=64)
    args: dict = Field(default_factory=dict)


class AgentCall(BaseModel):
    agent_name: str = Field(max_length=200)
    channel: str = Field(max_length=200)
    # The person whose message the agent is answering: "asker" gives them the issue.
    requester: Optional[str] = Field(default=None, max_length=320)
    tool: str = Field(max_length=64)
    args: dict = Field(default_factory=dict)


def _answer(result: dict):
    data = {"ok": not result.get("isError"), "text": result["content"][0]["text"]}
    if (result.get("_meta") or {}).get("status") == 400:
        return json_response(ResponseCode.BAD_REQUEST, data["text"], data=data)
    return success_response(data)


@router.post("/bot-tools")
def run_tool(body: RunCall, db: Session = Depends(get_db)):
    return _answer(call_run_tool(db, body.reference, body.tool, body.args))


@router.post("/bot-tools/agent")
def agent_tool(
    body: AgentCall,
    network: str = Query(...),
    db: Session = Depends(get_db),
    x_workspace_token: Optional[str] = Header(None),
):
    """The connector's issue tools. It needs a Workspace or unscoped connection credential, and a
    connection credential must belong to the device that runs the named agent: it answers 403 for a
    missing or refused credential or the wrong device, 404 for a missing or removed agent, and 422 for an
    unknown tool.
    """
    workspace = _resolve_workspace(db, network)
    # A machine credential only: a person opens issues through /v1/issues.
    if workspace is None or not x_workspace_token or not _verify_workspace_access(workspace, x_workspace_token, None):
        raise HTTPException(403, "A workspace or node token is needed")
    access = connector_tool_access(db, str(workspace.id), body.agent_name, x_workspace_token)
    if access is ConnectorAccess.MISSING_BOT:
        raise HTTPException(404, "No such agent in this workspace")
    if access is ConnectorAccess.DIFFERENT_NODE:
        raise HTTPException(403, "This computer does not run that agent")
    requester = (body.requester or "").strip().lower()
    asker = f"human:{requester}" if "@" in requester else ""
    if body.tool not in bot_issues.NAMES:
        raise HTTPException(422, "Unknown tool")
    return _answer(call_issue_tool(db, workspace.id, body.agent_name, body.tool, body.args,
                                    room=body.channel, asker=asker, network_entry=True))
