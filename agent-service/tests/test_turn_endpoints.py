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
