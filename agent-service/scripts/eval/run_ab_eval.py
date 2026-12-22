"""R6 多步循环评测。默认评测当前服务设置，--policy-matrix 对比四组工具策略。

沿用 R6 的工具、Token、原始引用和延迟指标，分开汇总逻辑查询与实际 HTTP 派发。
重发恢复率按取得合法信封的重发数计算，最终失败率按逻辑查询数计算。
降级率与 P95 只统计返回答复的轮次，未返回答复的异常另计。分母为零时比率为 null。

用法（在 agent-service 目录下）：

    python scripts/eval/run_ab_eval.py \
        --project-id 2115334472151040002 \
        --out scripts/eval/out/ab-r6-step2.json

    # 换一套自己的问题（`{"questions": [{"id","question"}]}` 或裸数组都行）
    python scripts/eval/run_ab_eval.py --project-id 1 --dataset my-questions.json --out out.json

    # 每题按关闭两项、仅重试、仅提前收尾、两项都开运行，互不共享轮内状态
    python scripts/eval/run_ab_eval.py --project-id 2115334472151040002 \
        --policy-matrix --dataset scripts/eval/r6_golden.json --out scripts/eval/out/policy.json

需要 Java + DeepSeek + embed + Qdrant + Redis。
**记忆默认不参与** —— 那是另一条变量，先把链路本身比清楚。
要连记忆一起比就加 `--with-memory`（此时还需要 MySQL 与 `MEMORY_ENABLED=true`）。
"""

import argparse
import asyncio
import json
import logging
import math
import statistics
import sys
from datetime import datetime, timezone
from pathlib import Path

import redis.asyncio as aioredis

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.config import settings  # noqa: E402
from app.core.agent_loop import run_agent_turn  # noqa: E402
from app.core.llm import LLMClient  # noqa: E402
from app.core.memory import MemoryService  # noqa: E402
from app.core.retriever import Retriever  # noqa: E402
from app.models.context import AgentContext  # noqa: E402
from app.store.db import Database  # noqa: E402
from app.store.index_store import IndexStore  # noqa: E402
from app.store.memory_repo import MemoryRepo  # noqa: E402
from app.tools.embed_client import EmbedClient  # noqa: E402
from app.tools.java_client import JavaClient  # noqa: E402
from app.tools.memory_store import MemoryStore  # noqa: E402
from app.tools.qdrant_store import QdrantStore  # noqa: E402

MODES = ("tools",)
POLICY_MATRIX = {
    "baseline": {"retry_enabled": False, "stall_guard_enabled": False},
    "retry_only": {"retry_enabled": True, "stall_guard_enabled": False},
    "stall_guard_only": {"retry_enabled": False, "stall_guard_enabled": True},
    "retry_and_stall_guard": {"retry_enabled": True, "stall_guard_enabled": True},
}

# 只选取本轮计数。缓存键、参数与源码不随诊断信息写入评测报告。
TOOL_COUNTERS = {
    "managedHttpAttempts": "http_attempts", "rosterAttempts": "roster_attempts",
    "retries": "retry_count", "recovered": "recovered_count", "failed": "failed_count",
    "cacheHits": "cache_hits", "suppressed": "suppressed_count",
    "stalledBatches": "stalled_batches", "stallPrompts": "stall_prompts",
    "stopCandidates": "stop_candidates", "resumedAfterCandidate": "resumed_after_candidate",
    "stallStops": "stall_stops",
}

#: 断点披露的判据。和 prompt 里要求模型用的措辞对齐 —— 它在讲边界时
#: 必须说「没解析到 / 跨服务」，而不是讲成「到此结束」。
GAP_WORDS = ("断点", "没解析", "没有解析", "未解析", "跨服务", "边界")


def parse_args():
    p = argparse.ArgumentParser(description="R6 多步循环评测")
    p.add_argument("--project-id", type=int, required=True)
    p.add_argument("--dataset", type=Path)
    p.add_argument("--policy-matrix", action="store_true",
                   help="逐题比较四组工具策略，默认使用 scripts/eval/r6_golden.json")
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--user-id", type=int, default=0)
    p.add_argument("--limit", type=int, default=0, help="只跑前 N 题，0 = 全部")
    p.add_argument("--ids", default="", help="只跑这些题号，逗号分隔（H02,H03）")
    p.add_argument("--repeats", type=int, default=1,
                   help="每题重复跑几次。>1 时汇总里会带 drift（工具选择稳定性）")
    p.add_argument("--with-memory", action="store_true")
    p.add_argument("--embed-url", default=settings.embed_url)
    p.add_argument("--qdrant-url", default=settings.qdrant_url)
    p.add_argument("--collection", default=settings.qdrant_collection)
    p.add_argument("--redis-url", default=settings.redis_url)
    p.add_argument("--redis-db", type=int, default=settings.redis_db)
    args = p.parse_args()
    if args.dataset is None:
        args.dataset = (Path(__file__).with_name("r6_golden.json") if args.policy_matrix
                        else Path("tests/golden_questions.json"))
    return args


def load_questions(path: Path) -> list[dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    questions = data["questions"] if isinstance(data, dict) else data
    return [q for q in questions if q.get("question")]


# ==================== 指标 ====================


def _cited_uids(text: str) -> list[str]:
    """从一段模型输出里取 citedUids。兼容 `{sections[]}` 与旧的 `{citedUids}`。"""
    try:
        obj = json.loads(text)
    except (TypeError, ValueError, RecursionError):
        return []
    if not isinstance(obj, dict):
        return []

    sections = obj.get("sections")
    if sections is None:
        sections = [obj]
    if not isinstance(sections, list):
        return []
    return [
        uid
        for section in sections
        if isinstance(section, dict) and isinstance(section.get("citedUids"), list)
        for uid in section["citedUids"]
        if isinstance(uid, str)
    ]


def _offered_citations(turn) -> list[str]:
    """取**模型原始输出**里的引用，而不是落库的 `resp.citations`。

    落库那份已经被 `split_citations` 过滤过，越界的都删了 —— 数它永远是 0。
    """
    calls = turn.llm_calls
    for call in reversed(calls):
        for tool_call in call.get("toolCalls") or []:
            if tool_call.get("name") == "answer":
                return _cited_uids(tool_call.get("arguments") or "")
    return []


def _tool_counts(ctx: AgentContext) -> dict[str, int]:
    counts = {name: ctx.turn.tool_metrics.get(key, 0) for name, key in TOOL_COUNTERS.items()}
    counts["toolCalls"] = ctx.budget.tool_calls_this_turn
    counts["httpAttempts"] = counts["managedHttpAttempts"] + counts["rosterAttempts"]
    return counts


def _metrics(question: dict, ctx: AgentContext, resp) -> dict:
    # 「越界」= 模型提出、但**后端真的丢掉了**的引用。
    # 不能拿原始引用去和 `ctx.turn.evidence` 比 —— 循环的白名单已经放宽到
    # 「图上证据 ∪ 源码里出现过的类」，那样比会把留下来的也数成越界。
    offered = set(_offered_citations(ctx.turn))
    kept = {uid for section in resp.sections for uid in section.cited_uids}
    ungrounded = sorted(offered - kept)

    disclosed = None
    if question.get("mustDiscloseGap"):
        disclosed = any(word in resp.message for word in GAP_WORDS)

    llm_calls = ctx.turn.llm_calls
    return {
        "id": question.get("id"),
        "outcome": ctx.last_outcome,
        "latencyMs": resp.meta.latency_ms,
        "llmCalls": len(llm_calls),
        "tokensIn": sum(int(c.get("tokensIn") or 0) for c in llm_calls),
        "tokensOut": sum(int(c.get("tokensOut") or 0) for c in llm_calls),
        **_tool_counts(ctx),
        "toolNames": [r.name for r in ctx.turn.tool_results],
        "evidenceUids": len(ctx.turn.evidence),
        "sections": len(resp.sections),
        "citations": len(resp.citations),
        "citationsOffered": len(offered),
        "citationsUngrounded": len(ungrounded),
        # 有 uid 才查得动：只报个数的话，只能猜是模型编的、还是校验口径太窄
        "citationsUngroundedUids": ungrounded[:10],
        "uiCommands": [c.op.value for c in resp.ui_commands],
        "disclosedGap": disclosed,
        # 只留一段预览：报告是用来扫一眼找异常的，不是存档讲解原文。
        "messagePreview": resp.message[:300],
    }


# ==================== 跑一轮 ====================


async def run_mode(
    mode: str, question: dict, *, args, java, llm, retriever, memory
) -> dict:
    """跑 `--repeats` 次，返回**第一次成功的指标** + 全部原始 run。

    为什么顶层保留一份完整指标：`_line` 和旧报告读的是它；
    汇总则改用 `runs`，否则重复跑时 token 只会算一次。
    """
    runs: list[dict] = []
    for i in range(max(1, args.repeats)):
        ctx = AgentContext(
            conversation_id=f"ab-{mode}-{question['id']}-{i}",
            project_id=args.project_id,
            user_id=args.user_id,
        )
        try:
            resp = await run_agent_turn(
                ctx, question["question"], java, llm, retriever, memory,
                **POLICY_MATRIX.get(mode, {}),
            )
        except Exception as e:  # noqa: BLE001 —— 一题失败不该终止整轮评测
            # 原始异常可能含上游正文。保留已产生的流量和类别即可。
            runs.append({"error": type(e).__name__, **_tool_counts(ctx)})
            continue
        runs.append(_metrics(question, ctx, resp))

    good = [r for r in runs if "error" not in r]
    if not good:
        return {"error": runs[0]["error"], "runs": runs}
    return {**good[0], "runs": runs}


# ==================== 汇总 ====================


def _mean(values: list[float]) -> float | None:
    return round(statistics.fmean(values), 1) if values else None


def _rate(numerator: int, denominator: int) -> float | None:
    return round(numerator / denominator, 4) if denominator else None


def _runs_of(metrics: dict) -> list[dict]:
    """一次问题的所有 run。老报告没有 `runs`，就当只跑了一次。"""
    return metrics.get("runs") or [metrics]


def jaccard(a: list[str], b: list[str]) -> float:
    """工具选择相似度。两边都空算完全一致 —— 那说明两次都没查，不是漂移。"""
    sa, sb = set(a), set(b)
    if not sa and not sb:
        return 1.0
    return len(sa & sb) / len(sa | sb)


def _drift(per_question: list[dict]) -> dict:
    """同题多次运行，前 3 个工具名的两两 Jaccard 均值。

    比「序列完全相等」现实（多步本来就有顺序自由度），
    比「集合相等」严格（换掉一个工具会被扣分）。
    """
    values: list[float] = []
    detail: dict[str, float] = {}
    for metrics in per_question:
        seqs = [r.get("toolNames", [])[:3] for r in _runs_of(metrics) if "error" not in r]
        pairs = [
            jaccard(seqs[i], seqs[j])
            for i in range(len(seqs))
            for j in range(i + 1, len(seqs))
        ]
        if not pairs:
            continue
        detail[str(metrics.get("id") or len(detail))] = round(statistics.fmean(pairs), 3)
        values.extend(pairs)

    return {
        "meanJaccard": round(statistics.fmean(values), 3) if values else None,
        "perQuestion": detail,
    }


def summarize(rows: list[dict], mode: str) -> dict:
    per_question = [r[mode] for r in rows if "error" not in r[mode]]
    runs = [run for r in rows for run in _runs_of(r[mode])]
    ok = [run for run in runs if "error" not in run]
    # 失败的轮次也可能已经派发请求，已有的工具流量不能漏计。
    totals = {
        key: sum(run.get(key, 0) for run in runs)
        for key in ("toolCalls", "httpAttempts", *TOOL_COUNTERS)
    }
    latencies = sorted(r["latencyMs"] for r in ok)
    degrades = sum(r["outcome"] in ("DEGRADED", "TOOL_DOWN", "TOOL_NO") for r in ok)
    offered = sum(r["citationsOffered"] for r in ok)
    ungrounded = sum(r["citationsUngrounded"] for r in ok)
    return {
        "questions": len(per_question),
        "runs": len(ok),
        "errors": len(runs) - len(ok),
        "answers": sum(1 for r in ok if r["outcome"] == "OK"),
        "degrades": degrades,
        "degradeRate": _rate(degrades, len(ok)),
        "clarifies": sum(
            1 for r in ok if r["outcome"] in ("CLARIFY", "NEED_ANCHOR", "REFUSE")
        ),
        "meanLatencyMs": _mean(latencies),
        "p95LatencyMs": latencies[math.ceil(len(latencies) * 0.95) - 1] if latencies else None,
        "meanLlmCalls": _mean([r["llmCalls"] for r in ok]),
        "meanToolCalls": _mean([r["toolCalls"] for r in ok]),
        "maxToolCalls": max((r["toolCalls"] for r in ok), default=0),
        **{f"total{key[0].upper()}{key[1:]}": value for key, value in totals.items()},
        # 重发拿到合法信封就算传输恢复，含 ok=false。最终失败只统计传输或契约失败。
        "retryRecoveryRate": _rate(totals["recovered"], totals["retries"]),
        "finalFailureRate": _rate(totals["failed"], totals["toolCalls"]),
        # 仅在继续调查后观察到新进展，才列入提前收尾可能误判的人工复查清单。
        "reviewStopCandidateIds": [
            row["id"] for row in rows
            if any(run.get("resumedAfterCandidate") for run in _runs_of(row[mode]))
        ],
        "totalTokensIn": sum(r["tokensIn"] for r in ok),
        "totalTokensOut": sum(r["tokensOut"] for r in ok),
        "citationsOffered": offered,
        "citationsUngrounded": ungrounded,
        "ungroundedRate": round(ungrounded / offered, 4) if offered else None,
        "gapRequired": sum(1 for r in ok if r["disclosedGap"] is not None),
        "gapDisclosed": sum(1 for r in ok if r["disclosedGap"] is True),
        "drift": _drift(per_question),
    }


def _line(row: dict, modes: tuple[str, ...] = MODES) -> str:
    parts = [f"{row['id']:<8}"]
    for mode in modes:
        m = row[mode]
        if "error" in m:
            parts.append(f"{mode}: ERROR")
            continue
        http = f"http={m['httpAttempts']} " if mode in POLICY_MATRIX else ""
        parts.append(
            f"{mode}: {m['latencyMs']}ms "
            f"llm={m['llmCalls']} tool={m['toolCalls']} {http}"
            f"tok={m['tokensIn']}+{m['tokensOut']} "
            f"cite={m['citations']}(越界{m['citationsUngrounded']}) "
            f"{m['outcome']}"
        )
    return " | ".join(parts)


# ==================== 入口 ====================


async def main() -> int:
    for name in ("httpx", "httpcore"):
        if logging.getLogger(name).getEffectiveLevel() < logging.WARNING:
            logging.getLogger(name).setLevel(logging.WARNING)
    args = parse_args()
    modes = tuple(POLICY_MATRIX) if args.policy_matrix else MODES
    questions = load_questions(args.dataset)
    if args.ids:
        wanted = {x.strip() for x in args.ids.split(",") if x.strip()}
        questions = [q for q in questions if q.get("id") in wanted]
    if args.limit:
        questions = questions[: args.limit]
    if not questions:
        print("[!!] 数据集里没有可跑的问题")
        return 2

    java = JavaClient()
    llm = LLMClient()
    embed = EmbedClient(base_url=args.embed_url)
    qdrant = QdrantStore(url=args.qdrant_url, collection=args.collection)
    rds = aioredis.from_url(args.redis_url, db=args.redis_db, decode_responses=True)
    retriever = Retriever(embed, qdrant, IndexStore(rds))
    memory = _build_memory(embed) if args.with_memory else None

    rows: list[dict] = []
    try:
        for question in questions:
            row = {"id": question["id"], "question": question["question"]}
            for mode in modes:
                row[mode] = await run_mode(
                    mode, question, args=args, java=java, llm=llm,
                    retriever=retriever, memory=memory,
                )
            rows.append(row)
            print(_line(row, modes))
    finally:
        await java.aclose()
        await llm.aclose()
        await embed.aclose()
        await qdrant.aclose()
        await rds.aclose()

    summaries = {mode: summarize(rows, mode) for mode in modes}
    report = {
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "projectId": args.project_id,
        "dataset": str(args.dataset),
        "memoryEnabled": bool(args.with_memory),
        "summary": summaries,
        "perQuestion": rows,
    }

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print()
    for mode, summary in summaries.items():
        print(f"{mode}: {summary}")
    if not args.policy_matrix:
        print(f"drift: {summaries['tools']['drift']}")
    print(f"[OK] 结果已写入 {args.out}")
    return 0


def _build_memory(embed: EmbedClient) -> MemoryService:
    return MemoryService(MemoryRepo(Database()), MemoryStore(), embed)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
