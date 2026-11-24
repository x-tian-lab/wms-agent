"""Exercise real LangChain/LangGraph orchestration with a scripted local model."""
import asyncio
import os
from unittest.mock import patch
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from app.team import Business, run_team, bounded_history


class ScriptedModel(BaseChatModel):
    tool_names: list[str] = []

    @property
    def _llm_type(self):
        return "local-test-model"

    def bind_tools(self, tools, **kwargs):
        return self.model_copy(update={"tool_names": [t.name for t in tools]})

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        assert not any(name in self.tool_names for name in ["approve", "submit", "execute_sql"])
        if isinstance(messages[-1], ToolMessage):
            content = "主管汇总：充电器可用20" if "inventory_expert" in self.tool_names else "EXPERT_INTERNAL: "+str(messages[-1].content)
            message = AIMessage(content=content)
        else:
            supervisor = "inventory_expert" in self.tool_names
            name = "inventory_expert" if supervisor else "query_inventory"
            args = {"query": "查询当前库存"} if supervisor else {"keyword": ""}
            message = AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": "test-call"}])
        return ChatResult(generations=[ChatGeneration(message=message)])

    def _stream(self, messages, stop=None, run_manager=None, **kwargs):
        message = self._generate(messages).generations[0].message
        if message.tool_calls:
            yield ChatGenerationChunk(message=AIMessageChunk(content="", tool_calls=message.tool_calls))
        else:
            for text in [message.content[:5], message.content[5:]]:
                yield ChatGenerationChunk(message=AIMessageChunk(content=text))


def test_real_supervisor_delegates_to_expert_and_uses_business_tool():
    events = []

    async def emit(event):
        events.append(event)

    async def business(self, method, path, **kwargs):
        assert method == "GET" and path == "/api/inventory"
        return [{"product_name": "充电器", "available": 20}]

    with patch.dict(os.environ, {"LLM_MODE": "live", "LLM_API_KEY": "test-not-a-real-key", "LLM_ROUTING":"supervisor"}), \
         patch("langchain_openai.ChatOpenAI", return_value=ScriptedModel()), \
         patch.object(Business, "request", business):
        answer = asyncio.run(run_team("查询库存", [{"role": "user", "content": "查询库存"}], "Bearer test", emit))
    assert "充电器" in answer and "20" in answer
    assert "EXPERT_INTERNAL" not in answer
    deltas = [e["text"] for e in events if e["type"] == "answer_delta"]
    assert len(deltas) >= 2
    assert "".join(deltas) == answer
    assert any(e.get("stream") == "native-messages" for e in events)
    assert any(e.get("expert") == "inventory_expert" and e["type"] == "expert_start" for e in events)
    assert any(e.get("tool") == "query_inventory" and e["type"] == "tool_end" for e in events)


def test_context_budget_keeps_latest_complete_message_and_drops_oversized_history():
    latest={"role":"user","content":"查询库存"}
    assert bounded_history([{"role":"assistant","content":"x"*30000},latest]) == [latest]
    assert bounded_history([{"role":"user","content":"x"*25000}]) == []
