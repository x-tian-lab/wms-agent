import asyncio
import hashlib
import hmac
import json
import logging
import os
from contextlib import asynccontextmanager, suppress
from uuid import uuid4
import httpx
from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import select, text
from dotenv import load_dotenv

load_dotenv()
from .storage import (
    Session,
    Conversation,
    Message,
    Event,
    Proposal,
    Request,
    initialize,
    engine,
    acquire_lease,
    renew_lease,
    release_lease,
)
from .team import Business, BusinessError, run_team, BUSINESS_URL, request_scope, set_shared_business_client
from .errors import PublicAgentError

logger = logging.getLogger("wms.agent")
SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}


@asynccontextmanager
async def lifespan(app):
    await asyncio.to_thread(initialize)
    try:
        async with httpx.AsyncClient(timeout=5) as health_client, httpx.AsyncClient(
            base_url=BUSINESS_URL, timeout=30
        ) as business_client:
            app.state.health_client = health_client
            app.state.business_client = business_client
            set_shared_business_client(business_client)
            yield
    finally:
        set_shared_business_client(None)
        await asyncio.to_thread(engine.dispose)


app = FastAPI(title="WMS Agent", lifespan=lifespan)
busy: set[str] = set()  # Diagnostic only. Database lease is authoritative across workers.


@app.post("/agent/internal/shutdown")
async def local_shutdown(x_local_shutdown: str | None = Header(default=None)):
    expected = os.getenv("LOCAL_SHUTDOWN_TOKEN", "")
    if not expected:
        raise HTTPException(404)
    if not x_local_shutdown or not hmac.compare_digest(expected, x_local_shutdown):
        raise HTTPException(403)
    server = getattr(app.state, "local_server", None)
    if server is None:
        raise HTTPException(503, "当前进程不是本地管理器启动")
    asyncio.get_running_loop().call_later(0.15, setattr, server, "should_exit", True)
    return {"status": "stopping"}


async def user(authorization):
    if not authorization:
        raise HTTPException(401, "需要登录")
    try:
        identity = await Business(authorization).request("GET", "/api/auth/me")
    except BusinessError as exc:
        if exc.status == 401:
            raise HTTPException(401, "登录已失效")
        if exc.status >= 500:
            raise HTTPException(503, "业务服务暂不可用，请稍后重试")
        raise HTTPException(exc.status, str(exc))
    except httpx.HTTPError:
        raise HTTPException(503, "业务服务暂不可用，请稍后重试")
    except Exception:
        raise HTTPException(401, "登录已失效")
    if "agent.use" not in identity.get("permissions", []):
        raise HTTPException(403, "当前角色没有Agent访问权限")
    return identity


def own(db, conversation_id, user_id):
    c = db.get(Conversation, conversation_id)
    if not c or c.user_id != user_id:
        raise HTTPException(404, "会话不存在")
    return c


class NewConversation(BaseModel):
    title: str = Field(default="新会话", min_length=1, max_length=120)


class Chat(BaseModel):
    content: str = Field(min_length=1, max_length=8000)
    request_id: str | None = Field(default=None, min_length=8, max_length=80, pattern=r"^[A-Za-z0-9_-]+$")


def _db_ping():
    with Session() as db:
        db.execute(text("SELECT 1"))


def _list_conversations(user_id: int, limit: int, offset: int):
    with Session() as db:
        rows = db.scalars(
            select(Conversation)
            .where(Conversation.user_id == user_id)
            .order_by(Conversation.created_at.desc())
            .offset(offset)
            .limit(limit)
        )
        return [{"id": c.id, "title": c.title, "created_at": c.created_at.isoformat()} for c in rows]


def _create_conversation(user_id: int, title: str):
    c = Conversation(id=str(uuid4()), user_id=user_id, title=title)
    with Session() as db:
        db.add(c)
        db.commit()
    return {"id": c.id, "title": c.title}


def _conversation_detail(cid: str, user_id: int, message_limit: int, event_limit: int, offset: int):
    with Session() as db:
        c = own(db, cid, user_id)
        msgs = db.scalars(
            select(Message).where(Message.conversation_id == cid).order_by(Message.id).offset(offset).limit(message_limit)
        )
        evs = db.scalars(
            select(Event).where(Event.conversation_id == cid).order_by(Event.id).offset(offset).limit(event_limit)
        )
        confirmed = db.scalars(
            select(Proposal).where(Proposal.conversation_id == cid, Proposal.document_id.is_not(None))
        )
        return {
            "id": c.id,
            "title": c.title,
            "messages": [{"role": m.role, "content": m.content} for m in msgs],
            "events": [json.loads(e.payload) | {"request_id": e.request_id} for e in evs],
            "confirmed_drafts": {p.id: p.document_id for p in confirmed},
        }


def _verify_owner(cid: str, user_id: int):
    with Session() as db:
        own(db, cid, user_id)


def _prepare_chat(cid: str, request_id: str, content: str, content_hash: str):
    with Session() as db:
        previous = db.get(Request, (cid, request_id))
        if previous and previous.content_hash != content_hash:
            raise HTTPException(409, "同一请求标识不能使用不同内容")
        if previous and previous.status == "completed":
            stored_events = [
                json.loads(e.payload)
                for e in db.scalars(
                    select(Event)
                    .where(Event.conversation_id == cid, Event.request_id == request_id)
                    .order_by(Event.id)
                )
            ]
            replay_events = [e for e in stored_events if e.get("type") != "done"]
            replay_events.append({"type": "answer_delta", "text": previous.answer})
            replay_events.append({"type": "done", "request_id": request_id, "replayed": True})
            return {"replayed": True, "events": replay_events}
        if not previous:
            db.add(Request(conversation_id=cid, request_key=request_id, content_hash=content_hash, status="running"))
            db.add(Message(conversation_id=cid, role="user", content=content))
        else:
            previous.status = "running"
        db.commit()
        history = [
            {"role": m.role, "content": m.content}
            for m in db.scalars(
                select(Message).where(Message.conversation_id == cid).order_by(Message.id.desc()).limit(20)
            )
        ][::-1]
        return {"replayed": False, "history": history}


def _persist_event(cid: str, request_id: str, event: dict):
    with Session() as db:
        db.add(Event(conversation_id=cid, request_id=request_id, payload=json.dumps(event, ensure_ascii=False)))
        db.commit()


def _complete_request(cid: str, request_id: str, answer: str):
    with Session() as db:
        record = db.get(Request, (cid, request_id))
        if record:
            record.status = "completed"
            record.answer = answer
        db.add(Message(conversation_id=cid, role="assistant", content=answer))
        db.commit()


def _mark_interrupted(cid: str, request_id: str):
    with Session() as db:
        record = db.get(Request, (cid, request_id))
        if record and record.status != "completed":
            record.status = "interrupted"
        db.add(Event(conversation_id=cid, request_id=request_id, payload=json.dumps({"type": "interrupted"})))
        db.commit()


def _mark_failed(cid: str, request_id: str):
    with Session() as db:
        record = db.get(Request, (cid, request_id))
        if record and record.status != "completed":
            record.status = "failed"
        db.commit()


def _get_proposal_payload(cid: str, pid: str, user_id: int) -> dict:
    with Session() as db:
        own(db, cid, user_id)
        proposal = db.get(Proposal, pid)
        if not proposal or proposal.conversation_id != cid:
            raise HTTPException(404, "草稿方案不存在")
        return json.loads(proposal.payload)


def _save_proposal_document(pid: str, doc_id: int):
    with Session() as db:
        proposal = db.get(Proposal, pid)
        if proposal:
            proposal.document_id = doc_id
            db.commit()


@app.get("/agent/health")
async def health():
    try:
        await asyncio.to_thread(_db_ping)
        response = await app.state.health_client.get(BUSINESS_URL + "/api/health")
        response.raise_for_status()
    except Exception:
        raise HTTPException(503, "数据库或业务服务尚未就绪")
    return {"status": "ok", "mode": os.getenv("LLM_MODE", "offline"), "database": "ok", "business": "ok"}


@app.get("/agent/conversations")
async def conversations(
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    authorization: str | None = Header(default=None),
):
    u = await user(authorization)
    return await asyncio.to_thread(_list_conversations, u["id"], limit, offset)


@app.post("/agent/conversations")
async def create(body: NewConversation, authorization: str | None = Header(default=None)):
    u = await user(authorization)
    return await asyncio.to_thread(_create_conversation, u["id"], body.title)


@app.get("/agent/conversations/{cid}")
async def detail(
    cid: str,
    limit: int = Query(default=500, ge=1, le=2000),
    offset: int = Query(default=0, ge=0),
    authorization: str | None = Header(default=None),
):
    u = await user(authorization)
    return await asyncio.to_thread(_conversation_detail, cid, u["id"], limit, limit, offset)


@app.post("/agent/conversations/{cid}/chat")
async def chat(cid: str, body: Chat, authorization: str | None = Header(default=None)):
    u = await user(authorization)
    owner = str(uuid4())
    request_id = body.request_id or str(uuid4())
    content_hash = hashlib.sha256(body.content.encode()).hexdigest()
    await asyncio.to_thread(_verify_owner, cid, u["id"])
    if not await asyncio.to_thread(acquire_lease, cid, owner):
        raise HTTPException(409, "此会话已有进行中的请求")
    busy.add(cid)
    try:
        prepared = await asyncio.to_thread(_prepare_chat, cid, request_id, body.content, content_hash)
    except Exception:
        busy.discard(cid)
        with suppress(Exception):
            await asyncio.to_thread(release_lease, cid, owner)
        raise

    if prepared["replayed"]:
        busy.discard(cid)
        with suppress(Exception):
            await asyncio.to_thread(release_lease, cid, owner)
        replay_events = prepared["events"]

        async def replay():
            for event in replay_events:
                yield "data: " + json.dumps(event, ensure_ascii=False) + "\n\n"

        return StreamingResponse(replay(), media_type="text/event-stream", headers=SSE_HEADERS)

    history = prepared["history"]

    async def stream():
        queue: asyncio.Queue = asyncio.Queue(maxsize=100)
        lease_lost = False
        terminal_sent = False

        async def emit(event):
            nonlocal terminal_sent
            # Text fragments are transport data; the completed answer is saved once in ai_message.
            if event.get("type") != "answer_delta":
                await asyncio.to_thread(_persist_event, cid, request_id, event)
            if event.get("type") in {"done", "error"}:
                terminal_sent = True
            if not asyncio.current_task().cancelling():
                await queue.put(event)

        async def produce():
            completed = False
            scope = request_scope.set(
                {
                    "cid": cid,
                    "request_id": request_id,
                    "owner": owner,
                    "permissions": u.get("permissions", []),
                    "proposal_written": False,
                }
            )
            try:
                answer = await run_team(body.content, history, authorization, emit)
                if not await asyncio.to_thread(renew_lease, cid, owner):
                    raise PublicAgentError("会话执行租约已失效，请重试")
                await asyncio.to_thread(_complete_request, cid, request_id, answer)
                completed = True
                await emit({"type": "done", "request_id": request_id})
            except asyncio.CancelledError:
                if not completed:
                    with suppress(Exception):
                        await asyncio.to_thread(_mark_interrupted, cid, request_id)
                raise
            except Exception as exc:
                logger.exception("Agent produce failed for conversation %s", cid)
                if not completed:
                    with suppress(Exception):
                        await asyncio.to_thread(_mark_failed, cid, request_id)
                    # Known parameter errors are safe; other exception details stay server-side.
                    message = str(exc) if isinstance(exc, PublicAgentError) else "Agent执行失败，请检查服务日志和模型配置"
                    with suppress(Exception):
                        await emit({"type": "error", "message": message})
            finally:
                request_scope.reset(scope)
                if not asyncio.current_task().cancelling():
                    with suppress(Exception):
                        await queue.put(None)

        task = asyncio.create_task(produce())

        async def heartbeat():
            nonlocal lease_lost
            try:
                while True:
                    await asyncio.sleep(10)
                    if not await asyncio.to_thread(renew_lease, cid, owner):
                        lease_lost = True
                        task.cancel()
                        return
            except asyncio.CancelledError:
                raise
            except Exception:
                lease_lost = True
                task.cancel()

        pulse = asyncio.create_task(heartbeat())
        try:
            while True:
                if task.done() and queue.empty():
                    if lease_lost and not terminal_sent:
                        yield "data: " + json.dumps(
                            {"type": "error", "message": "会话执行租约已失效，请重试"}, ensure_ascii=False
                        ) + "\n\n"
                    break
                getter = asyncio.create_task(queue.get())
                done, _ = await asyncio.wait({getter, task}, timeout=15, return_when=asyncio.FIRST_COMPLETED)
                if getter in done:
                    event = getter.result()
                    if event is None:
                        break
                    yield "data: " + json.dumps(event, ensure_ascii=False) + "\n\n"
                else:
                    getter.cancel()
                    with suppress(asyncio.CancelledError):
                        await getter
                    if task in done:
                        while not queue.empty():
                            event = queue.get_nowait()
                            if event is None:
                                break
                            yield "data: " + json.dumps(event, ensure_ascii=False) + "\n\n"
                        if lease_lost and not terminal_sent:
                            yield "data: " + json.dumps(
                                {"type": "error", "message": "会话执行租约已失效，请重试"}, ensure_ascii=False
                            ) + "\n\n"
                        break
                    yield ": heartbeat\n\n"
        finally:
            try:
                pulse.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await pulse
                task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await task
            finally:
                busy.discard(cid)
                with suppress(Exception):
                    await asyncio.to_thread(release_lease, cid, owner)

    return StreamingResponse(stream(), media_type="text/event-stream", headers=SSE_HEADERS)


@app.post("/agent/conversations/{cid}/drafts/{pid}/confirm")
async def confirm_draft(cid: str, pid: str, authorization: str | None = Header(default=None)):
    u = await user(authorization)
    payload = await asyncio.to_thread(_get_proposal_payload, cid, pid, u["id"])
    # Business service rechecks current documents.write permission, even on retries.
    try:
        result = await Business(authorization).request(
            "POST", "/api/documents", headers={"Idempotency-Key": "agent:" + pid}, json=payload
        )
    except BusinessError as exc:
        raise HTTPException(exc.status, str(exc))
    await asyncio.to_thread(_save_proposal_document, pid, result["id"])
    status = result.get("status") or "DRAFT"
    return {"id": result["id"], "status": status, "stock_changed": status == "APPROVED"}
