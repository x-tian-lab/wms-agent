import asyncio
import json
import os
import httpx
import hmac
import hashlib
from contextlib import asynccontextmanager, suppress
from uuid import uuid4
from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import select, text
from dotenv import load_dotenv

load_dotenv()
from .storage import Session, Conversation, Message, Event, Proposal, Request, initialize, engine, acquire_lease, renew_lease, release_lease
from .team import Business, BusinessError, run_team, BUSINESS_URL, request_scope
from .errors import PublicAgentError


@asynccontextmanager
async def lifespan(app):
    initialize()
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            app.state.health_client=client
            yield
    finally:
        engine.dispose()


app = FastAPI(title="WMS Agent", lifespan=lifespan)
busy: set[str] = set()  # Diagnostic only. Database lease is authoritative across workers.


@app.post("/agent/internal/shutdown")
async def local_shutdown(x_local_shutdown: str | None = Header(default=None)):
    expected=os.getenv("LOCAL_SHUTDOWN_TOKEN", "")
    if not expected:
        raise HTTPException(404)
    if not x_local_shutdown or not hmac.compare_digest(expected,x_local_shutdown):
        raise HTTPException(403)
    server=getattr(app.state,"local_server",None)
    if server is None:
        raise HTTPException(503,"当前进程不是本地管理器启动")
    asyncio.get_running_loop().call_later(.15,setattr,server,"should_exit",True)
    return {"status":"stopping"}


async def user(authorization):
    if not authorization:
        raise HTTPException(401, "需要登录")
    try:
        identity = await Business(authorization).request("GET", "/api/auth/me")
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
    request_id: str | None = Field(default=None,min_length=8,max_length=80,pattern=r'^[A-Za-z0-9_-]+$')


@app.get("/agent/health")
async def health():
    try:
        with Session() as db:
            db.execute(text("SELECT 1"))
        response = await app.state.health_client.get(BUSINESS_URL + "/api/health")
        response.raise_for_status()
    except Exception:
        raise HTTPException(503, "数据库或业务服务尚未就绪")
    return {"status": "ok", "mode": os.getenv("LLM_MODE", "offline"), "database": "ok", "business": "ok"}


@app.get("/agent/conversations")
async def conversations(authorization: str | None = Header(default=None)):
    u = await user(authorization)
    with Session() as db:
        return [{"id": c.id, "title": c.title, "created_at": c.created_at.isoformat()}
                for c in db.scalars(select(Conversation).where(Conversation.user_id == u["id"]).order_by(Conversation.created_at.desc()).limit(100))]


@app.post("/agent/conversations")
async def create(body: NewConversation, authorization: str | None = Header(default=None)):
    u = await user(authorization)
    c = Conversation(id=str(uuid4()), user_id=u["id"], title=body.title)
    with Session() as db:
        db.add(c); db.commit()
    return {"id": c.id, "title": c.title}


@app.get("/agent/conversations/{cid}")
async def detail(cid: str, authorization: str | None = Header(default=None)):
    u = await user(authorization)
    with Session() as db:
        c = own(db, cid, u["id"])
        return {"id": c.id, "title": c.title,
                "messages": [{"role": m.role, "content": m.content} for m in db.scalars(select(Message).where(Message.conversation_id == cid).order_by(Message.id))],
                "events": [json.loads(e.payload) | {"request_id": e.request_id} for e in db.scalars(select(Event).where(Event.conversation_id == cid).order_by(Event.id))]}


@app.post("/agent/conversations/{cid}/chat")
async def chat(cid: str, body: Chat, authorization: str | None = Header(default=None)):
    u = await user(authorization)
    owner=str(uuid4());request_id=body.request_id or str(uuid4());content_hash=hashlib.sha256(body.content.encode()).hexdigest()
    with Session() as db:
        own(db, cid, u["id"])
    if not acquire_lease(cid,owner):raise HTTPException(409,"此会话已有进行中的请求")
    with Session() as db:
        busy.add(cid)
        try:
            previous=db.get(Request,(cid,request_id))
            if previous and previous.content_hash!=content_hash:raise HTTPException(409,"同一请求标识不能使用不同内容")
            if previous and previous.status=='completed':
                events=[{'type':'answer_delta','text':previous.answer},{'type':'done','request_id':request_id,'replayed':True}]
                release_lease(cid,owner);busy.discard(cid)
                async def replay():
                    for event in events:yield 'data: '+json.dumps(event,ensure_ascii=False)+'\n\n'
                return StreamingResponse(replay(),media_type='text/event-stream')
            if not previous:
                db.add(Request(conversation_id=cid,request_key=request_id,content_hash=content_hash,status='running'))
                db.add(Message(conversation_id=cid, role="user", content=body.content))
            else:previous.status='running'
            db.commit()
            history = [{"role": m.role, "content": m.content} for m in db.scalars(select(Message).where(Message.conversation_id == cid).order_by(Message.id.desc()).limit(20))][::-1]
        except Exception:
            busy.discard(cid)
            release_lease(cid,owner)
            raise

    async def stream():
        queue = asyncio.Queue(maxsize=100)

        async def emit(event):
            # Text fragments are transport data; the completed answer is saved once in ai_message.
            if event.get("type") != "answer_delta":
                with Session() as db:
                    db.add(Event(conversation_id=cid, request_id=request_id, payload=json.dumps(event, ensure_ascii=False))); db.commit()
            if not asyncio.current_task().cancelling():await queue.put(event)

        async def produce():
            scope=request_scope.set({'cid':cid,'request_id':request_id})
            try:
                answer = await run_team(body.content, history, authorization, emit)
                if not renew_lease(cid,owner):raise PublicAgentError('会话执行租约已失效，请重试')
                with Session() as db:
                    record=db.get(Request,(cid,request_id));record.status='completed';record.answer=answer
                    db.add(Message(conversation_id=cid, role="assistant", content=answer)); db.commit()
                await emit({"type": "done", "request_id": request_id})
            except asyncio.CancelledError:
                with Session() as db:
                    db.get(Request,(cid,request_id)).status='interrupted'
                    db.add(Event(conversation_id=cid, request_id=request_id, payload=json.dumps({"type": "interrupted"}))); db.commit()
                raise
            except Exception as exc:
                with Session() as db:
                    db.get(Request,(cid,request_id)).status='failed';db.commit()
                # Known parameter errors are safe; other exception details stay server-side.
                message = str(exc) if isinstance(exc, PublicAgentError) else "Agent执行失败，请检查服务日志和模型配置"
                await emit({"type": "error", "message": message})
            finally:
                request_scope.reset(scope)
                if not asyncio.current_task().cancelling():
                    await queue.put(None)

        task = asyncio.create_task(produce())
        async def heartbeat():
            try:
                while True:
                    await asyncio.sleep(10)
                    if not renew_lease(cid,owner):task.cancel();return
            except Exception:task.cancel()
        pulse=asyncio.create_task(heartbeat())
        try:
            while True:
                if task.done() and queue.empty():break
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15)
                except TimeoutError:
                    if task.done():break
                    yield ": heartbeat\n\n"; continue
                if event is None: break
                yield "data: " + json.dumps(event, ensure_ascii=False) + "\n\n"
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError): await task
            pulse.cancel()
            with suppress(asyncio.CancelledError):await pulse
            release_lease(cid,owner)
            busy.discard(cid)

    return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.post('/agent/conversations/{cid}/drafts/{pid}/confirm')
async def confirm_draft(cid:str,pid:str,authorization:str|None=Header(default=None)):
    u=await user(authorization)
    with Session() as db:
        own(db,cid,u['id']);proposal=db.get(Proposal,pid)
        if not proposal or proposal.conversation_id!=cid:raise HTTPException(404,'草稿方案不存在')
        payload=json.loads(proposal.payload)
    # Business service rechecks current documents.write permission, even on retries.
    try:result=await Business(authorization).request('POST','/api/documents',headers={'Idempotency-Key':'agent:'+pid},json=payload)
    except BusinessError as exc:raise HTTPException(exc.status,str(exc))
    with Session() as db:
        db.get(Proposal,pid).document_id=result['id'];db.commit()
    return {'id':result['id'],'status':'DRAFT','stock_changed':False}
