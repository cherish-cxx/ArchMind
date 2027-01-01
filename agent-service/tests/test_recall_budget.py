"""用事件屏障验证实际重叠，耗时上限只用来防止错误实现永久挂住。"""
import asyncio
from dataclasses import replace
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.api.agent import ask_stream
from app.config import settings
from app.core.agent_loop import run_agent_turn
from app.models.protocol import AskRequest
from app.tools.java_client import InternalAuthError
from fakes import FakeContextStore, FakeJava, FakeLLM, FakeMemory, ok_classes, ok_overview
from test_agent_loop import ANSWER_ARGS, ctx, hit, reply, tool_call


def recall(i, query=None):
    return tool_call(f"r{i}", "recall_memory", {"query": query or f"OrderService.route{i} 历史"})


def result(*ids):
    return SimpleNamespace(status="ok" if ids else "empty", reason=None,
                           hits=[replace(hit(f"私密正文{i}"), id=i) for i in ids])


def script(*batches):
    return FakeLLM([*batches, reply(tool_call("a", "answer", ANSWER_ARGS))])


def outputs(llm):
    return [json.loads(m["content"]) for m in llm.calls[-1]["messages"]
            if m.get("tool_call_id", "").startswith("r")]


@pytest.mark.parametrize("code_first", [False, True])
async def test_parallel_order_budget_and_privacy(caplog, code_first):
    caplog.set_level("INFO")
    context, java, memory = ctx(), FakeJava(), FakeMemory()
    code, first, second = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def classes(*args, **kwargs):
        code.set()
        await second.wait()
        return ok_classes()

    async def retrieve(user, project, query, **kwargs):
        if "route1" in query:
            first.set()
            await second.wait()
            return result(1, 2, 3)
        if "route2" in query:
            await code.wait()
            await first.wait()
            second.set()
            return result(2, 4, 5)
        return result(6)

    java.classes = classes
    memory.recall_result = AsyncMock(side_effect=retrieve)
    calls = [recall(1), recall("copy", "  OrderService.route1   历史  "), recall(2), recall(3), recall(4)]
    calls.insert(0 if code_first else len(calls), tool_call("c", "classes"))
    llm = script(reply(*calls))
    async with asyncio.timeout(5):
        await run_agent_turn(context, "订单", java, llm, memory=memory)
    assert second.is_set()
    assert [m["tool_call_id"] for m in llm.calls[1]["messages"] if "tool_call_id" in m] == [
        c.id for c in calls]
    assert [x["status"] for x in outputs(llm)] == [
        "ok", "duplicate", "ok", "budget_exceeded", "budget_exceeded"]
    assert memory.used == [1, 2, 3, 4, 5]
    assert memory.recall_result.await_count == 3
    assert context.budget.tool_calls_this_turn == 4
    assert java.call_count == 1
    assert len(context.turn.recall_events) == 5
    assert context.turn.tool_metrics["recall_rev_requests"] == 1
    assert "OrderService.route1" not in caplog.text and "私密正文" not in caplog.text
    assert "私密正文" not in str(context.turn.recall_events)
    assert "OrderService.route1" not in context.render_messages()
    assert "OrderService.route1" not in str(context.turn.llm_calls)


@pytest.mark.parametrize("exc,status", [(TimeoutError(), "timeout"),
                                          (RuntimeError("秘密"), "unavailable")])
async def test_failed_request_cached_and_stall_guard(exc, status):
    context, memory = ctx(), FakeMemory()
    memory.recall_result = AsyncMock(side_effect=exc)
    llm = script(*(reply(recall(i, "同一查询")) for i in range(3)))
    await run_agent_turn(context, "历史", FakeJava(), llm, memory=memory, stall_guard_enabled=True)
    assert [x["status"] for x in outputs(llm)] == [status] * 3
    assert memory.recall_result.await_count == context.budget.tool_calls_this_turn == 1
    assert context.turn.tool_metrics["stall_stops"] == 1
    assert not memory.used


async def test_total_budget_and_terminal_boundary():
    context, memory = ctx(), FakeMemory()
    context.budget.tool_calls_limit = 1
    memory.recall_result = AsyncMock(return_value=result(5))
    llm = script(reply(recall(1), recall(1.1, "OrderService.route1 历史"), recall(2)))
    await run_agent_turn(context, "历史", FakeJava(), llm, memory=memory)
    assert [x["status"] for x in outputs(llm)] == ["ok", "duplicate", "budget_exceeded"]
    assert memory.used == [5]
    assert memory.recall_result.await_count == 1
    llm = script(reply(recall(3), tool_call("finish", "answer", ANSWER_ARGS), recall(4)))
    await run_agent_turn(ctx(), "历史", FakeJava(), llm, memory=memory)
    assert memory.recall_result.await_count == 2
    assert memory.used == [5]  # 终止之前未交给模型，不计第二轮曝光。


async def test_cancel_reclaims_siblings():
    context, memory, java = ctx(), FakeMemory(), FakeJava()
    started, cancelled = set(), set()
    ready = asyncio.Event()

    async def wait(*args, **kwargs):
        task = asyncio.current_task()
        started.add(task)
        if len(started) == 2:
            ready.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.add(task)

    java.classes = memory.recall_result = wait
    llm = script(reply(recall(1), tool_call("c", "classes")))
    task = asyncio.create_task(run_agent_turn(context, "历史", java, llm, memory=memory))
    try:
        await asyncio.wait_for(ready.wait(), timeout=2)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert started == cancelled and not memory.used


async def test_auth_error_is_fatal():
    memory = FakeMemory()
    memory.recall_result = AsyncMock(side_effect=InternalAuthError("bad token"))
    with pytest.raises(InternalAuthError):
        await run_agent_turn(ctx(), "历史", FakeJava(), script(reply(recall(1))), memory=memory)


@pytest.mark.parametrize("rev", [0, 2])
async def test_rev_conflict_withdraws_material(rev):
    context, memory, java = ctx(), FakeMemory(), FakeJava(ok_overview())
    memory.recall_result = AsyncMock(return_value=result(1))
    java.classes = AsyncMock(return_value=ok_classes().model_copy(update={"graph_rev": rev}))
    llm = script(reply(recall(1)), reply(tool_call("c", "classes")), reply(recall(2)))
    await run_agent_turn(context, "历史", java, llm, memory=memory)
    assert "私密正文" in str(llm.calls[1]["messages"])
    assert "私密正文" not in str(llm.calls[-1]["messages"])
    assert outputs(llm)[-1]["status"] == "unavailable"
    assert memory.recall_result.await_count == 1


async def test_memory_failure_does_not_abort_sibling_and_exposure_failure_is_nonfatal():
    context, memory = ctx(), FakeMemory()
    memory.recall_result = AsyncMock(side_effect=[RuntimeError("hidden"), result(2)])
    memory.mark_used = AsyncMock(side_effect=TimeoutError())
    llm = script(reply(recall(1), tool_call("c", "classes")), reply(recall(2)))
    response = await run_agent_turn(context, "历史", FakeJava(ok_classes()), llm, memory=memory)
    assert [m["status"] for m in outputs(llm)] == ["unavailable", "ok"]
    assert [r.name for r in context.turn.tool_results] == ["classes"]
    assert response.headline == ANSWER_ARGS["headline"]
    memory.mark_used.assert_awaited_once_with([2])


async def test_remaining_deadline_cancels_hung_query_without_retry():
    stopped = asyncio.Event()

    async def blocked(*args, **kwargs):
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    memory = FakeMemory()
    memory.recall_result = AsyncMock(side_effect=blocked)
    llm = script(reply(recall(1), recall(2, "OrderService.route1 历史")))
    await run_agent_turn(ctx(), "历史", FakeJava(), llm, memory=memory,
                         tool_deadline=asyncio.get_running_loop().time() + 0.2)
    assert stopped.is_set() and memory.recall_result.await_count == 1
    assert [r["status"] for r in outputs(llm)] == ["timeout", "timeout"]


async def test_sse_disconnect_during_recall_skips_commit_and_exposure(monkeypatch):
    monkeypatch.setattr(settings, "memory_recall_mode", "agent_only")
    ready, cancelled = asyncio.Event(), asyncio.Event()
    memory, store = FakeMemory(), FakeContextStore()

    async def blocked(*args, **kwargs):
        ready.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    store.commit_turn = AsyncMock()
    memory.recall_result = blocked
    stream = await ask_stream(AskRequest(project_id=7, user_id=1, message="历史"),
                              FakeJava(), script(reply(recall(1))), store, None, memory)
    frames = stream.body_iterator
    await anext(frames)
    await asyncio.wait_for(ready.wait(), timeout=2)
    await frames.aclose()
    assert cancelled.is_set() and not memory.used
    store.commit_turn.assert_not_awaited()
