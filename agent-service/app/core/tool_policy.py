"""轮内只读查询策略。每轮串行复用一份状态，内部重发不产生新的模型调用或步骤。"""

import asyncio
import json
import logging
import math
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Literal
from uuid import uuid4

from app.models.context import AgentContext, ToolCall
from app.models.tool import ToolEnvelope
from app.tools.errors import ToolError
from app.tools.executor import PreparedTool, execute_prepared, prepare_tool
from app.tools.java_client import (
    DEFAULT_METHOD_MAX_LINES,
    TOOL_TIMEOUT_SECONDS,
    InternalAuthError,
    JavaClient,
    ToolContractError,
    ToolTransportError,
)
from app.tools.registry import TOOLS, ToolContext

logger = logging.getLogger(__name__)

MAX_RETRIES_PER_TURN = 2
MIN_RETRY_SECONDS = 0.5
_TRANSIENT = {"connect_timeout", "read_timeout", "connection_reset", "connect_error"}


@dataclass(frozen=True)
class ToolOutcome:
    """只交给循环一次最终结果。缓存也有信封，只有 success 允许合并新证据。"""

    kind: Literal[
        "success", "business", "cached", "suppressed", "budget", "invalid", "transport", "contract"
    ]
    env: ToolEnvelope | None = field(default=None, repr=False)
    error: str | None = field(default=None, repr=False)
    revision_changed: bool = False
    key: str | None = field(default=None, repr=False)


def _prepare(call: ToolCall, ctx: AgentContext, known: set[str]) -> PreparedTool:
    try:
        args = json.loads(call.arguments or "{}")
    except (ValueError, RecursionError):
        raise ToolError.invalid_arguments(
            field="arguments", hint="arguments 必须是合法 JSON"
        ) from None
    if not isinstance(args, dict):
        raise ToolError.invalid_arguments(field="arguments", hint="arguments 必须是 JSON 对象")
    return prepare_tool(call.name, ToolContext(ctx.project_id, frozenset(known)), args)


def _key(prepared: PreparedTool, **overrides: int) -> str:
    # 只供本轮内存比较，不输出到日志。参数名顺序、纠正说明和调用 ID 均不影响结果。
    return json.dumps(
        [prepared.ctx.project_id, prepared.spec.name, prepared.args | overrides],
        sort_keys=True, ensure_ascii=False,
    )


def _error(reason: str, hint: str) -> str:
    return json.dumps({"ok": False, "reason": reason, "hint": hint}, ensure_ascii=False)


def _retry_delay(error: ToolTransportError, jitter: float) -> float | None:
    """只依据 JavaClient 的分类决定是否可恢复，绝不解析异常文本。"""
    status = error.status_code
    if status is None:
        return jitter if error.kind in _TRANSIENT else None
    if status in (429, 503) and error.retry_after is not None:
        wait = error.retry_after
        return max(jitter, wait) if math.isfinite(wait) and wait >= 0 else None
    return jitter if status in (502, 503, 504) else None


def _now() -> float:
    return asyncio.get_running_loop().time()


@dataclass
class ToolExecutionState:
    """由 run_agent_turn 持有，不能放进会话快照或共享的 JavaClient。"""

    run_id: str = field(default_factory=lambda: uuid4().hex)
    clock: Callable[[], float] = _now
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    jitter: Callable[[], float] = field(default=lambda: random.uniform(0.05, 0.2))
    # 调用方可给出基于当前事件循环单调时钟的外发截止时间。
    upstream_deadline: float | None = None
    result_cache: dict[str, ToolEnvelope] = field(default_factory=dict, repr=False)
    failed_queries: dict[str, str] = field(default_factory=dict, repr=False)
    prefetched_method: str | None = field(default=None, repr=False)
    graph_rev: int | None = None
    http_attempts: int = 0
    retry_count: int = 0
    cache_hits: int = 0
    suppressed_count: int = 0
    recovered_count: int = 0
    failed_count: int = 0

    def expired(self) -> bool:
        return self.upstream_deadline is not None and self.clock() >= self.upstream_deadline

    def _log(
        self, call: ToolCall, event: str, *, level: int = logging.INFO, **fields: object,
    ) -> None:
        # 明确选择允许的字段，避免记录原始实参、响应体和异常文本。
        if not logger.isEnabledFor(level):
            return
        logger.log(level, json.dumps({
            "event": event, "run_id": self.run_id, "call_id": call.id,
            "tool": call.name if call.name in TOOLS else "unknown", **fields,
        }, ensure_ascii=False))

    async def execute(
        self,
        call: ToolCall,
        ctx: AgentContext,
        java: JavaClient,
        known: set[str],
        *,
        retry_enabled: bool,
        prefetch: bool = False,
    ) -> ToolOutcome:
        started = self.clock()
        attempts = self.http_attempts
        try:
            prepared = _prepare(call, ctx, known)
        except ToolError as error:
            result = ToolOutcome("invalid", error=error.render())
        else:
            try:
                result = await self._dispatch(call, prepared, ctx, java, retry_enabled, prefetch)
            except (InternalAuthError, asyncio.CancelledError) as error:
                self._log(call, "tool_stopped", reason=type(error).__name__,
                          attempt=self.http_attempts - attempts,
                          elapsed_ms=int((self.clock() - started) * 1000),
                          level=logging.ERROR if isinstance(error, InternalAuthError) else logging.INFO)
                raise

        self._log(call, "tool_result", result=result.kind, prefetch=prefetch,
                  level=logging.WARNING if result.kind == "transport" else logging.INFO,
                  attempts=self.http_attempts - attempts, elapsed_ms=int((self.clock() - started) * 1000))
        return result

    def _query_key(self, prepared: PreparedTool, ctx: AgentContext) -> str:
        # 只有预取确实成功且其他参数完全相同时，省略行数才可复用 300 行。
        if (
            self.prefetched_method is not None
            and prepared.spec.name == "method-body"
            and "maxLines" not in prepared.explicit_fields
            and prepared.args.get("methodUid") == ctx.method_uid
            and _key(prepared, maxLines=DEFAULT_METHOD_MAX_LINES) == self.prefetched_method
        ):
            return self.prefetched_method
        return _key(prepared)

    async def _dispatch(
        self, call: ToolCall, prepared: PreparedTool, ctx: AgentContext, java: JavaClient,
        retry_enabled: bool, prefetch: bool,
    ) -> ToolOutcome:
        key = self._query_key(prepared, ctx)
        if prepared.spec.cacheable:
            if key in self.result_cache:
                self.cache_hits += 1
                return ToolOutcome("cached", env=self.result_cache[key], key=key)
            if key in self.failed_queries:
                self.suppressed_count += 1
                return ToolOutcome("suppressed", error=self.failed_queries[key], key=key)

        if ctx.budget.tool_calls_this_turn >= ctx.budget.tool_calls_limit:
            return ToolOutcome("budget", key=key, error=_error(
                "budget", "本轮工具调用次数已用完，请直接调 answer 收尾",
            ))

        now = self.clock()
        deadline = now + TOOL_TIMEOUT_SECONDS
        if self.upstream_deadline is not None:
            deadline = min(deadline, self.upstream_deadline)
            if deadline <= now:
                return ToolOutcome("budget", key=key, error=_error(
                    "budget", "工具查询时间已用完，请根据已有证据作答。",
                ))

        # 预取与主动查询共用逻辑预算，失败照扣。只有实际重发才占重发额度。
        ctx.budget.tool_calls_this_turn += 1
        retries_before = self.retry_count
        timer = asyncio.timeout_at(deadline)
        failure: Literal["transport", "contract"]
        try:
            async with timer:
                env = await self._request(
                    call, prepared, java, deadline, retry_enabled and not prefetch,
                )
        except TimeoutError:
            if not timer.expired():
                raise
            self._log(call, "tool_stopped", reason="deadline",
                      attempt=1 + self.retry_count - retries_before)
            failure = "transport"
        except ToolTransportError:
            failure = "transport"
        except ToolContractError:
            failure = "contract"
        else:
            changed = self.graph_rev is not None and self.graph_rev != env.graph_rev
            if changed:
                self._log(call, "graph_rev_changed", previous=self.graph_rev, current=env.graph_rev)
                self.result_cache.clear()
                self.failed_queries.clear()
                self.prefetched_method = None
            self.graph_rev = env.graph_rev
            if prepared.spec.cacheable and (env.ok or not prefetch):
                self.result_cache[key] = env
                if prefetch:
                    self.prefetched_method = key
            return ToolOutcome(
                "success" if env.ok else "business", env=env, revision_changed=changed, key=key,
            )

        self.failed_count += 1
        hint = "工具响应格式异常" if failure == "contract" else "工具暂时不可用"
        feedback = _error(failure, hint + "，请换用其他查询或根据已有证据说明缺口。")
        if prepared.spec.cacheable and not prefetch:
            self.failed_queries[key] = feedback
        return ToolOutcome(failure, key=key, error=feedback)

    async def _request(
        self, call: ToolCall, prepared: PreparedTool, java: JavaClient,
        deadline: float, enabled: bool,
    ) -> ToolEnvelope:
        """首发与唯一一次可选重发共用外层的 timeout_at，不吞外部取消。"""
        try:
            return await self._attempt(call, prepared, java, 1)
        except ToolTransportError as error:
            delay = _retry_delay(error, self.jitter())
            if not enabled or not prepared.spec.retry_safe or delay is None:
                self._log(call, "retry_skipped", reason="disabled" if not enabled else "not_retryable")
                raise
            if self.retry_count >= MAX_RETRIES_PER_TURN:
                self._log(call, "retry_skipped", reason="retry_budget")
                raise
            if deadline - self.clock() < delay + MIN_RETRY_SECONDS:
                self._log(call, "retry_skipped", reason="insufficient_time")
                raise

            self._log(call, "retry_wait", wait_ms=round(delay * 1000))
            await self.sleep(delay)
            # 调度繁忙时实际唤醒时间可能比预期晚。
            if deadline - self.clock() < MIN_RETRY_SECONDS:
                self._log(call, "retry_skipped", reason="insufficient_time_after_wait")
                raise

        self.retry_count += 1
        env = await self._attempt(call, prepared, java, 2)
        self.recovered_count += 1  # 重发后获得了有效信封，含业务上的 ok=false。
        return env

    async def _attempt(
        self, call: ToolCall, prepared: PreparedTool, java: JavaClient, attempt: int,
    ) -> ToolEnvelope:
        self.http_attempts += 1
        started = self.clock()
        try:
            env = await execute_prepared(prepared, java)
        except (ToolTransportError, ToolContractError) as error:
            self._log(call, "tool_attempt", attempt=attempt, result=error.kind,
                      level=logging.ERROR if isinstance(error, ToolContractError) else logging.INFO,
                      status=error.status_code if isinstance(error, ToolTransportError) else 200,
                      elapsed_ms=int((self.clock() - started) * 1000))
            raise
        self._log(call, "tool_attempt", attempt=attempt, result="success" if env.ok else "business",
                  status=200, elapsed_ms=int((self.clock() - started) * 1000))
        return env
