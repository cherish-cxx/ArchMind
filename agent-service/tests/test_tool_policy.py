"""轮内执行策略：可控故障序列、模拟时钟与真实任务取消。"""

import asyncio
import json
import logging
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from app.core import tool_policy
from app.core.tool_policy import ToolExecutionState
from app.models.context import AgentContext, ToolCall
from app.tools.java_client import (
    InternalAuthError,
    ToolContractError,
    ToolTransportError,
)
from app.tools.registry import TOOLS
from fakes import LOCKED_METHOD, failed, ok_method_body, ok_overview


def _http(status=503, after=None):
    return ToolTransportError(
        "secret-response", kind="http", status_code=status, retry_after=after,
    )


def _call(name="overview", call_id="c1", **args):
    return ToolCall(id=call_id, name=name, arguments=json.dumps(args))


@pytest.fixture
def ctx():
    return AgentContext(conversation_id="test", project_id=7)


@pytest.fixture
def state():
    return ToolExecutionState(sleep=AsyncMock(), jitter=lambda: 0.1)


@pytest.mark.parametrize("failure", [
    _http(502), _http(503), _http(504),
    *(ToolTransportError("secret-response", kind=kind)
      for kind in ("connect_timeout", "read_timeout", "connect_error", "connection_reset")),
])
async def test_transient_failure_recovers_in_one_logical_query(ctx, state, failure, caplog):
    java = AsyncMock()
    java.overview.side_effect = [failure, ok_overview()]
    caplog.set_level(logging.INFO, logger=tool_policy.__name__)
    result = await state.execute(_call(), ctx, java, set(), retry_enabled=True)
    repeated = await state.execute(_call(call_id="c2"), ctx, java, set(), retry_enabled=True)
    assert result.kind == "success" and repeated.kind == "cached"
    assert result.env is repeated.env
    assert result.key == repeated.key
    assert java.overview.await_count == state.http_attempts == 2
    assert state.cache_hits == state.retry_count == state.recovered_count == 1
    assert state.failed_count == 0
    assert ctx.budget.tool_calls_this_turn == 1
    state.sleep.assert_awaited_once_with(0.1)
    assert "secret-response" not in caplog.text
    for label in (state.run_id, "c1", "c2", "attempt", "wait_ms", "cached"):
        assert label in caplog.text


@pytest.mark.parametrize("failure,kind", [
    (_http(400), "transport"), (_http(500), "transport"),
    (_http(429), "transport"), (_http(429, 8), "transport"), (_http(503, 30), "transport"),
    (ToolTransportError("secret", kind="pool_timeout"), "transport"),
    (ToolTransportError("secret"), "transport"),
    (ToolContractError(kind="invalid_json"), "contract"),
])
async def test_final_failure_is_suppressed_even_at_zero_budget(ctx, state, failure, kind):
    ctx.budget.tool_calls_limit = 1
    java = AsyncMock()
    java.overview.side_effect = failure
    first = await state.execute(_call(), ctx, java, set(), retry_enabled=True)
    second = await state.execute(_call(call_id="c2"), ctx, java, set(), retry_enabled=True)
    assert (first.kind, second.kind) == (kind, "suppressed")
    assert first.error == second.error and json.loads(first.error)["reason"] == kind
    assert "secret" not in second.error
    assert first.env is second.env is None
    assert state.failed_count == state.suppressed_count == 1
    assert java.overview.await_count == ctx.budget.tool_calls_this_turn == 1
    state.sleep.assert_not_awaited()


@pytest.mark.parametrize("status,after,expected", [(429, 2, 2), (503, 3, 3), (429, 0, 0.1)])
async def test_server_wait_is_a_lower_bound(ctx, state, status, after, expected):
    java = AsyncMock()
    java.overview.side_effect = [_http(status, after), ok_overview()]
    result = await state.execute(_call(), ctx, java, set(), retry_enabled=True)
    assert result.kind == "success"
    state.sleep.assert_awaited_once_with(expected)


async def test_bounded_amplification_and_failure_key_after_normalization(ctx, state):
    java = AsyncMock()
    java.classes.side_effect = _http()
    for limit in range(40, 49):
        result = await state.execute(_call("classes", str(limit), limit=limit),
                                     ctx, java, set(), retry_enabled=True)
        assert result.kind == ("budget" if limit == 48 else "transport")
        assert java.classes.await_count == min(limit - 39, 8) + min(limit - 39, 2)
    for args in ({}, {"limit": "40"}):
        repeated = await state.execute(_call("classes", "c2", **args), ctx, java, set(),
                                       retry_enabled=True)
        assert repeated.kind == "suppressed"
    assert state.retry_count == state.suppressed_count == 2
    assert state.failed_count == ctx.budget.tool_calls_this_turn == 8
    assert state.http_attempts == java.classes.await_count == 10


@pytest.mark.parametrize("can_retry,can_cache", [(True, False), (False, True), (False, False)])
async def test_opt_ins_are_independent(ctx, state, can_retry, can_cache, monkeypatch):
    monkeypatch.setitem(TOOLS, "overview", replace(
        TOOLS["overview"], retry_safe=can_retry, cacheable=can_cache,
    ))
    java = AsyncMock()
    java.overview.side_effect = [_http(), ok_overview(), ok_overview()]
    first = await state.execute(_call(), ctx, java, set(), retry_enabled=True)
    assert first.kind == ("success" if can_retry else "transport")
    second = await state.execute(_call(), ctx, java, set(), retry_enabled=True)
    assert second.kind == ("suppressed" if can_cache else "success")
    assert state.retry_count == int(can_retry)


async def test_disabled_retry_still_suppresses_failures_and_new_turn_can_retry(ctx, state):
    java = AsyncMock()
    java.overview.side_effect = [_http(), ok_overview()]
    first = await state.execute(_call(), ctx, java, set(), retry_enabled=False)
    second = await state.execute(_call(), ctx, java, set(), retry_enabled=False)
    assert (first.kind, second.kind) == ("transport", "suppressed")
    ctx.begin_turn("下一轮")
    next_turn = ToolExecutionState()
    result = await next_turn.execute(_call(), ctx, java, set(), retry_enabled=False)
    assert result.kind == "success" and state.run_id != next_turn.run_id


async def test_query_identity_uses_effective_parameters_and_project(ctx, state, caplog):
    java = AsyncMock()
    java.call_chain.return_value = ok_overview()
    known = {"a.PrivateTarget"}
    caplog.set_level(logging.INFO, logger=tool_policy.__name__)

    async def call(**arguments):
        return await state.execute(_call("call-chain", **arguments), ctx, java, known,
                                   retry_enabled=True)

    first = await call(uid="a.PrivateTarget#run()", direction="down")
    repeat = await call(direction="DOWN", maxDepth="2", uid="a.PrivateTarget")
    changed_direction = await call(uid="a.PrivateTarget", direction="UP")
    changed_depth = await call(uid="a.PrivateTarget", maxDepth=3)
    ctx.project_id += 1
    other_project = await call(uid="a.PrivateTarget")
    assert first.key == repeat.key and repeat.kind == "cached"
    assert len({first.key, changed_direction.key, changed_depth.key, other_project.key}) == 4
    assert java.call_chain.await_count == 4
    assert "PrivateTarget" not in caplog.text


async def test_no_retry_and_no_suppression_after_prefetch_failure(ctx, state):
    ctx.method_uid = LOCKED_METHOD
    known = {LOCKED_METHOD}
    java = AsyncMock()
    java.method_body.side_effect = [_http(), failed()]
    call = _call("method-body", methodUid=LOCKED_METHOD, maxLines=300)
    first = await state.execute(call, ctx, java, known, retry_enabled=True, prefetch=True)
    second = await state.execute(call, ctx, java, known, retry_enabled=True)
    third = await state.execute(call, ctx, java, known, retry_enabled=True)
    assert (first.kind, second.kind, third.kind) == ("transport", "business", "cached")
    assert third.env is second.env and not third.env.ok
    assert state.http_attempts == ctx.budget.tool_calls_this_turn == 2
    assert state.retry_count == 0


async def test_prefetch_alias_and_graph_revision_invalidation(ctx, state):
    ctx.method_uid = LOCKED_METHOD
    known = {LOCKED_METHOD}
    java = AsyncMock()
    env = ok_method_body().model_copy(update={"graph_rev": 0})
    java.method_body.side_effect = [env, env, ok_method_body()]
    java.overview.side_effect = [_http(), ok_overview()]
    java.classes.return_value = ok_overview().model_copy(update={"graph_rev": 1})
    explicit = _call("method-body", methodUid=LOCKED_METHOD, maxLines=300)
    default = _call("method-body", methodUid=LOCKED_METHOD)
    different = _call("method-body", methodUid=LOCKED_METHOD, maxMethods=2)
    await state.execute(explicit, ctx, java, known, retry_enabled=True, prefetch=True)
    assert (await state.execute(default, ctx, java, known, retry_enabled=True)).kind == "cached"
    assert (await state.execute(different, ctx, java, known, retry_enabled=True)).kind == "success"
    assert (await state.execute(default, ctx, java, set(), retry_enabled=True)).kind == "invalid"
    await state.execute(_call(), ctx, java, known, retry_enabled=False)
    changed = await state.execute(_call("classes"), ctx, java, known, retry_enabled=True)
    assert changed.revision_changed
    assert (await state.execute(default, ctx, java, known, retry_enabled=True)).kind == "success"
    assert (await state.execute(_call(), ctx, java, known, retry_enabled=True)).kind == "success"
    assert [c.kwargs["max_lines"] for c in java.method_body.await_args_list] == [300, 120, 120]


@pytest.mark.parametrize("args", ["[1]", "{", '{"limit":true}', '{"extra":1}'])
async def test_local_rejection_and_anchor_recovery_without_negative_cache(ctx, state, args):
    java = AsyncMock()
    bad = ToolCall(id="bad", name="classes", arguments=args)
    assert (await state.execute(bad, ctx, java, set(), retry_enabled=True)).kind == "invalid"
    call = _call("call-chain", uid="a.B")
    assert (await state.execute(call, ctx, java, set(), retry_enabled=True)).kind == "invalid"
    assert state.http_attempts == ctx.budget.tool_calls_this_turn == 0
    java.call_chain.return_value = ok_overview()
    assert (await state.execute(call, ctx, java, {"a.B"}, retry_enabled=True)).kind == "success"
    assert state.http_attempts == 1


@pytest.mark.parametrize("first_elapsed,wait_elapsed,wait_called", [(7.45, 0, 0), (7, 0.6, 1)])
async def test_must_have_half_second_before_and_after_backoff(ctx, state, first_elapsed,
                                                             wait_elapsed, wait_called):
    now = asyncio.get_running_loop().time()
    state.clock = lambda: now

    async def fail(*args):
        nonlocal now
        now += first_elapsed
        raise _http()

    async def delay(seconds):
        nonlocal now
        now += wait_elapsed

    state.sleep.side_effect = delay
    java = AsyncMock()
    java.overview.side_effect = fail
    result = await state.execute(_call(), ctx, java, set(), retry_enabled=True)
    assert result.kind == "transport" and state.retry_count == 0
    assert state.sleep.await_count == wait_called
    assert java.overview.await_count == 1


@pytest.mark.parametrize("during_backoff", [False, True])
async def test_external_cancellation_propagates(ctx, state, during_backoff):
    entered = asyncio.Event()

    async def block(*args):
        entered.set()
        await asyncio.Event().wait()

    java = AsyncMock()
    state.sleep.side_effect = block
    java.overview.side_effect = _http() if during_backoff else block
    task = asyncio.create_task(state.execute(_call(), ctx, java, set(), retry_enabled=True))
    await asyncio.wait_for(entered.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert java.overview.await_count == 1
    assert state.failed_count == state.retry_count == 0
    assert not state.failed_queries


async def test_timeout_at_interrupts_the_dispatched_request(ctx, state, monkeypatch):
    monkeypatch.setattr(tool_policy, "TOOL_TIMEOUT_SECONDS", 0.01)
    java = AsyncMock()

    async def hung(project_id):
        await asyncio.Event().wait()

    java.overview.side_effect = hung
    result = await state.execute(_call(), ctx, java, set(), retry_enabled=True)
    assert result.kind == "transport" and state.failed_count == 1
    assert ctx.budget.tool_calls_this_turn == state.http_attempts == 1


async def test_second_attempt_is_inside_the_same_deadline(ctx, state, monkeypatch):
    java = AsyncMock()
    original_timeout = asyncio.timeout_at
    timers = []

    def track_deadline(deadline):
        timer = original_timeout(deadline)
        timers.append(timer)
        return timer

    async def flaky(project_id):
        if java.overview.await_count == 1:
            raise _http()
        # 不等八秒，让首发创建的定时器在事件循环下一次调度时触发。
        timers[0].reschedule(asyncio.get_running_loop().time())
        await asyncio.sleep(0)

    monkeypatch.setattr(asyncio, "timeout_at", track_deadline)
    java.overview.side_effect = flaky
    result = await state.execute(_call(), ctx, java, set(), retry_enabled=True)
    assert len(timers) == 1 and timers[0].expired()
    assert result.kind == "transport" and state.failed_count == state.retry_count == 1
    assert state.http_attempts == 2 and state.recovered_count == 0


async def test_earlier_upstream_deadline_disallows_backoff(ctx, state):
    state.upstream_deadline = state.clock() + 0.4
    java = AsyncMock()
    java.overview.side_effect = [_http(), ok_overview()]
    result = await state.execute(_call(), ctx, java, set(), retry_enabled=True)
    assert result.kind == "transport"
    assert state.http_attempts == 1 and state.retry_count == 0
    state.sleep.assert_not_awaited()


async def test_elapsed_upstream_deadline_only_blocks_new_dispatch(ctx, state):
    java = AsyncMock()
    java.overview.return_value = ok_overview()
    await state.execute(_call(), ctx, java, set(), retry_enabled=True)
    state.upstream_deadline = state.clock() - 1
    cached = await state.execute(_call(call_id="2"), ctx, java, set(), retry_enabled=True)
    blocked = await state.execute(_call("classes", "3"), ctx, java, set(), retry_enabled=True)
    assert cached.kind == "cached" and blocked.kind == "budget"
    assert ctx.budget.tool_calls_this_turn == state.http_attempts == 1
    java.classes.assert_not_awaited()


async def test_contract_error_is_logged_without_body(ctx, state, caplog):
    java = AsyncMock()
    java.overview.side_effect = ToolContractError("private-body", kind="invalid_dto")
    result = await state.execute(_call(), ctx, java, set(), retry_enabled=True)
    assert result.kind == "contract"
    assert "invalid_dto" in caplog.text
    assert "private-body" not in caplog.text + result.error


@pytest.mark.parametrize("error", [InternalAuthError("auth"), TypeError("bug"), TimeoutError("bug")])
async def test_auth_and_programming_errors_propagate(ctx, state, error):
    java = AsyncMock()
    java.overview.side_effect = error
    with pytest.raises(type(error)):
        await state.execute(_call(), ctx, java, set(), retry_enabled=True)
    assert state.retry_count == state.failed_count == 0
    assert not state.failed_queries
