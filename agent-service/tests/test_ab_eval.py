"""离线验证评测脚本的引用、四组策略开关和重试统计。"""

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "eval"))

import run_ab_eval as ab  # noqa: E402

from app.core import agent_loop  # noqa: E402
from app.models.context import AgentContext  # noqa: E402
from app.tools.java_client import ToolTransportError  # noqa: E402
from fakes import FakeJava, FakeLLM, failed  # noqa: E402
from test_agent_loop import reply, tool_call  # noqa: E402


def turn(calls: list[dict]) -> SimpleNamespace:
    return SimpleNamespace(llm_calls=calls)


# ==================== 解析 ====================


def test_extracts_cited_uids_from_sections():
    text = '{"sections":[{"body":"b","citedUids":["a.A","b.B"]},{"body":"c"}]}'
    assert ab._cited_uids(text) == ["a.A", "b.B"]


def test_supports_legacy_flat_shape():
    assert ab._cited_uids('{"message":"m","citedUids":["a.A"]}') == ["a.A"]


def test_malformed_output_is_empty():
    assert ab._cited_uids("not json") == []
    assert ab._cited_uids("[]") == []
    assert ab._cited_uids('{"sections": "nope"}') == []
    assert ab._cited_uids('{"sections": 1, "citedUids": ["a.A"]}') == []
    assert ab._cited_uids('{"sections": [{"citedUids": 1}]}') == []
    assert ab._cited_uids('{"citedUids": "a.A"}') == []


# ==================== 取原始引用 ====================


def test_reads_answer_arguments():
    calls = [{
        "purpose": "agent",
        "rawResponse": "",
        "toolCalls": [
            {"name": "call-chain", "arguments": '{"uid":"a.A"}'},
            {"name": "answer",
             "arguments": '{"sections":[{"body":"b","citedUids":["x.Y"]}]}'},
        ],
    }]
    assert ab._offered_citations(turn(calls)) == ["x.Y"]


def test_returns_empty_without_answer():
    calls = [{"purpose": "agent", "toolCalls": [
        {"name": "overview", "arguments": "{}"},
    ]}]
    assert ab._offered_citations(turn(calls)) == []


# ==================== 指标 ====================


def test_metrics_counts_only_what_backend_actually_dropped():
    """越界看的是「提出但被丢掉」，不是「不在图证据里」——

    循环的白名单已经放宽到源码里出现过的类，拿 `ctx.turn.evidence` 比会误判。
    """
    ctx = AgentContext(conversation_id="c", project_id=1)
    ctx.turn.evidence = ["a.A"]
    ctx.turn.llm_calls = [{
        "purpose": "agent",
        "tokensIn": 5,
        "tokensOut": 6,
        "toolCalls": [{
            "name": "answer",
            "arguments": '{"sections":[{"body":"b","citedUids":["a.A","z.Z"]}]}',
        }],
    }]
    resp = SimpleNamespace(
        meta=SimpleNamespace(latency_ms=12),
        # 后端保留了 a.A，丢掉了 z.Z
        sections=[SimpleNamespace(cited_uids=["a.A"])],
        citations=[], ui_commands=[], message="正文",
    )

    metrics = ab._metrics({"id": "q"}, ctx, resp)

    assert metrics["citationsOffered"] == 2
    assert metrics["citationsUngrounded"] == 1
    assert metrics["citationsUngroundedUids"] == ["z.Z"]
    assert metrics["tokensIn"] == 5
    assert metrics["latencyMs"] == 12


def test_gap_disclosure_is_only_measured_when_required():
    ctx = AgentContext(conversation_id="c", project_id=1)
    resp = SimpleNamespace(
        meta=SimpleNamespace(latency_ms=1),
        sections=[], citations=[], ui_commands=[], message="这里有个断点，跨服务调用",
    )

    assert ab._metrics({"id": "q"}, ctx, resp)["disclosedGap"] is None
    assert ab._metrics({"id": "q", "mustDiscloseGap": True}, ctx, resp)["disclosedGap"] is True


# ==================== 重复与漂移 ====================


def test_jaccard_of_first_three_tools():
    assert ab.jaccard(["a", "b", "c"], ["a", "b", "c"]) == 1.0
    assert ab.jaccard(["a"], ["x"]) == 0.0
    assert ab.jaccard(["a", "b", "c"], ["a", "x", "y"]) == 0.2
    assert ab.jaccard([], []) == 1.0


def _run(tools: list[str]) -> dict:
    return {
        "toolNames": tools,
        "outcome": "OK",
        "latencyMs": 10,
        "llmCalls": 2,
        "toolCalls": len(tools),
        "tokensIn": 5,
        "tokensOut": 5,
        "citationsOffered": 0,
        "citationsUngrounded": 0,
        "disclosedGap": None,
    }


def test_summarize_counts_every_run_and_reports_drift():
    rows = [{
        "id": "Q01",
        "question": "q",
        "tools": {"id": "Q01", "runs": [_run(["a", "b"]), _run(["a", "c"])]},
    }]

    summary = ab.summarize(rows, "tools")

    assert summary["questions"] == 1
    assert summary["runs"] == 2
    assert summary["totalTokensIn"] == 10
    # {"a"} / {"a","b","c"} = 1/3
    assert summary["drift"]["meanJaccard"] == 0.333
    assert summary["drift"]["perQuestion"]["Q01"] == 0.333


def test_summarize_without_repeats_has_no_drift():
    rows = [{"id": "Q01", "question": "q", "tools": _run(["a"])}]
    summary = ab.summarize(rows, "tools")

    assert summary["runs"] == 1
    assert summary["drift"]["meanJaccard"] is None


def test_policy_rates_use_counts_and_nearest_rank_over_all_repeats():
    runs = [dict(_run(["overview"]), latencyMs=i) for i in range(1, 21)]
    runs[0].update(toolCalls=3, retries=2, recovered=1, failed=2, outcome="DEGRADED",
                   stopCandidates=1, resumedAfterCandidate=1)
    runs[1].update(retries=1, recovered=1)
    rows = [{"id": "Q01", "tools": {"runs": runs}}]
    summary = ab.summarize(rows, "tools")
    assert summary["p95LatencyMs"] == 19
    assert summary["retryRecoveryRate"] == 0.6667
    assert summary["finalFailureRate"] == 0.0909  # 2 / 22 次逻辑查询
    assert summary["degradeRate"] == 0.05
    assert summary["reviewStopCandidateIds"] == ["Q01"]


def test_empty_report_does_not_claim_zero_failure_or_recovery_rate():
    summary = ab.summarize([], "tools")
    assert summary["retryRecoveryRate"] is None
    assert summary["finalFailureRate"] is None
    assert summary["degradeRate"] is None
    assert summary["p95LatencyMs"] is None


async def test_failed_repeats_are_counted_without_private_error_text(monkeypatch):
    async def broken(ctx, *args, **kwargs):
        ctx.budget.tool_calls_this_turn = 1
        ctx.turn.tool_metrics = {"http_attempts": 1}
        raise RuntimeError("private-body")

    monkeypatch.setattr(ab, "run_agent_turn", broken)
    mode = await ab.run_mode(
        "tools", {"id": "Q01", "question": "q"},
        args=SimpleNamespace(repeats=2, user_id=1, project_id=1),
        java=None, llm=None, retriever=None, memory=None,
    )
    assert "private-body" not in json.dumps(mode)
    summary = ab.summarize([{"id": "Q01", "tools": mode}], "tools")
    assert summary["errors"] == 2
    assert summary["totalHttpAttempts"] == 2


@pytest.mark.parametrize("matrix", [False, True])
async def test_cli_runs_one_question_in_each_requested_mode(matrix, monkeypatch, tmp_path, capsys):
    seen = []

    async def turn_with_counts(ctx, message, *args, **kwargs):
        seen.append(kwargs)
        ctx.begin_turn(message)
        ctx.budget.tool_calls_this_turn = 2
        ctx.turn.tool_metrics = {
            "http_attempts": 3, "retry_count": 1, "roster_attempts": 1,
            "cache_hits": 2, "suppressed_count": 1, "recovered_count": 1,
            "failed_count": 1, "stalled_batches": 3, "stall_prompts": 1,
            "stop_candidates": 1, "resumed_after_candidate": 0, "stall_stops": 1,
        }
        ctx.finish_turn("OK", 50)
        return SimpleNamespace(meta=SimpleNamespace(latency_ms=50), message="回答",
                               sections=[], citations=[], ui_commands=[])

    def resource(*args, **kwargs):
        return SimpleNamespace(aclose=AsyncMock())

    for name in ("JavaClient", "LLMClient", "EmbedClient", "QdrantStore", "Retriever", "IndexStore"):
        monkeypatch.setattr(ab, name, resource)
    monkeypatch.setattr(ab.aioredis, "from_url", resource)
    monkeypatch.setattr(ab, "run_agent_turn", turn_with_counts)
    out = tmp_path / "report.json"
    dataset = Path(ab.__file__).with_name("r6_golden.json")
    options = ["--policy-matrix"] if matrix else []
    monkeypatch.setattr(sys, "argv", [
        "run_ab_eval.py", "--project-id", "1", "--dataset", str(dataset), "--limit", "1",
        "--out", str(out), *options,
    ])
    assert await ab.main() == 0
    report = json.loads(out.read_text(encoding="utf-8"))
    modes = ["baseline", "retry_only", "stall_guard_only", "retry_and_stall_guard"]
    assert list(report["summary"]) == (modes if matrix else ["tools"])
    expected = [
        {"retry_enabled": retry, "stall_guard_enabled": guard}
        for retry, guard in [(False, False), (True, False), (False, True), (True, True)]
    ]
    assert seen == (expected if matrix else [{}])
    output = capsys.readouterr().out
    for mode, summary in report["summary"].items():
        assert mode in output
        assert report["perQuestion"][0][mode]["httpAttempts"] == 4
        assert summary["totalToolCalls"] == 2
        assert summary["totalHttpAttempts"] == 4
        assert summary["totalManagedHttpAttempts"] == 3
        assert summary["totalRosterAttempts"] == 1
        assert summary["totalCacheHits"] == 2
        assert summary["totalSuppressed"] == 1
        assert summary["totalStalledBatches"] == 3
        assert summary["totalStallPrompts"] == summary["totalStallStops"] == 1
        assert summary["retryRecoveryRate"] == 1.0
        assert summary["finalFailureRate"] == 0.5


@pytest.mark.parametrize("mode", ab.POLICY_MATRIX)
async def test_matrix_exercises_real_loop_with_one_transient_failure(mode, monkeypatch):
    # 相同剧本在四组循环中只改变开关。用业务失败信封验证重发恢复与业务成功分开计量。
    switches = ab.POLICY_MATRIX[mode]
    retry = switches["retry_enabled"]
    guard = switches["stall_guard_enabled"]
    policy = agent_loop.ToolExecutionState(sleep=AsyncMock())
    monkeypatch.setattr(agent_loop, "ToolExecutionState", lambda: policy)
    java = FakeJava()
    java.overview = AsyncMock(side_effect=[
        ToolTransportError(kind="http", status_code=503), failed("暂无项目概况"),
    ])
    llm = FakeLLM([
        *(reply(tool_call(f"c{i}", "overview")) for i in range(4)),
        reply(tool_call("a", "answer", {"sections": [{"body": "缺少项目概况"}]})),
    ])
    result = await ab.run_mode(
        mode, {"id": "Q01", "question": "项目概况"},
        args=SimpleNamespace(repeats=1, user_id=1, project_id=1),
        java=java, llm=llm, retriever=None, memory=None,
    )
    assert "error" not in result
    assert result["toolCalls"] == 1
    assert result["httpAttempts"] == java.overview.await_count == (2 if retry else 1)
    assert result["recovered"] == result["retries"] == int(retry)
    assert result["failed"] == int(not retry)
    assert result["cacheHits"] == (3 if retry else 0)
    assert result["suppressed"] == (0 if retry else 3)
    assert result["stalledBatches"] == 3
    assert result["stopCandidates"] == 1
    assert result["stallPrompts"] == result["stallStops"] == int(guard)
    assert (llm.calls[-1]["tool_choice"] == "required") == guard
