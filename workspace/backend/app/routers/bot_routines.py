"""REST for bots that bring their own routines (business/bot_routines.py).

Team side, a signed-in member of the Workspace:
  POST   /v1/workspaces/{id}/bot-pairing-codes        {} or {reconnect: agent_name}; {room} optional
  GET    /v1/workspaces/{id}/bot-pairing-codes/{code}  has the bot redeemed it?
  GET    /v1/bot-routines?network=                     linked bots, their routines and latest runs
  PATCH  /v1/bot-routines/{agent}/{key}?network=       {taken, room} or {taken, dm: true} (the caller's DM)
  GET    /v1/bot-routines/{agent}/{key}/runs?network=
  PATCH  /v1/bot-notices/{agent}/{key}?network=        {taken, room} or {taken, dm: true}: where a notice goes
  GET    /v1/bot-notices/{agent}/{key}/sent?network=   its latest messages
  DELETE /v1/bot-links/{agent}?network=                disconnect
  POST   /v1/workspaces/{id}/bot-pairing-codes        {source: true}: a code that connects a bot source
  GET    /v1/bot-sources?network=                      the connected sources
  GET    /v1/bot-sources/{id}/bots?network=            a source's bots, asked of it now
  POST   /v1/bot-sources/{id}/bots/{agent}/pair?network=   pair one: the code goes to the source
  DELETE /v1/bot-sources/{id}?network=                 stop using the source's key; its bots stay linked

Bot side, the code once and then the bot's own token (Authorization: Bearer pbt_…):
  POST   /v1/bots/redeem      {code, agent_name, display_name, answer_key}
  GET    /v1/bot/me
  DELETE /v1/bot/me
  PUT    /v1/bot/routines     {routines: [{key, name, what, schedule: {cron, timezone}, next_at, enabled}]}
  POST   /v1/bot/runs         {routine, run_id, due_at, started_at, finished_at, status, summary, message}
  PUT    /v1/bot/notices      {notices: [{key, name, what, loud}]}: what it sends when something happens
  POST   /v1/bot/messages     {text, room?, ref?} or {text, notice, ref?, summary?}: no room = the DM of whoever
                              paired it; a notice goes where the team chose for it

Source side, the code once (a code made with {source: true}):
  POST   /v1/bot-sources/redeem   {code, name, root_url, key}
"""

from datetime import datetime

from fastapi import APIRouter, Depends, Header, Path, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.boundary.bot_routines import (
    bot_payload, bot_refusal, bot_request, member_request, notice_bot_payload, notice_payload, redeemed_payload,
    routine_payload, run_payload, self_payload, sent_payload, source_bot_payload, source_payload, source_redeemed_payload, team_bot_payload,
)
from app.business.bot_routines import (
    BotMessage, BotRoutineRejected, DeclaredNotice, DeclaredRoutine, MintCode, Redeem, ReportedRun, SourceRedeem, TeamChoice,
    dm_person,
)
from app.database import get_db
from app.response import success_response


router = APIRouter(prefix="/v1", tags=["Bot routines"])


class MintCodeRequest(BaseModel):
    room: str | None = None
    reconnect: str | None = None
    source: bool = False


class SourceRedeemRequest(BaseModel):
    code: str
    name: str
    root_url: str
    key: str


class RedeemRequest(BaseModel):
    code: str
    agent_name: str
    display_name: str | None = None
    answer_key: str | None = None


class Schedule(BaseModel):
    cron: str
    timezone: str | None = None


class DeclaredRoutineBody(BaseModel):
    key: str
    name: str
    what: str | None = None
    schedule: Schedule
    next_at: datetime | None = None
    enabled: bool = True


class DeclareRequest(BaseModel):
    routines: list[DeclaredRoutineBody] = Field(default_factory=list)


class DeclaredNoticeBody(BaseModel):
    key: str
    name: str
    what: str | None = None
    loud: bool = False


class DeclareNoticesRequest(BaseModel):
    notices: list[DeclaredNoticeBody] = Field(default_factory=list)


class RunRequest(BaseModel):
    routine: str
    run_id: str
    due_at: datetime
    status: str
    summary: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    message: str | None = None


class MessageRequest(BaseModel):
    text: str
    room: str | None = None
    ref: str | None = None
    notice: str | None = None
    summary: str | None = None


class ChoiceRequest(BaseModel):
    taken: bool | None = None
    room: str | None = None
    dm: bool | None = None


# ── team side ───────────────────────────────────────────────────────────────

@router.post("/workspaces/{workspace_id}/bot-pairing-codes")
def mint_code(body: MintCodeRequest, workspace_id: str = Path(...), db: Session = Depends(get_db),
              authorization: str | None = Header(None)):
    try:
        with member_request(db, workspace_id, authorization, commit=True) as (ops, member):
            minted = ops.mint_code(member, MintCode(body.room, body.reconnect, body.source))
    except BotRoutineRejected as exc:
        return bot_refusal(exc)
    return success_response({"code": minted.code, "expiresAt": minted.expires_at.isoformat(),
                             "expiresInSeconds": 30 * 60})


@router.get("/workspaces/{workspace_id}/bot-pairing-codes/{code}")
def code_status(workspace_id: str = Path(...), code: str = Path(...), db: Session = Depends(get_db),
                authorization: str | None = Header(None)):
    try:
        with member_request(db, workspace_id, authorization) as (ops, member):
            status = ops.code_status(member, code)
    except BotRoutineRejected as exc:
        return bot_refusal(exc)
    return success_response({"redeemed": status.redeemed, "expired": status.expired,
                             "agentName": status.agent_name, "displayName": status.display_name})


@router.get("/bot-routines")
def team_bots(network: str = Query(...), db: Session = Depends(get_db), authorization: str | None = Header(None)):
    try:
        with member_request(db, network, authorization) as (ops, member):
            bots = ops.team_bots(member)
    except BotRoutineRejected as exc:
        return bot_refusal(exc)
    return success_response({"bots": [team_bot_payload(b) for b in bots]})


@router.patch("/bot-routines/{agent_name}/{key}")
def choose(body: ChoiceRequest, agent_name: str = Path(...), key: str = Path(...), network: str = Query(...),
           db: Session = Depends(get_db), authorization: str | None = Header(None)):
    try:
        with member_request(db, network, authorization, commit=True) as (ops, member):
            routine = ops.choose(member, agent_name, key, TeamChoice(body.taken, body.room, body.dm))
    except BotRoutineRejected as exc:
        return bot_refusal(exc)
    return success_response(routine_payload(routine))


@router.get("/bot-routines/{agent_name}/{key}/runs")
def runs(agent_name: str = Path(...), key: str = Path(...), network: str = Query(...),
         limit: int = Query(20, ge=1, le=20), db: Session = Depends(get_db), authorization: str | None = Header(None)):
    try:
        with member_request(db, network, authorization) as (ops, member):
            found = ops.runs(member, agent_name, key, limit)
    except BotRoutineRejected as exc:
        return bot_refusal(exc)
    return success_response({"runs": [run_payload(r) for r in found]})


@router.patch("/bot-notices/{agent_name}/{key}")
def choose_notice(body: ChoiceRequest, agent_name: str = Path(...), key: str = Path(...), network: str = Query(...),
                  db: Session = Depends(get_db), authorization: str | None = Header(None)):
    try:
        with member_request(db, network, authorization, commit=True) as (ops, member):
            notice = ops.choose_notice(member, agent_name, key, TeamChoice(body.taken, body.room, body.dm))
    except BotRoutineRejected as exc:
        return bot_refusal(exc)
    return success_response(notice_payload(notice))


@router.get("/bot-notices/{agent_name}/{key}/sent")
def notice_sent(agent_name: str = Path(...), key: str = Path(...), network: str = Query(...),
                limit: int = Query(20, ge=1, le=20), db: Session = Depends(get_db),
                authorization: str | None = Header(None)):
    try:
        with member_request(db, network, authorization) as (ops, member):
            found = ops.sent(member, agent_name, key, limit)
    except BotRoutineRejected as exc:
        return bot_refusal(exc)
    return success_response({"sent": [sent_payload(s) for s in found]})


@router.delete("/bot-links/{agent_name}")
def disconnect(agent_name: str = Path(...), network: str = Query(...), db: Session = Depends(get_db),
               authorization: str | None = Header(None)):
    try:
        with member_request(db, network, authorization, commit=True) as (ops, member):
            ops.disconnect(member, agent_name)
    except BotRoutineRejected as exc:
        return bot_refusal(exc)
    return success_response({"agentName": agent_name, "revoked": True})


@router.get("/bot-sources")
def sources(network: str = Query(...), db: Session = Depends(get_db), authorization: str | None = Header(None)):
    try:
        with member_request(db, network, authorization) as (ops, member):
            found = ops.sources(member)
    except BotRoutineRejected as exc:
        return bot_refusal(exc)
    return success_response({"sources": [source_payload(s) for s in found]})


@router.get("/bot-sources/{source_id}/bots")
def source_bots(source_id: str = Path(...), network: str = Query(...), db: Session = Depends(get_db),
                authorization: str | None = Header(None)):
    try:
        with member_request(db, network, authorization) as (ops, member):
            found = ops.source_bots(member, source_id)
    except BotRoutineRejected as exc:
        return bot_refusal(exc)
    return success_response({"bots": [source_bot_payload(b) for b in found]})


@router.post("/bot-sources/{source_id}/bots/{agent_name}/pair")
def pair_from_source(source_id: str = Path(...), agent_name: str = Path(...), network: str = Query(...),
                     db: Session = Depends(get_db), authorization: str | None = Header(None)):
    try:
        # The code is committed before the source gets it: the source redeems it at this Workspace.
        with member_request(db, network, authorization, commit=True) as (ops, member):
            plan = ops.plan_pair(member, source_id, agent_name)
        paired = ops.pair_through(plan)
    except BotRoutineRejected as exc:
        return bot_refusal(exc)
    return success_response({"agentName": agent_name, "paired": paired, "code": None if paired else plan.code})


@router.delete("/bot-sources/{source_id}")
def disconnect_source(source_id: str = Path(...), network: str = Query(...), db: Session = Depends(get_db),
                      authorization: str | None = Header(None)):
    try:
        with member_request(db, network, authorization, commit=True) as (ops, member):
            ops.disconnect_source(member, source_id)
    except BotRoutineRejected as exc:
        return bot_refusal(exc)
    return success_response({"id": source_id, "revoked": True})


# ── source side ─────────────────────────────────────────────────────────────

@router.post("/bot-sources/redeem")
def redeem_source(body: SourceRedeemRequest, db: Session = Depends(get_db)):
    try:
        with bot_request(db, None, redeeming=True) as (ops, _):
            source = ops.redeem_source(SourceRedeem(body.code, body.name, body.root_url, body.key))
    except BotRoutineRejected as exc:
        return bot_refusal(exc)
    return success_response(source_redeemed_payload(db, source))


# ── bot side ────────────────────────────────────────────────────────────────

@router.post("/bots/redeem")
def redeem(body: RedeemRequest, db: Session = Depends(get_db)):
    try:
        with bot_request(db, None, redeeming=True) as (ops, _):
            done = ops.redeem(Redeem(body.code, body.agent_name, body.display_name or body.agent_name,
                                     body.answer_key))
    except BotRoutineRejected as exc:
        return bot_refusal(exc)
    return success_response(redeemed_payload(db, done))


@router.get("/bot/me")
def me(db: Session = Depends(get_db), authorization: str | None = Header(None)):
    try:
        with bot_request(db, authorization) as (ops, link):
            found = ops.me(link)
    except BotRoutineRejected as exc:
        return bot_refusal(exc)
    return success_response(self_payload(found))


@router.delete("/bot/me")
def unlink(db: Session = Depends(get_db), authorization: str | None = Header(None)):
    try:
        with bot_request(db, authorization, commit=True) as (ops, link):
            ops.unlink(link)
    except BotRoutineRejected as exc:
        return bot_refusal(exc)
    return success_response({"revoked": True})


@router.put("/bot/routines")
def declare(body: DeclareRequest, db: Session = Depends(get_db), authorization: str | None = Header(None)):
    try:
        with bot_request(db, authorization, commit=True) as (ops, link):
            declared = ops.declare(link, [
                DeclaredRoutine(r.key, r.name, r.what or "", r.schedule.cron, r.schedule.timezone or "UTC",
                                r.next_at, r.enabled)
                for r in body.routines
            ])
            out = {"routines": [bot_payload(r) for r in declared]}
    except BotRoutineRejected as exc:
        return bot_refusal(exc)
    return success_response(out)


@router.put("/bot/notices")
def declare_notices(body: DeclareNoticesRequest, db: Session = Depends(get_db),
                    authorization: str | None = Header(None)):
    try:
        with bot_request(db, authorization, commit=True) as (ops, link):
            declared = ops.declare_notices(link, [DeclaredNotice(n.key, n.name, n.what or "", n.loud)
                                                  for n in body.notices])
            out = {"notices": [notice_bot_payload(n) for n in declared]}
    except BotRoutineRejected as exc:
        return bot_refusal(exc)
    return success_response(out)


@router.post("/bot/runs")
async def report(body: RunRequest, db: Session = Depends(get_db), authorization: str | None = Header(None)):
    try:
        with bot_request(db, authorization, commit=True) as (ops, link):
            run = await ops.report(link, ReportedRun(body.routine, body.run_id, body.due_at, body.status,
                                                     body.summary or "", body.started_at, body.finished_at,
                                                     body.message))
    except BotRoutineRejected as exc:
        return bot_refusal(exc)
    return success_response(run_payload(run))


@router.post("/bot/messages")
async def message(body: MessageRequest, db: Session = Depends(get_db), authorization: str | None = Header(None)):
    try:
        with bot_request(db, authorization, commit=True) as (ops, link):
            sent = await ops.message(link, BotMessage(body.text, body.room, body.ref, body.notice, body.summary))
    except BotRoutineRejected as exc:
        return bot_refusal(exc)
    return success_response({"messageId": sent.message_id, "room": None if dm_person(sent.room) else sent.room,
                             "dmOf": dm_person(sent.room), "notice": sent.notice})
