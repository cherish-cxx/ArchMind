"""第三阶段整轮回归。按调用 ID 验证在途协议、审计、证据和预算。"""
import json

import pytest

from app.core.agent_loop import run_agent_turn
from app.models.response import StepType
from app.store.conversation_repo import build_turn_payload
from app.tools.java_client import ToolTransportError
from fakes import (
    FakeJava, FakeLLM, LOCKED_METHOD, ORDER_CONTROLLER, classes_with, failed,
    ok_chain, ok_classes, ok_method_body, ok_overview,
)
from test_agent_loop import ctx, focused, reply, tool_call


def answer(call_id="a", *uids):
    return tool_call(call_id, "answer", {"sections": [{"body": "结果", "citedUids": list(uids)}]})


def transcript(context):
    return build_turn_payload(context, context.messages[context.turn_start:], 524288)["transcript_json"]


def assert_paired(messages):
    pending = []
    for m in messages:
        if m["role"] == "tool":
            assert pending and pending.pop(0) == (m.get("tool_call_id") or m.get("toolCallId"))
        else:
            assert not pending
            pending = [c["id"] for c in (m.get("tool_calls") or m.get("toolCalls") or [])]
    assert not pending


@pytest.mark.parametrize("valid", [True, False])
async def test_forced_answer_settles_every_id_even_when_invalid(valid):
    context = ctx()
    forced = answer() if valid else tool_call("a", "answer", {"sections": 42})
    model = FakeLLM([reply(content="自由文本"), reply(
        tool_call("skip", "overview"), forced, tool_call("late", "clarify", {"question": "?"})
    )])
    java = FakeJava()
    await run_agent_turn(context, "查询", java, model)
    assert java.call_count == 0
    assert context.turn.degraded == (not valid)
    audit = transcript(context)
    assert_paired(audit)
    replies = {m["toolCallId"]: m["content"] for m in audit if m["role"] == "tool"}
    assert "未执行" in replies["skip"] and "未执行" in replies["late"]
    assert json.loads(replies["a"])["ok"] == valid


async def test_terminal_tool_does_not_accept_later_terminal_calls():
    context = ctx()
    model = FakeLLM([reply(
        tool_call("q", "clarify", {"question": "哪个类？"}), answer(), tool_call("o", "overview")
    )])
    java = FakeJava()
    await run_agent_turn(context, "查询", java, model)
    audit = transcript(context)
    assert_paired(audit)
    assert java.call_count == 0
    assert all("未执行" in m["content"] for m in audit if m.get("toolCallId") in ("a", "o"))


async def test_expired_query_window_skips_prefetch_and_forces_a_paired_answer():
    context = ctx(method_uid=LOCKED_METHOD)
    java = FakeJava()
    model = FakeLLM([reply(answer())])
    await run_agent_turn(context, "查询", java, model, tool_deadline=0.0)
    assert java.call_count == context.budget.tool_calls_this_turn == 0
    assert model.calls[0]["tool_choice"] == "required"
    assert_paired(model.calls[0]["messages"])
    assert_paired(transcript(context))


async def test_last_slot_continues_batch_and_reuses_normalized_arguments():
    context = focused()
    context.budget.tool_calls_limit = 1
    model = FakeLLM([reply(
        tool_call("c1", "classes"),
        tool_call("c2", "method-body", {"methodUid": ORDER_CONTROLLER + "#run()"}),
        tool_call("c3", "classes", {"limit": "40"}),
        tool_call("c4", "classes", {"limit": 20}),
    ), reply(answer())])
    java = FakeJava(ok_classes())
    await run_agent_turn(context, "查询", java, model)
    assert java.call_count == context.budget.tool_calls_this_turn == len(context.turn.tool_results) == 1
    assert model.calls[1]["tool_choice"] == "required"
    messages = model.calls[1]["messages"]
    assert_paired(messages)
    assert_paired(transcript(context))
    results = {m["tool_call_id"]: m["content"] for m in messages if m["role"] == "tool"}
    assert results["c1"] == results["c3"]
    for key in ("c2", "c4"):
        assert json.loads(results[key])["reason"] == "budget"


async def test_exhausted_query_repeated_before_budget_uses_safe_failure(caplog):
    context = ctx()
    context.budget.tool_calls_limit = 1
    java = FakeJava(raises=ToolTransportError("secret-from-upstream"))
    model = FakeLLM([reply(tool_call("1", "overview"), tool_call("2", "overview")), reply(answer())])
    await run_agent_turn(context, "查询", java, model)
    assert java.call_count == context.budget.tool_calls_this_turn == 1
    assert not context.turn.tool_results
    results = [m["content"] for m in transcript(context) if m["role"] == "tool"]
    assert [json.loads(r)["reason"] for r in results[:2]] == ["transport", "transport"]
    assert "secret-from-upstream" not in caplog.text + str(results)


async def test_only_visible_code_can_supplement_graph_evidence():
    hidden = "com.shop.OrderDTO"
    context = focused()
    java = FakeJava(classes_with(hidden), method_body_envelope=ok_method_body(
        "int number = 1;\n" * 650 + "OrderDTO order;"
    ))
    model = FakeLLM([reply(tool_call("1", "method-body", {"uid": ORDER_CONTROLLER})),
                     reply(answer("a", hidden))])
    response = await run_agent_turn(context, "查询", java, model)
    visible = next(m["content"] for m in transcript(context) if m.get("toolCallId") == "1")
    assert len(visible) <= 8000 and "OrderDTO" not in visible
    assert hidden not in response.sections[0].cited_uids
    assert java.call_count == 1


async def test_source_in_same_batch_is_not_yet_visible():
    uid = "com.shop.OrderDTO"
    java = FakeJava(classes_with(uid), method_body_envelope=ok_method_body("OrderDTO order;"))
    model = FakeLLM([reply(tool_call("1", "method-body", {"uid": ORDER_CONTROLLER}), answer("a", uid))])
    response = await run_agent_turn(focused(), "查询", java, model)
    assert uid not in response.sections[0].cited_uids


async def test_prefetch_obeys_line_count_and_silent_failure_costs_a_slot():
    context = ctx(method_uid=LOCKED_METHOD)
    java = FakeJava(method_body_envelope=ok_method_body())
    model = FakeLLM([reply(*[
        tool_call(str(i), "method-body", {"methodUid": LOCKED_METHOD, **args})
        for i, args in enumerate([{"maxLines": 300}, {}, {"maxLines": 120}])
    ]), reply(answer())])
    await run_agent_turn(context, "查询", java, model)
    assert [k["max_lines"] for k in java.kwargs] == [300, 120]
    assert len(context.turn.tool_results) == context.budget.tool_calls_this_turn == 2
    assert "call_locked_method" not in str(transcript(context))
    assert_paired(model.calls[1]["messages"])
    context = ctx(method_uid=LOCKED_METHOD)
    java = FakeJava(raises=ToolTransportError("offline"))
    model = FakeLLM([reply(tool_call("1", "method-body", {"methodUid": LOCKED_METHOD, "maxLines": 300})),
                     reply(answer())])
    await run_agent_turn(context, "查询", java, model)
    assert java.call_count == context.budget.tool_calls_this_turn == 2
    assert not context.turn.tool_results
    assert_paired(model.calls[0]["messages"])
    assert "call_locked_method" not in str(model.calls[0]["messages"])


async def test_business_result_cannot_add_evidence_or_anchors():
    context = ctx()
    bad = ok_chain().model_copy(update={"ok": False, "note": "类不存在"})
    java = FakeJava(bad)
    model = FakeLLM([reply(tool_call("1", "overview"), tool_call("2", "overview"),
                           tool_call("3", "call-chain", {"uid": ORDER_CONTROLLER})),
                     reply(answer("a", ORDER_CONTROLLER))])
    response = await run_agent_turn(context, "查询", java, model)
    assert java.call_count == len(context.turn.tool_results) == 1
    assert not context.turn.evidence and not response.citations and response.graph is None


async def test_retry_then_duplicate_gets_two_steps_but_one_result():
    from unittest.mock import AsyncMock

    context = focused()
    java = FakeJava()
    java.call_chain = AsyncMock(side_effect=[
        ToolTransportError(kind="http", status_code=503), ok_chain(),
    ])
    model = FakeLLM([reply(
        tool_call("c1", "call-chain", {"uid": ORDER_CONTROLLER}),
        tool_call("c2", "call-chain", {"uid": ORDER_CONTROLLER, "direction": "down"}),
    ), reply(answer("a", ORDER_CONTROLLER))])
    streamed = []
    response = await run_agent_turn(context, "查询", java, model, retry_enabled=True, on_step=streamed.append)
    assert java.call_chain.await_count == 2
    assert context.budget.tool_calls_this_turn == len(context.turn.tool_results) == 1
    assert [s.detail for s in streamed if s.type is StepType.TOOL] == [
        "call-chain(success)", "call-chain(cached)"
    ]
    assert len(response.ui_commands) == 1 and response.graph is not None
    assert context.turn.tool_metrics["http_attempts"] == 2
    assert context.turn.tool_metrics["recovered_count"] == context.turn.tool_metrics["retry_count"] == 1
    assert_paired(model.calls[1]["messages"])


@pytest.mark.parametrize("enabled", [True, False])
async def test_stall_threshold_is_measured_in_batches(enabled):
    context = ctx()
    java = FakeJava()
    model = FakeLLM([
        reply(tool_call(f"{i}-1", "overview"), tool_call(f"{i}-2", "overview"))
        for i in range(4)
    ] + [reply(answer())])
    await run_agent_turn(context, "查询", java, model, stall_guard_enabled=enabled)
    metrics = context.turn.tool_metrics
    assert metrics["stalled_batches"] == 3 and metrics["stop_candidates"] == 1
    assert metrics["cache_hits"] == 7 and java.call_count == 1
    assert (model.calls[4]["tool_choice"] == "required") == enabled
    assert bool(metrics.get("stall_stops")) == enabled
    assert ("连续两次规划" in str(model.calls[3]["messages"])) == enabled
    assert "连续两次规划" not in str(model.calls[2]["messages"])
    assert_paired(transcript(context))


async def test_repeated_errors_trigger_stop_without_extra_requests():
    context = ctx()
    java = FakeJava(raises=ToolTransportError(kind="http", status_code=503))
    model = FakeLLM([reply(tool_call(str(i), "overview")) for i in range(4)] + [reply(answer())])
    await run_agent_turn(context, "查询", java, model, retry_enabled=True, stall_guard_enabled=True)
    assert java.call_count == 2 and context.budget.tool_calls_this_turn == 1
    assert model.calls[-1]["tool_choice"] == "required"
    assert context.turn.tool_metrics["suppressed_count"] == 3
    assert context.turn.tool_metrics["failed_count"] == 1
    assert not context.turn.tool_results


async def test_mixed_batch_and_actual_navigation_reset_the_streak():
    context = ctx()
    java = FakeJava(ok_classes())
    model = FakeLLM([
        reply(tool_call("1", "overview")),
        reply(tool_call("2", "overview")),
        reply(tool_call("3", "overview")),
        reply(tool_call("4", "overview"), tool_call("5", "classes")),
        reply(tool_call("6", "classes"), tool_call("7", "navigate", {"action": "focus", "uid": ORDER_CONTROLLER})),
        reply(answer()),
    ])
    await run_agent_turn(context, "查询", java, model, stall_guard_enabled=True)
    assert java.call_count == 2 and context.focus.uid == ORDER_CONTROLLER
    assert model.calls[-1]["tool_choice"] is None
    assert context.turn.tool_metrics["stalled_batches"] == 2


async def test_observation_mode_flags_progress_after_would_be_stop():
    context = ctx()
    model = FakeLLM([reply(tool_call(str(i), "overview")) for i in range(4)]
                    + [reply(tool_call("new", "classes")), reply(answer())])
    await run_agent_turn(context, "查询", FakeJava(ok_classes()), model, stall_guard_enabled=False)
    assert context.turn.tool_metrics["resumed_after_candidate"] == 1
    assert context.turn.tool_metrics["stop_candidates"] == 1


async def test_two_back_calls_still_move_two_levels():
    context = focused()
    context.focus_stack = ["p.Start", "p.Middle"]
    model = FakeLLM([reply(tool_call("b1", "navigate", {"action": "back"}),
                           tool_call("b2", "navigate", {"action": "back"})), reply(answer())])
    await run_agent_turn(context, "返回", FakeJava(), model)
    assert context.focus.uid == "p.Start" and context.focus_stack == []
    assert context.budget.tool_calls_this_turn == 0


async def test_graph_version_change_disallows_old_evidence_and_refreshes_cache():
    from unittest.mock import AsyncMock

    context = focused()
    java = FakeJava()
    java.call_chain = AsyncMock(return_value=ok_chain().model_copy(update={"graph_rev": 1}))
    java.overview = AsyncMock(return_value=ok_overview().model_copy(update={"graph_rev": 2}))
    model = FakeLLM([reply(tool_call("1", "call-chain", {"uid": ORDER_CONTROLLER})),
                     reply(tool_call("2", "overview")), reply(answer("a", ORDER_CONTROLLER))])
    response = await run_agent_turn(context, "查询", java, model)
    assert len(context.turn.tool_results) == 2
    assert response.graph is None and not response.citations and not context.turn.evidence
    assert response.meta.graph_rev == 2


async def test_template_does_not_expose_raw_business_error():
    from app.core.llm import LLMTransportError

    java = FakeJava(failed("service internal: opaque-secret"))
    model = FakeLLM([reply(tool_call("1", "overview")), LLMTransportError("unavailable")])
    response = await run_agent_turn(ctx(), "查询", java, model)
    assert "opaque-secret" not in response.message + str(model.calls[1]["messages"])


@pytest.mark.parametrize("code,rev,allowed", [
    ("OrderDTO x;", 2, False),
    ("pkg.other.OrderDTO x;", 1, False),
    ("pkg.shop.OrderDTO x;", 1, True),
    ("OrderDTO x;", 1, True),
])
async def test_source_name_and_version_must_match(code, rev, allowed):
    uid = "pkg.shop.OrderDTO"
    java = FakeJava(classes_with(uid).model_copy(update={"graph_rev": rev}),
                    method_body_envelope=ok_method_body(code))
    model = FakeLLM([reply(tool_call("1", "method-body", {"uid": ORDER_CONTROLLER})),
                     reply(answer("a", uid))])
    resp = await run_agent_turn(focused(), "查询", java, model)
    assert (uid in resp.sections[0].cited_uids) is allowed


async def test_version_change_replaces_material_only_in_next_request():
    context = focused()
    java = FakeJava(ok_overview().model_copy(update={"graph_rev": 2}),
                    method_body_envelope=ok_method_body("PreviousClass x;"))
    model = FakeLLM([reply(tool_call("1", "method-body", {"uid": ORDER_CONTROLLER})),
                     reply(tool_call("2", "overview")), reply(answer())])
    await run_agent_turn(context, "查询", java, model)
    assert "PreviousClass" in str(model.calls[1]["messages"])
    assert "PreviousClass" not in str(model.calls[2]["messages"])
    assert "PreviousClass" in str(transcript(context))
    assert_paired(model.calls[2]["messages"])


async def test_resumed_progress_in_terminal_batch_is_observed():
    context = ctx()
    model = FakeLLM([reply(tool_call(str(i), "overview")) for i in range(4)]
                    + [reply(tool_call("new", "classes"), answer())])
    await run_agent_turn(context, "查询", FakeJava(ok_classes()), model, stall_guard_enabled=False)
    assert context.turn.tool_metrics["resumed_after_candidate"] == 1


async def test_badly_nested_json_is_recoverable_for_local_tools():
    from app.models.context import ToolCall

    context = ctx()
    calls = [ToolCall(name=name, id=name, arguments="[" * 5000 + "]" * 5000)
             for name in ("answer", "clarify", "navigate", "overview")]
    model = FakeLLM([reply(*calls), reply(answer())])
    await run_agent_turn(context, "查询", FakeJava(), model)
    msgs = model.calls[1]["messages"]
    assert_paired(msgs)
    assert [json.loads(m["content"])["reason"] for m in msgs if m["role"] == "tool"] == [
        "invalid_arguments"
    ] * 4
