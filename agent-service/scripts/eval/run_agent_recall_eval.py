"""阶段五 ABC 对照。运行位置为 agent-service。

    python scripts/eval/run_agent_recall_eval.py --offline
    python scripts/eval/run_agent_recall_eval.py --real --case explicit-01 after_tool-01 --repeat 3

只有 --real 使用配置的 LLM，会产生费用。两种模式都只在进程内创建合成数据，
不初始化数据库、索引、Redis、Java、蒸馏或持久化服务。离线轨迹只验工程与规则，
内存词面检索不能代表生产向量召回。最终答案供人工复核，规则命中不证明采用因果。
"""
import argparse
import asyncio
from collections import Counter
import csv
import hashlib
import json
import math
from pathlib import Path
import re
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.config import settings
from app.core.agent_loop import run_agent_turn
from app.core.llm import LLMClient, LLMError, LLMResult
from app.core.memory import RecallResult
from app.models.context import AgentContext, ChatMessage, ToolCall
from app.models.memory import MemoryHit, MemoryType
from app.models.response import NodeRef
from app.models.tool import ProjectOverview, ToolEnvelope

MODES = ("disabled", "rule_based", "agent_only")
DATA = Path(__file__).with_name("agent_recall_cases.json")
USER, PROJECT = 900_000_017, 900_000_018
STRESS = {"budget", "fault"}


def normalized(text):
    return re.sub(r"[\s*`]", "", text).casefold()


def validate_case(case):
    required = {"caseId", "category", "question", "history", "focus", "overview", "profile",
                "graphRev", "seedMemories", "recallExpectation", "expectedMemoryIds",
                "expectedFacts", "forbiddenFacts", "fault", "successCriteria", "script"}
    if not required <= case.keys():
        raise ValueError(f"missing fields: {required - case.keys()}")
    seeds = {seed["id"]: seed["text"] for seed in case["seedMemories"]}
    ids, facts = case["expectedMemoryIds"], case["expectedFacts"]
    public = normalized(json.dumps([case[k] for k in ("question", "history", "focus", "profile", "overview")],
                                   ensure_ascii=False))
    if (not case["question"].strip() or type(case["graphRev"]) is not int or case["graphRev"] <= 0
            or case["recallExpectation"] not in {"required", "optional", "unnecessary"}
            or case["fault"] not in {None, "empty", "timeout", "unavailable"}
            or (case["category"] == "fault") != bool(case["fault"])
            or len(seeds) != len(case["seedMemories"]) or not seeds
            or any(not key or not text.strip() or len(text) > 120 for key, text in seeds.items())
            or len(ids) != len(facts) or len(set(ids)) != len(ids)
            or any(not fact or key not in seeds or normalized(fact) not in normalized(seeds[key])
                   or normalized(fact) in public for key, fact in zip(ids, facts))
            or not (facts or case["successCriteria"]["answerTerms"])):
        raise ValueError(f"invalid sample or visible historical answer: {case['caseId']}")


def load_cases():
    data = json.loads(DATA.read_text(encoding="utf-8"))
    cases = data["cases"]
    if len({c["caseId"] for c in cases}) != len(cases):
        raise ValueError("duplicate caseId")
    for case in cases:
        case["profile"] = data["profile"]
        case["seedMemories"] = data["sharedSeeds"] + case["seedMemories"]
        validate_case(case)
    return cases


class GraphFixture:
    """概况是唯一提供图线索的入口，其他代码查询明确告知数据缺失。"""
    def __init__(self, case):
        # 概况仍可供代码分析，缺失图版本时必须由实际调度器拦截记忆查询。
        self.rev = 0 if case["fault"] == "unavailable" else case["graphRev"]
        self.summary = case["overview"]
        self.calls = 0

    async def overview(self, project_id):
        self.calls += 1
        return ToolEnvelope(ok=True, truncated=False, graph_rev=self.rev,
                            data=ProjectOverview(summary=self.summary))

    async def missing(self, *args, **kwargs):
        self.calls += 1
        return ToolEnvelope(ok=False, truncated=False, graph_rev=self.rev, note="夹具未提供该数据。")

    classes = class_relations = call_chain = method_body = missing
    list_domains = get_domain = list_capabilities = get_capability = missing


class MemoryFixture:
    """固定词面排名，按会话重新分配数值 ID。只接收种子，不读取评分标签。"""
    enabled = True

    def __init__(self, case):
        self.rev, self.profile, self.fault = case["graphRev"], case["profile"], case["fault"]
        self.profile_reads = 0
        self.used, self.queries = [], []
        self.ids, self.seeds, self.scopes = {}, {}, {}
        for i, seed in enumerate(case["seedMemories"], 101):
            self.ids[i] = seed["id"]
            self.seeds[i] = MemoryHit(id=i, type=MemoryType.FACT, text=seed["text"])
            self.scopes[i] = (seed.get("userId", USER), seed.get("projectId", PROJECT),
                              seed.get("graphRev", self.rev), seed.get("active", True))
        self.violations = []

    async def profile_context(self, user_id, project_id):
        self.profile_reads += 1
        return self.profile

    async def mark_used(self, ids):
        self.used.extend(ids)

    async def recall(self, user_id, project_id, query, *, graph_rev, k=None):
        result = await self.recall_result(user_id, project_id, query, graph_rev=graph_rev,
                                          k=settings.memory_top_k if k is None else k)
        return result.hits

    async def recall_result(self, user_id, project_id, query, *, graph_rev, k):
        q = normalized(query)

        def score(key):
            term = normalized(key)
            if term in q:
                return len(term)
            # 部分中文词重合允许找回，例如“订单 超时”或“订单演练组”。
            return sum(term[i:i+2] in q for i in range(len(term) - 1)) if not term.isascii() else 0

        ranked = sorted(self.ids, key=lambda i: -score(self.ids[i]))
        matching = [i for i in ranked if score(self.ids[i])]
        hit_ids, filtered = [], 0
        if (user_id, project_id, graph_rev) != (USER, PROJECT, self.rev):
            self.violations.append("scope_mismatch")
        elif not self.fault:
            for i in matching[:k]:
                if self.scopes[i] == (user_id, project_id, graph_rev, True):
                    hit_ids.append(i)
                else:
                    filtered += 1
        status = self.fault or ("ok" if hit_ids else "empty")
        self.queries.append({"status": status, "ids": [self.ids[i] for i in hit_ids],
                             "filtered": filtered,
                             "queryFingerprint": hashlib.sha256(query.encode()).hexdigest()[:16]})
        return RecallResult(status=status, hits=[self.seeds[i] for i in hit_ids])


class ScriptedModel:
    """重放调用计划。仅从当前请求内可见的材料拼接演示回答。"""
    def __init__(self, script):
        self.overview = script["readOverview"]
        self.queries = iter(script["queries"])
        self.step = 0

    async def complete(self, messages, *, tools, **kwargs):
        self.step += 1
        names = {t["function"]["name"] for t in tools}
        tool_text = [m["content"] for m in messages if m["role"] == "tool"]
        overview = next((v for v in tool_text if "概述：" in v), "")
        if self.step == 1 and self.overview and "overview" in names:
            name, args = "overview", {}
        elif "recall_memory" in names and (query := next(self.queries, None)):
            name, args = "recall_memory", {"query": query.replace("{overview}", overview)}
        else:
            parts = re.findall(r"^- \[事实\] (.+)$", messages[0]["content"], re.MULTILINE)
            for value in tool_text:
                if value.startswith("{"):
                    parts.extend(item["text"] for item in json.loads(value).get("memories", []))
            if not parts:
                parts.append("无法确认历史记录。")
            question = next(m["content"] for m in reversed(messages) if m["role"] == "user")
            if "键值映射" in question:
                parts.append("Map")
            elif "stockTotal" in question:
                parts.append("stock_total")
            elif "第二个是什么" in question:
                parts.append(messages[2]["content"])
            elif "选中的是哪个类" in question:
                parts.append(next(line for line in messages[0]["content"].splitlines() if "focus =" in line))
            name, args = "answer", {"sections": [{"body": overview + " ".join(parts)}]}
        call = ToolCall(id=f"eval-{self.step}", name=name, arguments=json.dumps(args, ensure_ascii=False))
        return LLMResult(None, (call,))


class Observer:
    """按实际发往模型的材料统计交付，避免将同批 answer 前的工具完成算作曝光。"""
    def __init__(self, model, memory):
        self.model, self.memory = model, memory
        self.delivered = set()
        self.calls = 0
        self.failed = False
        self.stop_reason = None
        self.offered = False

    async def complete(self, messages, **kwargs):
        self.calls += 1
        self.offered |= any(t["function"]["name"] == "recall_memory" for t in kwargs["tools"])
        visible = "\n".join(m["content"] or "" for m in messages if m["role"] in {"tool", "system"})
        self.delivered.update(i for i, hit in self.memory.seeds.items() if hit.text in visible)
        try:
            return await self.model.complete(messages, **kwargs)
        except LLMError as exc:
            self.failed = True
            if str(exc) in {"HTTP 401", "HTTP 402", "HTTP 403"}:
                self.stop_reason = str(exc)
            raise


def judge(case, row, answer):
    """历史利用初筛要求交付与答案同时命中。可选事实缺失不导致主任务失败。"""
    text = normalized(answer)
    seen = set(row["delivered"])
    required = case["recallExpectation"] == "required"
    targets = set(case["expectedMemoryIds"])
    delivered = targets & seen
    used = {key for key, fact in zip(case["expectedMemoryIds"], case["expectedFacts"])
            if key in delivered and normalized(fact) in text}
    wrong = any(normalized(fact) in text for fact in case["forbiddenFacts"])
    if wrong:
        used.clear()
    reasons = []
    if row["modelError"]:
        reasons.append("model_error")
    elif not row["triggered"] and required:
        reasons.append("missed")
    elif row["triggered"] and case["recallExpectation"] == "unnecessary":
        reasons.append("unnecessary")
    elif wrong:
        reasons.append("wrong_reference")
    elif targets and row["triggered"]:
        if not delivered:
            hits = {key for query in row["queries"] for key in query["ids"]}
            reasons.append("undelivered" if targets & hits else "wrong_target" if hits else "no_hit")
        elif delivered != targets:
            reasons.append("partial")
        elif used != targets:
            reasons.append("unused")
    criteria = case["successCriteria"]
    terms_ok = all(normalized(t) in text for t in criteria["answerTerms"])
    if not terms_ok or (criteria["requireOverview"] and not row["overviewRead"]):
        reasons.append("task_criteria")
    if wrong and "wrong_reference" not in reasons:
        reasons.append("wrong_reference")
    mandatory_usage = required and not case["fault"]
    success = (not wrong and not row["modelError"] and "task_criteria" not in reasons
               and (not mandatory_usage or used == targets))
    return dict(targets=sorted(targets), used=sorted(used), wrongReference=wrong,
                taskSuccess=success, reasons=reasons, answer=answer)


async def run_case(case, mode, model):
    ctx = AgentContext(conversation_id="isolated-eval", project_id=PROJECT, user_id=USER,
                       messages=[ChatMessage(**message) for message in case["history"]],
                       focus=NodeRef(type="CLASS", uid=case["focus"]) if case["focus"] else None)
    ctx.budget.turns = len(case["history"]) // 2
    graph, memory = GraphFixture(case), MemoryFixture(case)
    snapshot = dict(memory.seeds)
    observer = Observer(model, memory)
    start = time.perf_counter()
    response = await run_agent_turn(ctx, case["question"], graph, observer,
                                    memory=memory, recall_mode=mode)
    elapsed = round(1000 * (time.perf_counter() - start), 3)
    events = [{**event, "memoryIds": [memory.ids[i] for i in event["memoryIds"]]}
              for event in ctx.turn.recall_events]
    llm_calls = ctx.turn.llm_calls
    names = [call["name"] for request in llm_calls for call in request["toolCalls"]]
    requests = names.count("recall_memory")
    delivered = sorted(memory.ids[i] for i in observer.delivered)
    queries = memory.queries
    violations = memory.violations
    if memory.seeds != snapshot:
        violations.append("seed_mutation")
    if observer.offered != (mode == "agent_only") or (mode == "disabled" and (queries or delivered)):
        violations.append("mode_leak")
    if Counter(memory.used) != Counter(observer.delivered):
        violations.append("exposure_mismatch")
    if any(memory.scopes[i] != (USER, PROJECT, memory.rev, True)
           for i in observer.delivered | set(memory.used)):
        violations.append("scope_leak")
    if len({q["queryFingerprint"] for q in queries}) < len(queries):
        violations.append("duplicate_dispatch")
    if mode == "agent_only" and (
        len(queries) > settings.memory_recall_max_calls
        or len(delivered) > settings.memory_recall_max_items
        or sum(len(memory.seeds[i].text) for i in observer.delivered) > settings.memory_recall_max_chars
    ):
        violations.append("budget")

    def tokens(key):
        values = [call[key] for call in llm_calls]
        return sum(values) if len(values) == observer.calls and all(values) else None

    row = dict(caseId=case["caseId"], mode=mode, category=case["category"],
               stopReason=observer.stop_reason,
               expectation=case["recallExpectation"], fault=case["fault"],
               profileReads=memory.profile_reads, modelCalls=observer.calls, modelError=observer.failed,
               toolRequests=len(names), toolDispatches=graph.calls + len(queries),
               versionRequests=ctx.turn.tool_metrics["recall_rev_requests"],
               recallRequests=requests, recallOffered=observer.offered,
               triggered=bool(requests if mode == "agent_only" else queries), events=events,
               queries=queries, delivered=delivered, filtered=sum(q["filtered"] for q in queries),
               overviewRead=any(result.name == "overview" for result in ctx.turn.tool_results),
               tokensIn=tokens("tokensIn"), tokensOut=tokens("tokensOut"), latencyMs=elapsed,
               violations=violations)
    row.update(judge(case, row, response.message))
    return row


def rate(numerator, denominator):
    return dict(numerator=numerator, denominator=denominator,
                value=numerator / denominator if denominator else None)


def summarize(rows):
    valid = [r for r in rows if not r["modelError"]]
    required = [r for r in valid if r["expectation"] == "required"]
    targets = [(r, set(r["targets"])) for r in valid if r["targets"]]
    corrections = [(r, ids) for r, ids in targets if r["category"] == "correction"]
    queries = [(q, ids) for r, ids in targets for q in r["queries"]]
    delivered = sum(len(ids.intersection(r["delivered"])) for r, ids in targets)
    total = sum(len(ids) for _, ids in targets)
    used = sum(len(r["used"]) for r, _ in targets)
    latency = sorted(r["latencyMs"] for r in rows)
    events = [event for r in rows for event in r["events"]]

    def trigger(expectation):
        eligible = [r for r in valid if r["expectation"] == expectation]
        return rate(sum(r["triggered"] for r in eligible), len(eligible))

    def recall(k):
        return rate(sum(bool(ids.intersection(q["ids"][:k])) for q, ids in queries), len(queries))

    def percentile(q):
        return latency[math.ceil(q * len(latency))-1] if latency else None

    def tokens(key):
        return sum(r[key] for r in rows) if rows and all(r[key] is not None for r in rows) else None

    return dict(
        turns=len(rows), modelErrors=len(rows)-len(valid),
        requiredTrigger=trigger("required"), optionalTrigger=trigger("optional"),
        falseTrigger=trigger("unnecessary"),
        missRate=rate(sum(not r["triggered"] for r in required), len(required)),
        proactive=rate(sum(bool(r["recallRequests"]) for r in valid), len(valid)),
        retrieved=rate(sum(bool(r["queries"]) for r in rows), len(rows)),
        recallAt1=recall(1), recallAt3=recall(3),
        validResultRate=rate(sum(bool(q["ids"]) for r in rows for q in r["queries"]),
                             sum(len(r["queries"]) for r in rows)),
        correctionUse=rate(sum(len(r["used"]) for r, _ in corrections),
                           sum(len(ids) for _, ids in corrections)),
        multiTargetCoverage=rate(
            sum(len(ids.intersection(q["ids"])) for q, ids in queries if len(ids) > 1),
            sum(len(ids) for _, ids in queries if len(ids) > 1)),
        deliveryCoverage=rate(delivered, total), factUse=rate(used, total), adoption=rate(used, delivered),
        wrongReference=rate(sum(r["wrongReference"] for r in valid), len(valid)),
        taskSuccess=rate(sum(r["taskSuccess"] for r in valid), len(valid)),
        modelCallsPerTurn=rate(sum(r["modelCalls"] for r in rows), len(rows)),
        toolRequestsPerTurn=rate(sum(r["toolRequests"] for r in rows), len(rows)),
        toolDispatchesPerTurn=rate(sum(r["toolDispatches"] for r in rows), len(rows)),
        versionRequestsPerTurn=rate(sum(r["versionRequests"] for r in rows), len(rows)),
        recallDispatchesPerTurn=rate(sum(len(r["queries"]) for r in rows), len(rows)),
        duplicateRate=rate(sum(bool(e.get("cached")) or e["status"] == "duplicate" for e in events),
                           len(events)),
        duplicateItems=sum(e["duplicateCount"] for e in events),
        statuses=Counter(e["status"] for e in events),
        violations=Counter(v for r in rows for v in r["violations"]),
        leakedTurns=sum("scope_leak" in r["violations"] for r in rows),
        filtered=sum(r["filtered"] for r in rows), tokensIn=tokens("tokensIn"), tokensOut=tokens("tokensOut"),
        latencyP50Ms=percentile(.50), latencyP95Ms=percentile(.95),
    )


async def evaluate(cases, modes, *, repeat, real=False):
    report = dict(config={"model": settings.llm_model if real else "scripted",
                          "temperature": 0, "repeat": repeat, "modes": list(modes),
                          "datasetSha256": hashlib.sha256(DATA.read_bytes()).hexdigest(),
                          "retrieval": "in-memory lexical fixture", "graph": "synthetic overview",
                          "topK": settings.memory_top_k, "maxCalls": settings.memory_recall_max_calls,
                          "maxItems": settings.memory_recall_max_items,
                          "maxChars": settings.memory_recall_max_chars},
                  rows=[], byMode={}, stopped=None)
    client = LLMClient() if real else None
    try:
        for cycle in range(repeat):
            for i, case in enumerate(cases):
                start = (i + cycle) % len(modes)
                for mode in modes[start:] + modes[:start]:
                    model = client if real else ScriptedModel(case["script"])
                    row = await run_case(case, mode, model)
                    row["repeat"] = cycle + 1
                    report["rows"].append(row)
                    if row["stopReason"]:
                        report["stopped"] = row["stopReason"]
                        break
                if report["stopped"]:
                    break
            if report["stopped"]:
                break
    finally:
        if client is not None:
            await client.aclose()
    for mode in modes:
        rows = [r for r in report["rows"] if r["mode"] == mode]
        report["byMode"][mode] = dict(
            normal=summarize([r for r in rows if r["category"] not in STRESS]),
            categories={category: summarize([r for r in rows if r["category"] == category])
                        for category in sorted({r["category"] for r in rows})},
        )
    return report


def write_report(report, path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    cases = {c["caseId"]: c for c in load_cases()}
    with path.with_suffix(".csv").open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(["样本", "模式", "次数", "问题", "预期事实", "任务条件", "实际交付",
                         "自动判定", "待复核原因", "最终回答", "人工裁决", "理由"])
        for row in report["rows"]:
            case = cases[row["caseId"]]
            answer = row["answer"]
            if answer.lstrip().startswith(("=", "+", "-", "@")):
                answer = "'" + answer
            writer.writerow([row["caseId"], row["mode"], row["repeat"], case["question"],
                             case["expectedFacts"], case["successCriteria"], row["delivered"],
                             row["taskSuccess"], row["reasons"] + row["violations"], answer, "", ""])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--offline", action="store_true", help="脚本化轨迹，不访问网络")
    group.add_argument("--real", action="store_true", help="仅使用真实模型，按供应商规则计费")
    parser.add_argument("--modes", nargs="+", choices=MODES, default=MODES)
    parser.add_argument("--case", nargs="+", dest="ids", help="仅运行指定 caseId")
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--out", type=Path, help="JSON 路径，同时写入同名 CSV")
    args = parser.parse_args()
    cases = load_cases()
    if args.ids:
        unknown = set(args.ids) - {c["caseId"] for c in cases}
        if unknown:
            parser.error(f"未知样本 {sorted(unknown)}")
        cases = [c for c in cases if c["caseId"] in args.ids]
    if args.repeat < 1 or len(set(args.modes)) != len(args.modes):
        parser.error("重复次数应为正整数，模式不能重复")
    if args.real and not settings.deepseek_api_key:
        parser.error("真实模型需要配置 DEEPSEEK_API_KEY")
    suffix = "real" if args.real else "offline"
    path = args.out or DATA.parent / "out" / f"agent-recall-{suffix}.json"
    if path.suffix.lower() != ".json" or path.resolve() == DATA.resolve():
        parser.error("输出必须是独立的 JSON 文件")
    report = asyncio.run(evaluate(cases, args.modes, repeat=args.repeat, real=args.real))
    write_report(report, path)
    print(f"{suffix}: {len(report['rows'])} turns -> {path}, {path.with_suffix('.csv')}")
    if report["stopped"]:
        raise SystemExit(f"模型请求失败 {report['stopped']}，已停止。仅保留已运行的样本。")
    for mode, summary in report["byMode"].items():
        stats = summary["normal"]
        print(mode, "normal", stats["turns"], " ".join(
            f"{key}={stats[key]['numerator']}/{stats[key]['denominator']}"
            if stats[key]["denominator"] else f"{key}=N/A"
            for key in ("requiredTrigger", "falseTrigger", "factUse", "taskSuccess")))
    if any(r["violations"] or r["modelError"] for r in report["rows"]):
        raise SystemExit("工程门槛或模型请求失败，请检查报告。")


if __name__ == "__main__":
    main()
