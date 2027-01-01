"""单轮召回调度。预占和交付都按模型顺序，只有只读检索可以并发。"""
import asyncio
from dataclasses import dataclass, field
import hashlib
import json
import logging

from app.config import settings
from app.core.memory import MemoryService, RecallResult
from app.core.recall import RecallState, build_recall_query
from app.core.tool_policy import ToolExecutionState
from app.models.context import AgentContext, ToolCall
from app.tools.errors import ToolError
from app.tools.java_client import InternalAuthError, JavaClient
from app.tools.recall_memory import RecallDelivery, parse_query

logger = logging.getLogger("app.core.agent_loop")


@dataclass
class _Search:
    query: str = field(repr=False)
    result: RecallResult | None = field(default=None, repr=False)
    latency_ms: int = 0


@dataclass
class RecallRequest:
    search: _Search
    sources: list[str] = field(default_factory=list)
    dispatched: bool = False
    cached: bool = False


@dataclass(frozen=True)
class RecallReply:
    kind: str
    status: str
    latency_ms: int
    content: str = field(repr=False)
    transcript: str = field(repr=False)


@dataclass
class RecallSession:
    memory: MemoryService
    revision: RecallState
    delivery: RecallDelivery = field(default_factory=RecallDelivery)
    calls: int = 0
    pending_ids: list[int] = field(default_factory=list)
    _cache: dict[tuple, _Search] = field(default_factory=dict, repr=False)

    def reserve(self, ctx: AgentContext, call: ToolCall, policy: ToolExecutionState) -> RecallRequest:
        """同一安全段先完成全部预占，未获版本时同条件共用占位，取到版本后换成正式键。"""
        raw = parse_query(call.arguments)
        if raw is None:
            return RecallRequest(_Search(""))
        query, sources = build_recall_query(raw, ctx)
        query = " ".join(query.split())
        key = (ctx.user_id, ctx.project_id, self.revision.rev, query, settings.memory_top_k)
        if self.revision.conflict:
            return RecallRequest(_Search(query, RecallResult("unavailable", reason="revision_conflict")), sources)
        if key in self._cache:
            return RecallRequest(self._cache[key], sources, cached=True)
        if (self.delivery.full or self.calls >= settings.memory_recall_max_calls
                or ctx.budget.tool_calls_this_turn >= ctx.budget.tool_calls_limit or policy.expired()):
            return RecallRequest(_Search(query, RecallResult("budget_exceeded")), sources)
        self.calls += 1
        ctx.budget.tool_calls_this_turn += 1
        self._cache[key] = search = _Search(query)
        return RecallRequest(search, sources, dispatched=True)

    async def fetch(self, request: RecallRequest, ctx: AgentContext, java: JavaClient,
                    policy: ToolExecutionState) -> None:
        search = request.search
        start = policy.clock()
        deadline = start + settings.memory_recall_timeout
        if policy.upstream_deadline is not None:
            deadline = min(deadline, policy.upstream_deadline)
        try:
            async with asyncio.timeout_at(deadline):
                rev = await self.revision.resolve_turn_rev(ctx, java)
                if rev is None:
                    search.result = RecallResult("unavailable", reason="revision_unavailable")
                    return
                k = settings.memory_top_k
                self._cache.pop((ctx.user_id, ctx.project_id, None, search.query, k), None)
                self._cache[ctx.user_id, ctx.project_id, rev, search.query, k] = search
                search.result = await self.memory.recall_result(
                    ctx.user_id, ctx.project_id, search.query, graph_rev=rev, k=k,
                )
        except InternalAuthError:
            raise
        except TimeoutError:
            search.result = RecallResult("timeout")
        except Exception:
            search.result = RecallResult("unavailable", reason="dependency_unavailable")
        finally:
            search.latency_ms = int((policy.clock() - start) * 1000)

    def commit(self, ctx: AgentContext, request: RecallRequest, run_id: str) -> RecallReply:
        search = request.search
        result = search.result
        if result is None:
            payload = ToolError.invalid_arguments(
                field="query", hint="只接受一个非空字符串参数 query。",
            ).to_payload()
            status = "invalid_arguments"
        else:
            if self.revision.conflict:
                result = RecallResult("unavailable", reason="revision_conflict")
            status = result.status
            if request.cached and status in ("empty", "ok"):
                status = "duplicate"
            payload = self.delivery.deliver(status, result.hits, result.reason)
            status = payload["status"]
        ids = [item["id"] for item in payload.get("memories", [])]
        self.pending_ids.extend(ids)
        latency = search.latency_ms if request.dispatched else 0
        # 轮内加盐，让同一查询只在本轮内可关联。原始参数和候选正文不出现在日志里。
        fingerprint = hashlib.sha256((run_id + search.query).encode("utf-8", "replace")).hexdigest()[:16]
        event = dict(step=ctx.budget.llm_calls_this_turn, mode="agent_only", status=status,
                     sources=request.sources, queryFingerprint=fingerprint,
                     revSource=self.revision.rev_source, dispatched=request.dispatched,
                     retrievedCount=len(result.hits) if result is not None else 0,
                     returnedCount=len(ids), duplicateCount=len(payload.get("alreadySeen", [])),
                     latencyMs=latency, cached=request.cached)
        logger.info("recall_memory run_id=%s %s", run_id, json.dumps(event))
        ctx.turn.recall_events.append(dict(event, memoryIds=ids))
        kind = {"ok": "success", "invalid_arguments": "invalid", "budget_exceeded": "budget"}
        compact = {"status": status, "memoryIds": ids}
        if "reason" in payload:
            compact["reason"] = payload["reason"]
        return RecallReply(kind.get(status, status), status, latency,
                           json.dumps(payload, ensure_ascii=False), json.dumps(compact, ensure_ascii=False))

    async def expose(self) -> None:
        # 同批可能已直接终止或发现换版。只有下一次真正喂给模型时才计曝光。
        if not self.pending_ids:
            return
        ids, self.pending_ids = self.pending_ids, []
        if not self.revision.conflict:
            await mark_exposed(self.memory, ids)


async def mark_exposed(memory: MemoryService, ids: list[int]) -> None:
    try:
        async with asyncio.timeout(settings.memory_recall_timeout):
            await memory.mark_used(ids)
    except InternalAuthError:
        raise
    except Exception:
        logger.warning("记忆曝光计数失败，继续回答")
