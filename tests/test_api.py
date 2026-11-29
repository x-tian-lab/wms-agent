import os
import tempfile
from pathlib import Path
from unittest.mock import patch

if "AGENT_DATABASE_URL" not in os.environ:
    folder = tempfile.TemporaryDirectory(prefix="wms-agent-test-")
    os.environ["AGENT_DATABASE_URL"] = "sqlite:///" + str(Path(folder.name) / "test.db").replace("\\", "/")
else:
    folder = None
os.environ["LLM_MODE"] = "offline"

from fastapi.testclient import TestClient
from app.main import app, busy
from app.team import Business
from app.storage import engine


async def fake_request(self, method, path, **kwargs):
    if self.token not in {"Bearer a", "Bearer b"}:
        raise ValueError("expired")
    if path == "/api/auth/me":
        return {"id": 1 if self.token == "Bearer a" else 2, "username": "test", "role": "VIEWER", "permissions": ["agent.use"]}
    if path == "/api/inventory":
        return [{"product_name": "充电器", "quantity": 100, "frozen": 80, "available": 20}]
    if path == "/api/alerts":
        return []
    raise AssertionError(f"Unexpected operation: {method} {path}")


def headers(who="a"):
    return {"Authorization": "Bearer "+who}


def test_auth_owner_stream_and_history():
    with patch.object(Business, "request", fake_request), TestClient(app) as client:
        assert client.get("/agent/conversations").status_code == 401
        cid = client.post("/agent/conversations", json={"title": "库存自查"}, headers=headers()).json()["id"]
        assert client.get(f"/agent/conversations/{cid}", headers=headers("b")).status_code == 404
        assert client.post(f"/agent/conversations/{cid}/chat", json={"content": "库存"}, headers=headers("b")).status_code == 404
        response = client.post(f"/agent/conversations/{cid}/chat", json={"content": "库存"}, headers=headers())
        assert response.status_code == 200
        assert '"type": "tool_start"' in response.text
        assert '"type": "tool_end"' in response.text
        assert '"type": "answer_delta"' in response.text
        assert '"type": "done"' in response.text
        assert cid not in busy
        history = client.get(f"/agent/conversations/{cid}", headers=headers()).json()
        assert [m["role"] for m in history["messages"]] == ["user", "assistant"]
        assert "充电器" in history["messages"][1]["content"]
        assert history["events"][-1]["type"] == "done"
        assert client.get(f"/agent/conversations/{cid}", headers=headers("expired")).status_code == 401


def test_offline_mode_never_creates_drafts():
    with patch.object(Business, "request", fake_request), TestClient(app) as client:
        cid = client.post("/agent/conversations", json={"title": "写操作"}, headers=headers()).json()["id"]
        response = client.post(f"/agent/conversations/{cid}/chat", json={"content": "创建入库草稿100件"}, headers=headers())
        assert response.status_code == 200
        d = client.get(f"/agent/conversations/{cid}", headers=headers()).json()
        assert "离线模式不解析自然语言建单" in d["messages"][-1]["content"]
        assert not any(e["type"] == "tool_start" for e in d["events"])


def test_error_is_audited_and_session_lock_released():
    async def broken(question, history, token, emit):
        raise ValueError("测试参数错误")
    with patch.object(Business, "request", fake_request), patch("app.main.run_team", broken), TestClient(app) as client:
        cid = client.post("/agent/conversations", json={"title": "错误"}, headers=headers()).json()["id"]
        response = client.post(f"/agent/conversations/{cid}/chat", json={"content": "库存"}, headers=headers())
        assert '"type": "error"' in response.text
        assert cid not in busy
        d=client.get(f"/agent/conversations/{cid}", headers=headers()).json()
        assert d["events"][-1]["type"] == "error"


def test_agent_permission_is_required_even_for_valid_identity():
    async def no_agent(self, method, path, **kwargs):
        return {"id": 1, "username": "auditor", "role": "AUDITOR", "permissions": ["documents.read"]}
    with patch.object(Business, "request", no_agent), TestClient(app) as client:
        assert client.get("/agent/conversations", headers=headers()).status_code == 403
        assert client.post("/agent/conversations", json={"title": "越权"}, headers=headers()).status_code == 403


def test_cancelled_generation_is_audited_and_does_not_save_a_completed_answer():
    import asyncio

    async def interrupted(question, history, token, emit):
        raise asyncio.CancelledError()

    with patch.object(Business, "request", fake_request), patch("app.main.run_team", interrupted), TestClient(app) as client:
        cid = client.post("/agent/conversations", json={"title": "中断"}, headers=headers()).json()["id"]
        client.post(f"/agent/conversations/{cid}/chat", json={"content": "库存"}, headers=headers())
        assert cid not in busy
        d = client.get(f"/agent/conversations/{cid}", headers=headers()).json()
        assert d["events"][-1]["type"] == "interrupted"
        assert [m["role"] for m in d["messages"]] == ["user"]
