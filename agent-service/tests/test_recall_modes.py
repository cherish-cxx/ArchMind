"""总开关与项目事实读取模式相互独立，两个 HTTP 入口共用同一份策略。"""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from app.api.agent import get_memory_service
from app.config import Settings, settings
from app.core.agent_loop import run_agent_turn, tool_definitions
from app.main import app
from app.tools.registry import TOOLS
from fakes import FakeJava, FakeLLM, FakeMemory
from test_agent_loop import ANSWER_ARGS, ctx, hit, reply, tool_call
from test_ask_stream import HEADERS, _payload, parse_sse, stream_client


def test_mode_settings(monkeypatch):
    monkeypatch.delenv("MEMORY_RECALL_MODE", raising=False)
    assert Settings(_env_file=None).memory_recall_mode == "agent_only"
    with pytest.raises(ValidationError):
        Settings(_env_file=None, memory_recall_mode="always")


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("mode", ["disabled", "rule_based", "agent_only"])
def test_modes_and_forged_calls(monkeypatch, stream, enabled, mode):
    monkeypatch.setattr(settings, "memory_recall_mode", mode)
    memory = FakeMemory([hit("历史哨兵")])
    memory.enabled = enabled
    memory.profile_context = AsyncMock(return_value="画像哨兵")
    memory.recall_result = AsyncMock(return_value=SimpleNamespace(
        status="ok", hits=memory.hits, reason=None,
    ))
    llm = FakeLLM([
        reply(tool_call("m", "recall_memory", {"query": "隐私查询"})),
        reply(tool_call("a", "answer", ANSWER_ARGS)),
    ])
    java = FakeJava()
    with stream_client(llm, java) as (client, _):
        app.dependency_overrides[get_memory_service] = lambda: memory
        path = "/internal/agent/ask" + ("/stream" if stream else "")
        response = client.post(path, json=_payload(message="上次怎么分析订单？"), headers=HEADERS)
        assert response.status_code == 200
        answer = list(parse_sse(response.iter_lines()))[-1][1] if stream else response.json()
        assert answer["headline"] == ANSWER_ARGS["headline"]
        assert "隐私查询" not in response.text and "历史哨兵" not in response.text

    agent = enabled and mode == "agent_only"
    rule = enabled and mode == "rule_based"
    assert len(llm.calls) == 2
    for call in llm.calls:
        assert ("画像哨兵" in call["messages"][0]["content"]) == enabled
        assert ("recall_memory" in [t["function"]["name"] for t in call["tools"]]) == agent
    assert ("历史哨兵" in str(llm.calls[0]["messages"])) == rule
    assert ("历史哨兵" in str(llm.calls[1]["messages"])) == (rule or agent)
    assert memory.profile_context.await_count == int(enabled)
    assert len(memory.recall_calls) == int(rule)
    assert memory.recall_result.await_count == int(agent)
    assert java.call_count == int(rule or agent)
    assert "recall_memory" not in TOOLS
    assert all(t["function"]["name"] != "recall_memory" for t in tool_definitions())


async def test_profile_refresh_and_failure(monkeypatch):
    memory = FakeMemory()
    memory.profile_context = AsyncMock(side_effect=["偏好旧值", "偏好新值", RuntimeError()])
    context = ctx()
    context.last_outcome = "CLARIFY"
    monkeypatch.setattr("app.core.agent_loop.memory_trigger", lambda *_: pytest.fail("触发了旧规则"))
    for value in ("偏好旧值", "偏好新值", None):
        llm = FakeLLM([reply(tool_call("a", "answer", ANSWER_ARGS))])
        await run_agent_turn(context, "还记得上次吗", FakeJava(), llm, memory=memory,
                             recall_mode="agent_only")
        system = llm.calls[0]["messages"][0]["content"]
        assert ("偏好旧值" in system) == (value == "偏好旧值")
        assert ("偏好新值" in system) == (value == "偏好新值")
    assert not memory.recall_calls and memory.profile_context.await_count == 3
