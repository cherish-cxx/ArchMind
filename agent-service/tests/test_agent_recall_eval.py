"""阶段五端到端评测。离线也经过生产规划循环，模型以外的边界全部是内存夹具。"""
import json
from collections import Counter
from copy import deepcopy

import pytest

from app.core.llm import LLMResult, LLMTransportError
from app.models.context import ToolCall
from scripts.eval import run_agent_recall_eval as runner


def test_dataset_is_fixed_and_cannot_disclose_answers():
    cases = runner.load_cases()
    assert len({case["caseId"] for case in cases}) == 40
    assert Counter(c["category"] for c in cases) == {
        "explicit": 6, "implicit": 6, "correction": 5, "cross_session": 5,
        "after_tool": 5, "unnecessary": 6, "budget": 4, "fault": 3,
    }
    assert {c["recallExpectation"] for c in cases} == {"required", "optional", "unnecessary"}
    original = cases[0]
    for change in (
        {"question": original["expectedFacts"][0]},
        {"history": [{"role": "user", "content": original["expectedFacts"][0]}]},
        {"overview": original["expectedFacts"][0]},
        {"expectedMemoryIds": ["unknown"]}, {"expectedFacts": []},
        {"graphRev": 0}, {"fault": "typo"},
        {"seedMemories": original["seedMemories"] * 2},
    ):
        with pytest.raises(ValueError):
            runner.validate_case({**original, **change})


class Trajectory:
    """只看到模型请求，不能访问评分表。"""

    def __init__(self, answer, query=None):
        self.answer, self.query = answer, query
        self.inputs = []

    async def complete(self, messages, **kwargs):
        self.inputs.append(json.dumps(messages, ensure_ascii=False))
        if len(self.inputs) == 1 and self.query:
            name, args = "recall_memory", {"query": self.query}
        else:
            name, args = "answer", {"sections": [{"body": self.answer}]}
        call = ToolCall(id=str(len(self.inputs)), name=name, arguments=json.dumps(args))
        return LLMResult(None, (call,), tokens_in=12, tokens_out=7)


def assert_rate(metric, hits, total):
    assert metric == {"numerator": hits, "denominator": total,
                      "value": hits / total if total else None}


async def test_decision_retrieval_and_adoption_have_distinct_denominators():
    case = runner.load_cases()[0]
    fact, wrong = case["expectedFacts"][0], case["forbiddenFacts"][0]
    models = [Trajectory("没有资料"), Trajectory("不了解", "商品索引重建"),
              Trajectory("没有命中", "天文台日落"), Trajectory("忽略", case["question"]),
              Trajectory(wrong, case["question"]), Trajectory(fact, case["question"])]
    rows = [await runner.run_case(case, "agent_only", model) for model in models]
    assert [r["reasons"] for r in rows] == [
        ["missed"], ["wrong_target"], ["no_hit"], ["unused"], ["wrong_reference"], []
    ]
    assert all(fact not in m.inputs[0] for m in models)
    assert fact in models[-1].inputs[-1]
    metrics = runner.summarize(rows)
    assert_rate(metrics["requiredTrigger"], 5, 6)
    assert_rate(metrics["missRate"], 1, 6)
    assert_rate(metrics["recallAt1"], 3, 5)
    assert_rate(metrics["recallAt3"], 3, 5)
    assert_rate(metrics["factUse"], 1, 6)
    assert_rate(metrics["adoption"], 1, 3)
    assert_rate(metrics["wrongReference"], 1, 6)
    assert_rate(metrics["falseTrigger"], 0, 0)
    assert metrics["tokensIn"] == 11 * 12
    assert metrics["tokensOut"] == 11 * 7


async def test_unnecessary_call_and_absent_usage():
    case = next(c for c in runner.load_cases() if c["category"] == "unnecessary")
    row = await runner.run_case(case, "agent_only", Trajectory("回答", "商品索引重建"))
    assert "unnecessary" in row["reasons"]
    assert_rate(runner.summarize([row])["falseTrigger"], 1, 1)
    assert_rate(runner.summarize([row])["recallAt1"], 0, 0)
    assert runner.summarize([])["latencyP95Ms"] is None


async def test_model_failure_is_not_a_decision():
    class Unavailable:
        async def complete(self, *args, **kwargs):
            raise LLMTransportError("private error")

    row = await runner.run_case(runner.load_cases()[0], "agent_only", Unavailable())
    assert "model_error" in row["reasons"]
    assert "private error" not in str(row)
    assert_rate(runner.summarize([row])["requiredTrigger"], 0, 0)


async def test_isolation_rotation_and_reports(monkeypatch, tmp_path):
    monkeypatch.setattr(runner, "LLMClient", lambda: pytest.fail("offline touched network"))
    cases = runner.load_cases()
    original = deepcopy(cases)
    report = await runner.evaluate(cases, runner.MODES, repeat=1)
    assert original == cases
    rows = report["rows"]
    assert len(rows) == 120
    assert [r["mode"] for r in rows[:6]] == list(runner.MODES) + list(runner.MODES[1:] + runner.MODES[:1])
    a, b, c = rows[:3]
    assert not a["queries"] and not a["delivered"]
    assert b["queries"] and not b["recallRequests"] and b["delivered"]
    assert c["queries"] and c["recallRequests"] and c["delivered"]
    assert all(r["profileReads"] == 1 and not r["violations"] for r in rows)
    assert all(r["tokensIn"] is None for r in rows)
    assert report["byMode"]["agent_only"]["normal"]["turns"] == 33
    assert report["byMode"]["agent_only"]["categories"]["fault"]["turns"] == 3
    assert report["byMode"]["agent_only"]["categories"]["budget"]["turns"] == 4
    assert any(r["filtered"] > 0 for r in rows)
    agent = [r for r in rows if r["mode"] == "agent_only"]
    assert any(r["events"][0]["step"] == 2 for r in agent if r["category"] == "after_tool")
    assert all(len(r["queries"]) <= 3 and len(r["delivered"]) <= 5 for r in agent)
    statuses = Counter(e["status"] for r in agent for e in r["events"])
    assert {"budget_exceeded", "duplicate", "ok", "timeout", "unavailable", "empty"} <= set(statuses)
    missing_revision = next(r for r in agent if r["caseId"] == "fault-02")
    assert not missing_revision["queries"] and missing_revision["taskSuccess"]
    assert report["byMode"]["agent_only"]["normal"]["correctionUse"]["denominator"] == 5
    assert any(r["recallRequests"] > len(r["queries"]) for r in agent if r["category"] == "budget")
    runner.write_report(report, tmp_path / "results.json")
    data = (tmp_path / "results.json").read_text(encoding="utf-8")
    assert "queryFingerprint" in data and "rawResponse" not in data
    assert len(json.loads(data)["rows"]) == 120
    assert "人工裁决" in (tmp_path / "results.csv").read_text(encoding="utf-8-sig")

async def test_real_client_branch_is_blind_and_rotates_repeats(monkeypatch):
    case = runner.load_cases()[0]
    case["script"]["queries"] = ["PRIVATE-OFFLINE-PLAN"]

    class Client(Trajectory):
        closed = False

        async def aclose(self):
            self.closed = True

    model = Client("没有资料")
    monkeypatch.setattr(runner, "LLMClient", lambda: model)
    report = await runner.evaluate([case], runner.MODES, repeat=3, real=True)
    assert model.closed and len(model.inputs) == 9
    assert [row["mode"] for row in report["rows"][::3]] == list(runner.MODES)
    for row, prompt in zip(report["rows"], model.inputs):
        assert case["profile"] in prompt
        assert "CANARY" not in prompt
        assert "PRIVATE-OFFLINE-PLAN" not in prompt
        assert case["forbiddenFacts"][0] not in prompt
        assert (case["expectedFacts"][0] in prompt) == (row["mode"] == "rule_based")


async def test_ranking_partial_adoption_and_filtered_sentinels():
    cases = runner.load_cases()
    case = next(c for c in cases if c["caseId"] == "explicit-05")
    model = Trajectory(case["expectedFacts"][0], "库存预占")
    row = await runner.run_case(case, "agent_only", model)
    metrics = runner.summarize([row])
    assert_rate(metrics["multiTargetCoverage"], 2, 2)
    assert_rate(metrics["adoption"], 1, 2)
    assert not row["taskSuccess"]
    assert row["reasons"] == ["unused"]
    # 查询先命中无关的“商品索引”，第二位才找到目标。
    case = cases[0]
    model = Trajectory(case["expectedFacts"][0], "商品索引 订单超时")
    row = await runner.run_case(case, "agent_only", model)
    assert row["filtered"] == 1
    assert "CANARY" not in model.inputs[-1]
    assert_rate(runner.summarize([row])["recallAt1"], 0, 1)
    assert_rate(runner.summarize([row])["recallAt3"], 1, 1)


async def test_real_run_stops_on_billing_error_and_excludes_unanswered_cases(monkeypatch):
    from app.core.llm import LLMResponseError

    class NoBalance:
        async def complete(self, *args, **kwargs):
            raise LLMResponseError("HTTP 402")

        async def aclose(self):
            pass

    monkeypatch.setattr(runner, "LLMClient", NoBalance)
    report = await runner.evaluate(runner.load_cases(), runner.MODES, repeat=1, real=True)
    assert report["stopped"] == "HTTP 402"
    assert len(report["rows"]) == 1
    stats = report["byMode"]["disabled"]["normal"]
    assert stats["modelErrors"] == 1
    assert_rate(stats["factUse"], 0, 0)
    assert_rate(stats["taskSuccess"], 0, 0)
