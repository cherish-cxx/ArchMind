"""隔离两条问答入口，验证响应、提交、取消的边界。"""
import asyncio
from unittest.mock import AsyncMock

import pytest

from app.api.agent import ask, ask_stream
from app.core.llm import LLMNotConfiguredError
from app.models.protocol import AskRequest
from app.tools.java_client import InternalAuthError
from fakes import FakeContextStore, FakeJava, FakeLLM
from test_agent_loop import reply, tool_call
from test_ask_stream import HEADERS, _payload, parse_sse, stream_client


@pytest.mark.parametrize("error", [InternalAuthError, LLMNotConfiguredError])
def test_fatal_error_has_same_safe_reason_on_both_endpoints(error, caplog):
    store = FakeContextStore()
    store.commit_turn = AsyncMock()
    if error is InternalAuthError:
        java = FakeJava(raises=error("upstream-secret"))
        llm = FakeLLM([reply(tool_call("c", "overview"))] * 2)
    else:
        java = FakeJava()
        llm = FakeLLM([error("upstream-secret")] * 2)

    with stream_client(llm, java, store) as (client, _):
        plain = client.post("/internal/agent/ask", json=_payload(), headers=HEADERS)
        streamed = client.post("/internal/agent/ask/stream", json=_payload(), headers=HEADERS)
        frames = list(parse_sse(streamed.iter_lines()))
        for path in ("ask", "ask/stream"):
            assert client.post(f"/internal/agent/{path}", json=_payload()).status_code == 401

    assert plain.status_code == 500 and streamed.status_code == 200
    assert [name for name, _ in frames if name != "step"] == ["start", "error"]
    assert frames[-1][1] == plain.json()["detail"]
    assert frames[-1][1]["reason"] == error.__name__
    assert "upstream-secret" not in plain.text + streamed.text + caplog.text
    store.commit_turn.assert_not_awaited()


async def test_failed_commit_keeps_answer_without_rerunning():
    store = FakeContextStore()
    store.commit_turn = AsyncMock(return_value=False)
    llm = FakeLLM([reply(tool_call("a", "answer", {"message": "回答"}))] * 2)
    args = (AskRequest(**_payload()), FakeJava(), llm, store, None, None)
    plain = await ask(*args)
    stream = await ask_stream(*args)
    raw = "".join([frame async for frame in stream.body_iterator])
    events = list(parse_sse(raw.splitlines()))
    assert plain.meta.persist_failed
    assert events[-1][0] == "answer" and events[-1][1]["meta"]["persistFailed"]
    assert [n for n, _ in events].count("answer") == 1
    assert store.commit_turn.await_count == llm.call_count == 2


async def test_disconnected_before_first_frame_never_starts_question():
    store = FakeContextStore()
    store.commit_turn = AsyncMock()
    llm = FakeLLM([reply(tool_call("a", "answer", {"message": "回答"}))])
    response = await ask_stream(AskRequest(**_payload()), FakeJava(), llm, store, None, None)
    await response.body_iterator.aclose()
    await asyncio.sleep(0)
    assert llm.call_count == 0
    store.commit_turn.assert_not_awaited()


async def test_client_disconnect_cancels_active_query_and_does_not_commit():
    store = FakeContextStore()
    store.commit_turn = AsyncMock()
    querying, cancelled = asyncio.Event(), asyncio.Event()

    async def blocked(*args):
        querying.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    java = FakeJava()
    java.overview = AsyncMock(side_effect=blocked)
    llm = FakeLLM([reply(tool_call("1", "overview"))])
    response = await ask_stream(AskRequest(**_payload()), java, llm, store, None, None)
    frames = response.body_iterator
    assert "start" in await anext(frames)
    await asyncio.wait_for(querying.wait(), timeout=2)
    await frames.aclose()
    assert cancelled.is_set()
    java.overview.assert_awaited_once()
    store.commit_turn.assert_not_awaited()


async def test_stream_started_first_commits_after_plain_with_actual_sources(monkeypatch):
    from unittest.mock import MagicMock

    from app.models.context import AgentContext
    from app.store.conversation_repo import ConversationRepo
    from app.store.conversation_store import ConversationStore
    from app.store.memory_repo import MemoryRepo
    from app.store.orm import Conversation, Turn, ContextSnapshot
    from fakes import FakeMemory

    db, session = MagicMock(), MagicMock()
    db.session.return_value.__aenter__.return_value = session
    session.flush = AsyncMock()
    conversation = Conversation(id="c1", user_id=1, project_id=7, turn_count=3)
    session.execute = AsyncMock()
    for_query = [conversation, 3, conversation, 4]
    session.execute.side_effect = [
        MagicMock(**{"scalar_one_or_none.return_value": v}) for v in for_query
    ]
    save = AsyncMock(return_value=(None, "inserted"))
    monkeypatch.setattr(MemoryRepo, "upsert_in_session", save)
    store = ConversationStore(AsyncMock(), ConversationRepo(db))
    ctx = AgentContext(conversation_id="c1", user_id=1, project_id=7)
    ctx.budget.turns = 3
    store.load_or_none = AsyncMock(side_effect=lambda *args: ctx.model_copy(deep=True))
    llm = FakeLLM([reply(tool_call("a", "answer", {"message": "回答"}))] * 2)
    args = (FakeJava(), llm, store, None, FakeMemory())

    stream = await ask_stream(
        AskRequest(**_payload(conversationId="c1", message="记住 服务A走缓存")), *args,
    )
    plain = await ask(
        AskRequest(**_payload(conversationId="c1", message="记住 服务B走数据库")), *args,
    )
    raw = "".join([frame async for frame in stream.body_iterator])
    answers = [v["message"] for k, v in parse_sse(raw.splitlines()) if k == "answer"]
    assert len(answers) == 1
    assert [(call.args[3].text, call.args[3].source_turn_no) for call in save.await_args_list] == [
        ("服务B走数据库", 4), ("服务A走缓存", 5),
    ]
    rows = [c.args[0] for c in session.add.call_args_list]
    turns = [row for row in rows if isinstance(row, Turn)]
    snapshots = [row for row in rows if isinstance(row, ContextSnapshot)]
    for i, answer in enumerate([plain.message, *answers]):
        assert "已保存" in answer
        assert turns[i].memory_distilled_at is None
        assert answer == turns[i].answer_message == turns[i].transcript_json[-1]["content"]
        assert answer == snapshots[i].state_json["messages"][-1]["content"]
        assert answer == store._redis.save.await_args_list[i].args[0].messages[-1].content


async def test_evict_clears_project_even_if_qdrant_is_down():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app.api.agent import evict

    state = SimpleNamespace(indexer=AsyncMock(), capability_indexer=AsyncMock(),
                            memory_repo=AsyncMock(), memory_store=AsyncMock())
    state.memory_store.delete_project.side_effect = TimeoutError
    request = SimpleNamespace(app=SimpleNamespace(state=state))
    result = await evict(SimpleNamespace(project_id=42), request, AsyncMock())
    assert result["ok"]
    state.memory_repo.purge_project.assert_awaited_once_with(42)
