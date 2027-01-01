"""多步 Agent 循环 —— `/ask` 唯一的执行链路（R6 第三步起）。

把工具清单交给模型，它决定调哪个、调几次，最后用 `answer` 收口。
单步的「判意图 → 查表 → 调一个工具 → 讲解」已随六选一删除。

循环体只有四步：发消息 → 收 `tool_calls` → 执行并回填 → 看要不要继续。

三条不变量都由**代码**保证，不交给模型：
  1. `citedUids` 必须是本轮 evidence 的子集 —— 复用 `explain.parse_answer`；
  2. 预算（步数 / 工具次数 / 模型次数）到点就停，并强制收尾；
  3. 可恢复故障变成一条 `tool` 消息，鉴权、配置问题和外部取消向上传播。

⚠️ `ctx.focus` **只有 `navigate` 工具会写**：查图不等于改用户的画布。
出图靠轮末从信封推导的 `uiCommands`；没有任何工具产出图时，回退到 `navigate`
留下的最后一条命令。下一轮「它」的基准 = 本轮结束时的 `ctx.focus`。
"""

import asyncio
from dataclasses import dataclass, field
import json
import logging
import re
import time
from typing import Any

from app.config import RecallMode, settings
from app.core.explain import (
    ExplainParseError,
    ExplainResult,
    parse_answer,
    template_answer,
)
from app.core.graph import build_graph_patch, cap_patch
from app.core.guard import evidence_uids, filter_ui_commands
from app.core.llm import (
    Completer,
    LLMError,
    LLMNotConfiguredError,
    LLMResult,
)
from app.core.turn_support import (
    memory_trigger,
    recall_memories,
    stage_explicit,
    retrieve,
    suggestions,
    ui_commands_for,
)
from app.core.memory import MemoryService, PROMPT_MEMORY_LIMIT
from app.core.recall import RecallState
from app.core.recall_session import RecallRequest, RecallSession, mark_exposed
from app.core.prompt import (
    agent_system,
    render_profile,
    render_candidates,
    render_capabilities,
    bound_tool_content,
    render_bounded_tool_result,
)
from app.core.retriever import Retriever
from app.core.tool_policy import ToolExecutionState, ToolOutcome
from app.core.tool_progress import BatchProgress
from app.core.step_sink import add_step as _add_step
from app.models.context import AgentContext, ChatMessage, MessageRole, ToolCall, ToolResult
from app.models.memory import MemoryHit
from app.models.response import (
    AgentResponse,
    GraphPatch,
    Meta,
    NodeRef,
    NodeRefType,
    Step,
    StepHook,
    StepType,
    Suggestion,
    UICmd,
    UiOp,
)
from app.models.tool import ToolEnvelope
from app.tools.errors import ToolError
from app.tools.executor import execute_tool
from app.tools.java_client import (
    DEFAULT_METHOD_MAX_LINES,
    InternalAuthError,
    JavaClient,
    ToolTransportError,
    ToolContractError,
)
from app.tools.registry import TOOLS, ToolContext, owner_of
from app.tools.recall_memory import MAX_TOOL_MESSAGE_CHARS, RECALL, RECALL_DEF

logger = logging.getLogger(__name__)

#: 终止工具名。模型调它 = 本轮结束。
ANSWER = "answer"
CLARIFY = "clarify"
#: 本地工具：不碰 Java，只改会话状态 —— 所以**不扣工具预算、也不走去重缓存**
#: （`back` 调两次就该退两级，缓存它等于没退）。
NAVIGATE = "navigate"

#: 交给模型的工具清单。字段说明来自 `ToolSpec`，不在这里重写一遍。
_ANSWER_DEF: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": ANSWER,
        "description": (
            "给出最终回答并结束本轮。证据足够时调用；"
            "不要把工具结果原样复述，要讲清谁触发、按什么顺序、为什么。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "headline": {
                    "type": "string",
                    "description": "一句话结论，不超过 40 字。",
                },
                "sections": {
                    "type": "array",
                    "minItems": 1,
                    "description": "顺序固定：先结论、再路径、再细节。每段 1~3 句。",
                    "items": {
                        "type": "object",
                        "properties": {
                            "title": {"type": "string"},
                            "body": {
                                "type": "string",
                                "description": "Markdown 正文。类名、方法名用反引号包起来。",
                            },
                            "citedUids": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": (
                                    "只填给这一段提供依据的 uid，必须出现在工具结果里。"
                                    "讲图的边界时留空数组。"
                                ),
                            },
                        },
                        "required": ["body"],
                    },
                },
            },
            "required": ["sections"],
        },
    },
}


_CLARIFY_DEF: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": CLARIFY,
        "description": (
            "问题有歧义、缺少起点、或者超出这个项目能回答的范围时，"
            "向用户反问一句并结束本轮。**不要用它替代回答** —— 能查就先查。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "question": {
                    "type": "string",
                    "description": "要问用户的话，一句话。",
                },
                "options": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "可点的候选（0~3 个），每项会被当成用户下一句话发回来。",
                },
            },
            "required": ["question"],
        },
    },
}

_NAVIGATE_DEF: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": NAVIGATE,
        "description": (
            "移动会话的锚点（画布焦点）。focus 把锚点移到一个已知的类，"
            "back 退回上一个，clear 清空。查图本身**不会**改用户画布，只有这个工具会。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["focus", "back", "clear"],
                    "description": "focus 需要同时给 uid。",
                },
                "uid": {
                    "type": "string",
                    "description": "action=focus 时的类全限定名，必须是本轮见过的。",
                },
            },
            "required": ["action"],
        },
    },
}


def tool_definitions(*, recall_enabled: bool = False) -> list[dict[str, Any]]:
    """注册表中的数据工具与本地导航、澄清、作答工具，按稳定顺序提供给模型。"""
    definitions = [
        {
            "type": "function",
            "function": {
                "name": spec.name,
                "description": spec.description,
                "parameters": spec.input_schema,
            },
        }
        for spec in TOOLS.values()
    ]
    if recall_enabled:
        definitions.append(RECALL_DEF)
    definitions.extend([_NAVIGATE_DEF, _CLARIFY_DEF, _ANSWER_DEF])
    return definitions


# ==================== 主入口 ====================


@dataclass
class _Findings:
    """审计保留完整历史，回答、出图和源码引用仅使用当前版本的材料。"""

    known: set[str]
    messages: list[dict[str, Any]]
    revision: RecallState
    recall: RecallSession | None
    recall_indices: list[int] = field(default_factory=list)
    system_without_hits: str | None = None
    material_indices: list[int] = field(default_factory=list)
    evidence: set[str] = field(default_factory=set)
    envelopes: list[ToolEnvelope] = field(default_factory=list)
    visible_types: set[str] = field(default_factory=set)
    pending_types: set[str] = field(default_factory=set)
    roster: set[str] | None = None

    async def start_plan(self) -> None:
        if self.revision.conflict:
            # Java 后续返回了另一版本，下一次规划与强制收尾都不能继续沿用旧事实。
            expired = json.dumps({"status": "unavailable", "reason": "revision_conflict", "memories": []})
            for index in self.recall_indices:
                self.messages[index] = {**self.messages[index], "content": expired}
            self.recall_indices.clear()
            if self.system_without_hits is not None:
                self.messages[0] = {"role": "system", "content": self.system_without_hits}
        if self.recall:
            await self.recall.expose()
        # 同一批里先查源码再 answer 时，该回答还没有读过刚取回的内容。
        self.visible_types.update(self.pending_types)
        self.pending_types.clear()

    def record(
        self, ctx: AgentContext, call: ToolCall, outcome: ToolOutcome, visible_source: str
    ) -> None:
        if outcome.revision_changed:
            # 只替换后续模型请求中的正文。调用 ID、历史请求和落库转录必须保持原样。
            expired = _error_content("stale_graph", "图版本已变化，原查询结果已失效，请按需重新查询。")
            for index in self.material_indices:
                self.messages[index] = {**self.messages[index], "content": expired}
            self.material_indices.clear()
            self.known = _seed_known(ctx, ctx.turn.retrieval)
            self.evidence.clear()
            self.envelopes.clear()
            self.visible_types.clear()
            self.pending_types.clear()
            self.roster = None
        env = outcome.env
        if env is None or outcome.kind == "cached":
            return
        ctx.turn.tool_results.append(ToolResult(call.name, env))
        self.envelopes.append(env)
        if not env.ok:
            return
        gained = evidence_uids([env])
        self.evidence.update(gained)
        self.known.update(gained | _collect_uids(env.data))
        self.pending_types.update(_SOURCE_TYPE.findall(visible_source))


async def run_agent_turn(
    ctx: AgentContext,
    message: str,
    java: JavaClient,
    llm: Completer,
    retriever: Retriever | None = None,
    memory: MemoryService | None = None,
    *,
    on_step: StepHook | None = None,
    retry_enabled: bool | None = None,
    stall_guard_enabled: bool | None = None,
    tool_deadline: float | None = None,
    recall_mode: RecallMode | None = None,
) -> AgentResponse:
    """跑一轮多步调查。

    `tool_deadline` 可用 loop.time() 指定本轮数据工具的最晚外发和结束时间。
    两个可选开关只覆盖本轮，便于在同一进程对照评测。

    `retriever` 只用来做**初始提示**（在第一次 LLM 之前），
    模型仍然可以自己再 `classes` 一次 —— 预检索是省一次往返，不是唯一入口。

    `on_step` 是**观察者**，不是控制点：它只能看到步骤，不能改变循环走向。
    回调抛异常会被吞掉并记日志 —— 推流断了不该让整轮回答失败。

    recall_mode 供隔离评测覆盖。画像和写入只看总开关，规则预召回仅限 rule_based。
    """
    ctx.begin_turn(message)
    started = time.perf_counter()
    steps: list[Step] = []
    # 预检索
    retrieval = await retrieve(ctx, message, retriever, steps, on_step)
    ctx.turn.retrieval = retrieval
    if retrieval.candidates:
        ctx.append_retrieval(
            render_candidates(retrieval.candidates),
            uids=[c.uid for c in retrieval.candidates],
        )
    # 能力候选单独一条 retrieval 消息；为空时完全不出现，保持「没命中就逐字不变」。
    # uids 用 entry_uid：那才是能照抄去调工具的入口类。
    if getattr(retrieval, "capabilities", None):
        ctx.append_retrieval(
            render_capabilities(retrieval.capabilities),
            uids=[c.entry_uid for c in retrieval.capabilities],
        )
    mode = recall_mode if recall_mode is not None else settings.memory_recall_mode
    if memory is None or not memory.enabled:
        mode = "disabled"
    revision = RecallState()
    memory_hits: list[MemoryHit] = []
    if mode == "rule_based" and memory is not None:
        trigger = memory_trigger(ctx, message, retrieval)
        if trigger is not None:
            try:
                async with asyncio.timeout_at(tool_deadline):
                    rev = await revision.resolve_turn_rev(ctx, java)
                    if rev is not None:
                        memory_hits = await recall_memories(
                            ctx, message, memory, steps, trigger, on_step, graph_rev=rev,
                        )
            except TimeoutError:
                logger.warning("规则召回超时，本轮跳过")
    ctx.turn.memory_hits = memory_hits
    recall = RecallSession(memory, revision) if mode == "agent_only" and memory is not None else None

    policy = ToolExecutionState()
    policy.upstream_deadline = tool_deadline
    progress = BatchProgress()
    try:
        return await _investigate(
            ctx, message, java, llm, memory, steps, started, on_step, policy, progress,
            settings.tool_retry_enabled if retry_enabled is None else retry_enabled,
            settings.tool_stall_guard_enabled if stall_guard_enabled is None else stall_guard_enabled,
            revision, recall,
        )
    except (InternalAuthError, LLMNotConfiguredError) as exc:
        logger.error("turn_failed run_id=%s reason=%s", policy.run_id, type(exc).__name__)
        raise
    finally:
        # 不依赖 commit_turn。断连或致命错误也能核对派发次数。
        ctx.turn.tool_metrics.update(
            recall_calls=recall.calls if recall else 0, recall_rev_requests=revision.rev_requests,
            http_attempts=policy.http_attempts, retry_count=policy.retry_count,
            cache_hits=policy.cache_hits, suppressed_count=policy.suppressed_count,
            recovered_count=policy.recovered_count, failed_count=policy.failed_count,
            stalled_batches=progress.stalled_batches, stop_candidates=progress.stop_candidates,
            resumed_after_candidate=progress.resumed_after_candidate,
        )
        logger.info(
            "turn_tools run_id=%s mode=%s llm=%d queries=%d metrics=%s",
            policy.run_id, mode, ctx.budget.llm_calls_this_turn, ctx.budget.tool_calls_this_turn,
            json.dumps(ctx.turn.tool_metrics, sort_keys=True),
        )


async def _investigate(
    ctx: AgentContext, message: str, java: JavaClient, llm: Completer,
    memory: MemoryService | None, steps: list[Step], started: float, on_step: StepHook | None,
    policy: ToolExecutionState, progress: BatchProgress, retry_enabled: bool,
    stall_guard_enabled: bool, revision: RecallState, recall: RecallSession | None,
) -> AgentResponse:
    nav_commands: list[UICmd] = []
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": agent_system(ctx, ctx.turn.memory_hits, recall_enabled=recall is not None)},
        *ctx.to_llm_messages(),
    ]

    profile_prompt = ""
    if memory is not None and memory.enabled:
        try:
            async with asyncio.timeout(settings.memory_recall_timeout):
                profile = await memory.profile_context(ctx.user_id, ctx.project_id)
            if profile:
                profile_prompt = render_profile(profile)
                messages[0]["content"] += profile_prompt
        except InternalAuthError:
            raise
        except Exception:
            logger.warning("画像读取失败，本轮跳过画像")
        ids = [h.id for h in ctx.turn.memory_hits[:PROMPT_MEMORY_LIMIT]]
        if ids:
            await mark_exposed(memory, ids)

    findings = _Findings(_seed_known(ctx, ctx.turn.retrieval), messages, revision, recall)
    if ctx.turn.memory_hits:
        findings.system_without_hits = agent_system(ctx) + profile_prompt
    tools = tool_definitions(recall_enabled=recall is not None)
    evidence, envelopes = findings.evidence, findings.envelopes
    if ctx.method_uid:
        await _prefetch_locked_method(ctx, java, messages, findings, policy, steps, on_step)

    force_reason = "本轮调查预算已用完"
    try:
        while not _exhausted(ctx) and not policy.expired():
            await findings.start_plan()
            result = await _ask(ctx, messages, llm, steps, tools=tools, on_step=on_step)
            _remember(ctx, messages, result)
            if not result.tool_calls:
                force_reason = "上一次没有给出结构化回答"
                break

            index = 0
            while index < len(result.tool_calls):
                call = result.tool_calls[index]
                if call.name == ANSWER:
                    explanation = await _accept_answer(call, findings, java, ctx)
                    if explanation is not None:
                        progress.finish_batch(terminal=True)
                        _settle(ctx, messages, result.tool_calls[index:], accepted=call)
                        return await _respond_answer(
                            ctx, message, explanation, envelopes, evidence, steps, started,
                            nav_commands, memory,
                        )
                    kind = "invalid"
                    content = _error_content(
                        "invalid_arguments",
                        "answer 的参数不合规：需要非空的 sections，每段有 body，citedUids 只能是字符串数组。",
                        field="sections",
                    )
                elif call.name == CLARIFY:
                    asked = _accept_clarify(call)
                    if asked is not None:
                        question, options = asked
                        progress.finish_batch(terminal=True)
                        _settle(ctx, messages, result.tool_calls[index:], accepted=call)
                        return _respond_clarify(ctx, question, options, envelopes, steps, started)
                    kind = "invalid"
                    content = _error_content(
                        "invalid_arguments", "clarify 需要非空的 question。", field="question",
                    )
                elif call.name == NAVIGATE:
                    before = (ctx.focus, tuple(ctx.focus_stack))
                    content, command = _run_navigate(ctx, call, findings.known, steps, on_step)
                    if command is not None:
                        nav_commands[:] = [command]
                    changed = before != (ctx.focus, tuple(ctx.focus_stack))
                    kind = "moved" if changed else ("invalid" if command is None else "unchanged")
                else:
                    index = await _read_segment(
                        ctx, result.tool_calls, index, java, findings, policy, steps, on_step,
                        retry_enabled, progress,
                    )
                    continue
                _append_tool(ctx, messages, call, content)
                progress.observe(kind, call, content)
                index += 1

            stalled = progress.finish_batch()
            if stalled:
                logger.info("turn_stall run_id=%s consecutive=%d", policy.run_id, stalled)
            if stall_guard_enabled and not _exhausted(ctx) and not policy.expired():
                if stalled >= 3:
                    force_reason = "连续三次规划都没有获得新信息"
                    ctx.turn.tool_metrics["stall_stops"] = 1
                    break
                if stalled == 2:
                    messages.append({
                        "role": "system",
                        "content": "连续两次规划没有新进展。请换工具或调整参数，或根据已有证据作答并说明缺口。",
                    })
                    ctx.turn.tool_metrics["stall_prompts"] = 1
    except LLMNotConfiguredError:
        raise
    except LLMError as e:
        logger.warning("循环里 LLM 不可用，退回模板：%s", type(e).__name__)
        return await _template_response(
            ctx, message, envelopes, evidence, steps, started, nav_commands, memory
        )

    return await _force_answer(
        ctx, message, java, messages, findings, steps, started, llm,
        nav_commands, memory, on_step, force_reason,
    )


# ==================== 单次模型调用 ====================


async def _ask(
    ctx: AgentContext,
    messages: list[dict[str, Any]],
    llm: Completer,
    steps: list[Step],
    *,
    tools: list[dict[str, Any]] | None = None,
    tool_choice: str | dict[str, Any] | None = None,
    on_step: StepHook | None = None,
) -> LLMResult:
    ctx.budget.steps_used += 1
    ctx.budget.llm_calls_this_turn += 1
    started = time.perf_counter()
    result = await llm.complete(
        messages,
        tools=tools if tools is not None else tool_definitions(),
        tool_choice=tool_choice,
    )

    ctx.turn.llm_calls.append({
        "purpose": "agent",
        "model": settings.llm_model,
        "rawResponse": result.text,
        # 连 arguments 一起留：`answer` 的结构化输出只在 tool_call 里，
        # 不存就没法在评测里数「引用越界」——落库的 citations 已经被过滤过了。
        "toolCalls": [{"name": c.name, "arguments": _audit_arguments(c)} for c in result.tool_calls],
        # 收尾那次要能认出来：DeepSeek 会**无视**强制指定函数的 tool_choice，
        # 不记录的话「为什么退化成模板」只能靠猜。
        "toolChoice": tool_choice,
        "tokensIn": result.tokens_in,
        "tokensOut": result.tokens_out,
        "latencyMs": _ms(started),
    })
    detail = f"规划#{ctx.budget.llm_calls_this_turn}"
    if result.tool_calls:
        detail += "：" + "、".join(
            c.name if c.name in TOOLS or c.name in (ANSWER, CLARIFY, NAVIGATE, RECALL) else "unknown_tool"
            for c in result.tool_calls
        )
    _add_step(steps, on_step, StepType.PLAN, detail, _ms(started))
    return result


# ==================== 单次工具调用 ====================


def _segment_end(calls: tuple[ToolCall, ...], start: int, remaining: int) -> int:
    """每段至多一个 Java 查询，保留代码工具间的已知实体、缓存和重试顺序。

    overview 本身可提供图版本，优先串行复用。额度紧张时按原顺序逐个处理，
    避免记忆预占抢走排在前面的 Java 调用额度。即使预算为零也要结清缓存命中。
    """
    code_seen = False
    end = start
    while end < min(len(calls), start + max(1, remaining)):
        name = calls[end].name
        if name != RECALL:
            if name == "overview" or name not in TOOLS or code_seen or not TOOLS[name].cacheable:
                break
            code_seen = True
        end += 1
    return max(start + 1, end)


async def _read_segment(
    ctx: AgentContext, calls: tuple[ToolCall, ...], start: int, java: JavaClient, findings: _Findings,
    policy: ToolExecutionState, steps: list[Step], on_step: StepHook | None,
    retry_enabled: bool, progress: BatchProgress,
) -> int:
    recall = findings.recall
    remaining = ctx.budget.tool_calls_limit - ctx.budget.tool_calls_this_turn
    end = _segment_end(calls, start, remaining) if recall else start + 1
    requests: dict[int, RecallRequest] = {}
    code: ToolOutcome | None = None
    code_ms = 0

    async def fetch_code(call: ToolCall) -> None:
        nonlocal code, code_ms
        started = time.perf_counter()
        code = await policy.execute(call, ctx, java, findings.known, retry_enabled=retry_enabled)
        code_ms = _ms(started)

    jobs = []
    for i in range(start, end):
        call = calls[i]
        if recall and call.name == RECALL:
            requests[i] = request = recall.reserve(ctx, call, policy)
            if request.dispatched:
                jobs.append(recall.fetch(request, ctx, java, policy))
        else:
            jobs.append(fetch_code(call))
    if len(jobs) == 1:
        await jobs[0]
    elif jobs:
        # gather 遇到致命错误默认不取消兄弟任务。显式回收，并保持原异常类型。
        tasks = [asyncio.create_task(job) for job in jobs]
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    if code and code.env is not None:
        findings.revision.observe(code.env)
    for i in range(start, end):
        call = calls[i]
        transcript = None
        if recall and i in requests:
            reply = recall.commit(ctx, requests[i], policy.run_id)
            kind, content, transcript = reply.kind, reply.content, reply.transcript
            _add_step(steps, on_step, StepType.TOOL, f"{RECALL}({reply.status})", reply.latency_ms)
            if kind == "success":
                findings.recall_indices.append(len(findings.messages))
        else:
            assert code is not None
            kind, content = _commit_code(ctx, call, findings, code, steps, on_step, code_ms)
            if call.name in TOOLS and kind not in ("invalid", "budget"):
                findings.material_indices.append(len(findings.messages))
        _append_tool(ctx, findings.messages, call, content, transcript=transcript)
        progress.observe(kind, call, content)
    return end


def _commit_code(
    ctx: AgentContext, call: ToolCall, findings: _Findings, outcome: ToolOutcome,
    steps: list[Step], on_step: StepHook | None, elapsed: int,
) -> tuple[str, str]:

    if outcome.env is not None:
        rendered = render_bounded_tool_result(outcome.env, MAX_TOOL_MESSAGE_CHARS)
        content = rendered.content
        findings.record(ctx, call, outcome, rendered.visible_source)
    else:
        assert outcome.error is not None
        content = bound_tool_content(outcome.error, MAX_TOOL_MESSAGE_CHARS)

    name = call.name if call.name in TOOLS else "unknown_tool"
    _add_step(steps, on_step, StepType.TOOL, f"{name}({outcome.kind})", elapsed)
    return outcome.kind, content


async def _prefetch_locked_method(
    ctx: AgentContext, java: JavaClient, messages: list[dict[str, Any]],
    findings: _Findings, policy: ToolExecutionState, steps: list[Step], on_step: StepHook | None,
) -> None:
    """预取仅在成功时构造在途交换。失败仍占首次外发预算，不影响模型主动查询。"""
    call = ToolCall(
        id="call_locked_method", name="method-body",
        arguments=json.dumps(
            {"methodUid": ctx.method_uid, "maxLines": DEFAULT_METHOD_MAX_LINES}, ensure_ascii=False,
        ),
    )
    started = time.perf_counter()
    outcome = await policy.execute(call, ctx, java, findings.known, retry_enabled=False, prefetch=True)
    if outcome.kind == "success" and outcome.env is not None:
        findings.revision.observe(outcome.env)
        _, content = _commit_code(ctx, call, findings, outcome, steps, on_step, _ms(started))
        messages.append(LLMResult(content=None, tool_calls=(call,)).to_message())
        messages.append({"role": "tool", "tool_call_id": call.id, "content": content})
        findings.material_indices.append(len(messages) - 1)


# ==================== 收尾 ====================


async def _force_answer(
    ctx: AgentContext, message: str, java: JavaClient, messages: list[dict[str, Any]],
    findings: _Findings, steps: list[Step], started: float, llm: Completer,
    nav_commands: list[UICmd], memory: MemoryService | None, on_step: StepHook | None,
    reason: str,
) -> AgentResponse:
    """只给 answer + required，防止模型忽略指定工具，再次发起调查。"""
    await findings.start_plan()
    envelopes, evidence = findings.envelopes, findings.evidence
    nudge = {
        "role": "system",
        "content": f"{reason}。现在只能调用 answer 给出最终回答，不要再调用任何其他工具。",
    }
    try:
        result = await _ask(
            ctx, [*messages, nudge], llm, steps,
            tools=[_ANSWER_DEF], tool_choice="required", on_step=on_step,
        )
    except LLMNotConfiguredError:
        raise
    except LLMError as e:
        logger.warning("强制收尾失败：%s", type(e).__name__)
        return await _template_response(
            ctx, message, envelopes, evidence, steps, started, nav_commands, memory
        )

    # 强制答复同样属于模型转录，必须先记 assistant 再结清所有 ID。
    _remember(ctx, messages, result)
    candidate = next((c for c in result.tool_calls if c.name == ANSWER), None)
    explanation = None
    if candidate is not None:
        explanation = await _accept_answer(candidate, findings, java, ctx)
    _settle(ctx, messages, result.tool_calls, accepted=candidate, invalid=explanation is None)
    if explanation is not None:
        return await _respond_answer(
            ctx, message, explanation, envelopes, evidence, steps, started,
            nav_commands, memory,
        )

    return await _template_response(
        ctx, message, envelopes, evidence, steps, started, nav_commands, memory
    )


async def _accept_answer(
    call: ToolCall, findings: _Findings, java: JavaClient, ctx: AgentContext,
) -> ExplainResult | None:
    """图证据之外，只接受模型已读到且确有其类的源码引用。"""
    grounded = findings.evidence | await _source_uids(
        findings, java, ctx, _proposed_uids(call.arguments) - findings.evidence
    )
    try:
        return parse_answer(call.arguments, grounded)
    except ExplainParseError:
        logger.warning("answer 参数不合规")
        return None


def _accept_clarify(call: ToolCall) -> tuple[str, list[str]] | None:
    """`clarify` 只要求一句非空的问话；options 是可选的字符串数组，最多留 3 个。"""
    try:
        args = json.loads(call.arguments or "{}")
    except (ValueError, RecursionError):
        return None
    if not isinstance(args, dict):
        return None

    question = args.get("question")
    if not isinstance(question, str) or not question.strip():
        return None

    raw_options = args.get("options")
    options = []
    if isinstance(raw_options, list):
        options = [o.strip() for o in raw_options if isinstance(o, str) and o.strip()]
    return question.strip(), options[:3]


def _respond_clarify(
    ctx: AgentContext,
    question: str,
    options: list[str],
    envelopes: list[ToolEnvelope],
    steps: list[Step],
    started: float,
) -> AgentResponse:
    """反问并结束。

    **不返回图**：这一轮的意思是「我还不确定」，
    这时候再画一张图只会引导用户往错的方向看。

    `append_event` 是必须的 —— 窗口收缩会把 `tool_calls` 摘掉，
    只靠 assistant 消息里的 clarify 参数，下一轮就看不到自己问过什么了。
    """
    ctx.append_event(question, outcome="CLARIFY")
    ctx.turn.answer_message = question
    ctx.turn.steps = list(steps)
    ctx.finish_turn("CLARIFY", _ms(started))

    return AgentResponse(
        conversation_id=ctx.conversation_id,
        message=question,
        suggestions=[Suggestion(label=o, message=o) for o in options],
        steps=steps,
        meta=Meta(intent=None, confidence=1.0,
                  graph_rev=_graph_rev(envelopes), latency_ms=_ms(started)),
    )


def _run_navigate(
    ctx: AgentContext, call: ToolCall, known: set[str], steps: list[Step],
    on_step: StepHook | None = None,
) -> tuple[str, UICmd | None]:
    """本地导航：只改 `ctx.focus` / `focus_stack`，**不碰 Java、不扣工具预算**。

    返回 `(回填给模型的文本, 要带给前端的命令)`。命令只在**没有任何工具能产图**
    时才会被采用 —— 有 `SHOW_PATH` 的时候用它会让用户每次都被打回焦点视图。
    """
    try:
        args = json.loads(call.arguments or "{}")
    except (ValueError, RecursionError):
        return _error_content(
            "invalid_arguments", "arguments 不是合法 JSON", field="arguments"
        ), None
    if not isinstance(args, dict):
        return _error_content(
            "invalid_arguments", "arguments 必须是 JSON 对象", field="arguments"
        ), None

    action = args.get("action")
    started = time.perf_counter()
    command: UICmd | None = None

    if action == "focus":
        raw = args.get("uid")
        if not isinstance(raw, str) or not raw.strip():
            return _error_content(
                "invalid_arguments", "action=focus 需要 uid", field="uid"
            ), None
        uid = owner_of(raw.strip())
        if uid not in known:
            sample = sorted(known)[:5]
            hint = (
                f"{uid} 不在本轮已见过的实体里；先用 classes 或 call-chain 找到它，"
                f"或从这些已知起点里选：{sample}"
                if sample
                else "本轮还没查到任何实体；先调 classes 或 overview"
            )
            return _error_content("invalid_arguments", hint, field="uid"), None
        if ctx.focus is None or ctx.focus.uid != uid:
            if ctx.focus is not None:
                ctx.focus_stack.append(ctx.focus.uid)
            ctx.focus = NodeRef(type=NodeRefType.CLASS, uid=uid)
        note = f"会话锚点已移到 {uid}"
        command = UICmd(op=UiOp.FOCUS_NODE, target=ctx.focus, rev=ctx.viewport.rev)

    elif action == "back":
        if ctx.focus_stack:
            uid = ctx.focus_stack.pop()
            ctx.focus = NodeRef(type=NodeRefType.CLASS, uid=uid)
            note = f"回到上一个锚点：{uid}"
            command = UICmd(op=UiOp.FOCUS_NODE, target=ctx.focus, rev=ctx.viewport.rev)
        else:
            ctx.focus = None
            note = "已经在最开始了"
            command = UICmd(op=UiOp.CLEAR_VIEW, rev=ctx.viewport.rev)

    elif action == "clear":
        ctx.focus = None
        note = "已清空锚点"
        command = UICmd(op=UiOp.CLEAR_VIEW, rev=ctx.viewport.rev)

    else:
        return _error_content(
            "invalid_arguments", "action 只能是 focus / back / clear", field="action"
        ), None

    _add_step(steps, on_step, StepType.TOOL, f"navigate({action})", _ms(started))
    return json.dumps(
        {
            "ok": True,
            "action": action,
            "focus": ctx.focus.uid if ctx.focus is not None else None,
            "note": note,
        },
        ensure_ascii=False,
    ), command


async def _respond_answer(
    ctx: AgentContext,
    message: str,
    explanation: ExplainResult,
    envelopes: list[ToolEnvelope],
    evidence: set[str],
    steps: list[Step],
    started: float,
    nav_commands: list[UICmd],
    memory: MemoryService | None,
) -> AgentResponse:
    ctx.turn.evidence = sorted(evidence)
    stage_explicit(ctx, message, _graph_rev(envelopes), memory, explanation.headline)

    # 有能产图的工具就用它推出来的命令；一个都没有时才用 navigate 留下的那条。
    commands = _ui_commands_for_all(envelopes, ctx) or nav_commands
    kept, dropped = filter_ui_commands(commands, evidence | _canvas_uids(ctx))
    if dropped:
        logger.warning("丢弃了 %d 条指向不存在节点的 UICommand：%s",
                       len(dropped), [c.op.value for c in dropped])

    graph = _merge_graph(envelopes)
    _record_answer(ctx, explanation, evidence, kept, graph, steps, started)
    return _response(ctx, explanation.message, explanation.headline,
                     explanation.citations, explanation.sections,
                     kept, graph, steps, evidence, envelopes, started)


async def _template_response(
    ctx: AgentContext,
    message: str,
    envelopes: list[ToolEnvelope],
    evidence: set[str],
    steps: list[Step],
    started: float,
    nav_commands: list[UICmd],
    memory: MemoryService | None,
) -> AgentResponse:
    """最后的兜底：拼一段句句有出处的话，并如实说是降级。

    前缀在这里加而不是在 `template_answer` 里 —— 预算耗尽时模型本身是好的，
    写「讲解服务不可用」就是在撒谎。
    """
    citations, body = template_answer(envelopes, evidence)
    text = f"（本轮没能生成结构化讲解，以下是已经查到的结果）{body}"

    ctx.turn.evidence = sorted(evidence)
    stage_explicit(ctx, message, _graph_rev(envelopes), memory)

    graph = _merge_graph(envelopes)
    commands = _ui_commands_for_all(envelopes, ctx) or nav_commands
    kept, _ = filter_ui_commands(commands, evidence | _canvas_uids(ctx))

    ctx.append_answer(text, citations=[c.model_dump(mode="json", by_alias=True)
                                       for c in citations], degraded=True)
    ctx.turn.headline = None
    ctx.turn.answer_message = text
    ctx.turn.sections = []
    ctx.turn.citations = citations
    ctx.turn.evidence = sorted(evidence)
    ctx.turn.ui_commands = kept
    ctx.turn.graph = graph
    ctx.turn.steps = list(steps)
    ctx.turn.degraded = True
    ctx.finish_turn("DEGRADED", _ms(started))

    return AgentResponse(
        conversation_id=ctx.conversation_id,
        message=text,
        citations=citations,
        ui_commands=kept,
        graph=graph,
        suggestions=suggestions(ctx),
        steps=steps,
        meta=Meta(intent=None, confidence=1.0,
                  graph_rev=_graph_rev(envelopes), latency_ms=_ms(started)),
    )



def _record_answer(
    ctx: AgentContext,
    explanation: ExplainResult,
    evidence: set[str],
    commands: list[UICmd],
    graph: GraphPatch | None,
    steps: list[Step],
    started: float,
) -> None:
    ctx.append_answer(
        explanation.message,
        headline=explanation.headline,
        sections=[s.model_dump(mode="json", by_alias=True) for s in explanation.sections],
        citations=[c.model_dump(mode="json", by_alias=True) for c in explanation.citations],
        degraded=explanation.degraded,
    )
    ctx.turn.headline = explanation.headline
    ctx.turn.answer_message = explanation.message
    ctx.turn.sections = explanation.sections
    ctx.turn.citations = explanation.citations
    ctx.turn.evidence = sorted(evidence)
    ctx.turn.ui_commands = commands
    ctx.turn.graph = graph
    ctx.turn.steps = list(steps)
    ctx.finish_turn("OK", _ms(started))


def _response(
    ctx: AgentContext,
    message: str,
    headline: str | None,
    citations: list,
    sections: list,
    commands: list[UICmd],
    graph: GraphPatch | None,
    steps: list[Step],
    evidence: set[str],
    envelopes: list[ToolEnvelope],
    started: float,
) -> AgentResponse:
    return AgentResponse(
        conversation_id=ctx.conversation_id,
        message=message,
        headline=headline,
        sections=sections,
        citations=citations,
        ui_commands=commands,
        graph=graph,
        suggestions=suggestions(ctx),
        steps=steps,
        # 六选一还在，意图这一栏对本轮没有意义 —— 写一个可识别的标签，
        # 而不是硬塞一个假的 EXPLORE_xxx。第三步会把它换成 None。
        meta=Meta(intent=None, confidence=1.0,
                  graph_rev=_graph_rev(envelopes), latency_ms=_ms(started)),
    )


# ==================== 消息流 ====================


def _audit_arguments(call: ToolCall) -> str:
    # 补查可能直接引用上次召回的正文。持久记录只保留调用配对，不转存查询内容。
    return "{}" if call.name == RECALL else call.arguments


def _remember(ctx: AgentContext, messages: list[dict[str, Any]], result: LLMResult) -> None:
    """本轮消息保留完整调用，持久转录移除记忆工具的查询参数。"""
    messages.append(result.to_message())
    ctx.append_message(ChatMessage(
        role=MessageRole.ASSISTANT,
        content=result.content,
        tool_calls=[c.model_copy(update={"arguments": _audit_arguments(c)}) for c in result.tool_calls] or None,
    ))


def _append_tool(
    ctx: AgentContext, messages: list[dict[str, Any]], call: ToolCall, content: str,
    *, transcript: str | None = None,
) -> None:
    content = bound_tool_content(content, MAX_TOOL_MESSAGE_CHARS)
    messages.append({"role": "tool", "tool_call_id": call.id, "content": content})
    ctx.append_message(ChatMessage(
        role=MessageRole.TOOL,
        content=content if transcript is None else transcript,
        name=call.name,
        tool_call_id=call.id,
    ))


def _settle(
    ctx: AgentContext, messages: list[dict[str, Any]], calls: tuple[ToolCall, ...],
    *, accepted: ToolCall | None, invalid: bool = False,
) -> None:
    """只采纳真正执行的终止调用，其余调用按原顺序逐一标记。"""
    notes = {ANSWER: "已采纳为最终回答", CLARIFY: "已采纳为澄清"}
    for call in calls:
        if call is not accepted:
            content = _error_content("skipped", "本轮已结束，未执行")
        elif invalid:
            content = _error_content("invalid_arguments", "强制作答格式不合规，已降级")
        else:
            content = json.dumps({"ok": True, "note": notes[call.name]}, ensure_ascii=False)
        _append_tool(ctx, messages, call, content)


# ==================== 已知实体 ====================


def _seed_known(ctx: AgentContext, retrieval: Any) -> set[str]:
    """本轮的初始起点：用户选中的类、锁定的方法、预检索的候选。

    **不等于证据** —— 它只决定「模型能不能拿这个 uid 去查」，
    引用白名单仍然只认工具返回的 evidence。
    """
    known: set[str] = set()
    if ctx.focus is not None:
        known.add(ctx.focus.uid)
    # 焦点栈里的都是**上一轮真实工具结果**存下来的，`back` 回去之后要能接着查
    known.update(ctx.focus_stack)
    if ctx.method_uid:
        known.add(ctx.method_uid)
        known.add(owner_of(ctx.method_uid))
    for candidate in getattr(retrieval, "candidates", ()) or ():
        known.add(candidate.uid)
    # 能力候选本身不是类 uid；能当起点的是入口方法 uid 与入口类 uid。
    # `owner_of` 取 `#` 左边，入口类才是类级工具要的那个字符串。
    for cap in getattr(retrieval, "capabilities", ()) or ():
        if not cap.entry_uid:
            continue
        known.add(cap.entry_uid)
        known.add(owner_of(cap.entry_uid))
    return known


#: 契约里所有表示实体的字段名。新增 DTO 时如果换了名字，这里要跟着加。
_UID_FIELDS = frozenset({"qualifiedName", "uid", "from", "to", "owner", "entryClassUid"})

#: 源码里的类名 token。`String` / `Integer` 这类也会命中，靠 roster 过滤掉。
# 保留显式包名，避免用 pkg.other.OrderDTO 为 pkg.shop.OrderDTO 背书。
_SOURCE_TYPE = re.compile(r"\b(?:[a-z_$][\w$]*\.)*[A-Z][A-Za-z0-9_]{2,}\b")


def _collect_uids(data: Any) -> set[str]:
    """从工具 data 里捞出所有全限定名。

    为什么不只看 `evidence`：`classes` 是个纯清单，没有 evidence ——
    模型拿它挑出来的类名，必须能成为下一次调用的起点，否则「先列再查」永远走不通。
    """
    found: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, str):
            return
        if isinstance(node, list):
            for item in node:
                walk(item)
            return
        if hasattr(node, "model_dump"):
            node = node.model_dump(by_alias=True)
        if isinstance(node, dict):
            for key, value in node.items():
                if key in _UID_FIELDS and isinstance(value, str) and value:
                    found.add(value)
                else:
                    walk(value)

    walk(data)
    return found


def _uids_in(envelopes: list[ToolEnvelope]) -> set[str]:
    uids: set[str] = set()
    for env in envelopes:
        if not env.ok:
            continue
        uids |= _collect_uids(env.data)
        for e in env.evidence:
            uids.add(e.from_)
            if e.to:
                uids.add(e.to)
    return uids


async def _class_uids(
    java: JavaClient, ctx: AgentContext, graph_rev: int, revision: RecallState,
) -> set[str]:
    """项目类名表（最多 200 项）。**只进内存、不进 prompt、不扣工具预算**。

    只在本轮读过源码、且源码里出现了花名册里没有的类名时才补这一次 ——
    它是**校验**用的权威名单，不是模型手里的工具。
    """
    metrics = ctx.turn.tool_metrics
    metrics["roster_attempts"] = metrics.get("roster_attempts", 0) + 1
    try:
        env = await execute_tool(
            "classes", java, ToolContext(project_id=ctx.project_id), {"limit": 200}
        )
    except (ToolError, ToolTransportError, ToolContractError) as e:
        logger.info("补全类名表失败，引用只能按已知实体校验：%s", type(e).__name__)
        return set()
    revision.observe(env)
    if not env.ok or env.data is None or env.graph_rev != graph_rev:
        return set()
    # 不假设 data 一定是 list[ClassNode]：走通用采集，非清单形状自然得空集
    return _collect_uids(env.data)

#`_proposed_uids(call.arguments)`：从模型这次 answer 的参数里提取它想要引用的所有 `citedUids`
def _proposed_uids(arguments: str) -> set[str]:
    """从 `answer` 的参数里取出模型提出的引用。只为校验用，不做别的。"""
    try:
        obj = json.loads(arguments or "{}")
    except (ValueError, RecursionError):
        return set()
    if not isinstance(obj, dict):
        return set()

    sections = obj.get("sections")
    if sections is None:
        sections = [obj]
    if not isinstance(sections, list):
        return set()
    return {
        uid for section in sections
        if isinstance(section, dict) and isinstance(section.get("citedUids"), list)
        for uid in section["citedUids"] if isinstance(uid, str)
    }


async def _source_uids(
    findings: _Findings, java: JavaClient, ctx: AgentContext, wanted: set[str],
) -> set[str]:
    """只核验模型提出的完整 uid。同名类不互相替代，按图版本复用校验名单。"""
    hits = {
        uid for uid in wanted
        if uid in findings.visible_types or uid.rsplit(".", 1)[-1] in findings.visible_types
    }
    if not hits:
        return set()
    uids = _uids_in(findings.envelopes)
    if not hits <= uids:
        if findings.roster is None:
            findings.roster = await _class_uids(
                java, ctx, findings.envelopes[-1].graph_rev, findings.revision,
            )
        uids.update(findings.roster)
    return hits & uids


# ==================== 出图 ====================


def _ui_commands_for_all(
    envelopes: list[ToolEnvelope], ctx: AgentContext
) -> list[UICmd]:
    """按查询顺序取第一个能产出命令的信封。

    **不合并**：多个 SHOW_PATH 会互相覆盖，前端只会执行最后一条。
    取第一个（通常是最开始的 call-chain）最稳定。
    """
    for env in envelopes:
        if not env.ok:
            continue
        commands = ui_commands_for(env, ctx)
        if commands:
            return commands
    return []


def _merge_graph(envelopes: list[ToolEnvelope]) -> GraphPatch | None:
    """多步之后把各轮的子图并成一张，去重与截断沿用 `cap_patch`。"""
    nodes, edges, gaps = [], [], []
    seen_edges: set[tuple[str, str, str]] = set()
    seen_gaps: set[tuple[str, str]] = set()
    truncated = False

    for env in envelopes:
        patch = build_graph_patch(env)
        if patch is None:
            continue
        nodes.extend(patch.nodes)
        truncated = truncated or patch.truncated
        for gap in patch.gaps:
            key = (gap.at, gap.reason.value)
            if key not in seen_gaps:
                seen_gaps.add(key)
                gaps.append(gap)
        for edge in patch.edges:
            key = (edge.from_, edge.to, edge.rel.value)
            if key not in seen_edges:
                seen_edges.add(key)
                edges.append(edge)

    if not nodes and not edges and not gaps:
        return None
    return cap_patch(GraphPatch(
        nodes=nodes, edges=edges, gaps=gaps, truncated=truncated,
    ))


def _canvas_uids(ctx: AgentContext) -> set[str]:
    """屏幕上确实存在的 uid。

    给 `filter_ui_commands` 一个正确的权威来源：`FOCUS_NODE` 指向的可能是
    用户上一轮点过的类，而本轮没查它，evidence 里当然没有。
    这不是放松校验 —— 这些 uid 来自**上一轮真实 tool 结果**存下来的状态。
    """
    uids = set(ctx.focus_stack)
    if ctx.focus is not None:
        uids.add(ctx.focus.uid)
    return uids


# ==================== 预算 ====================


def _exhausted(ctx: AgentContext) -> bool:
    budget = ctx.budget
    return (
        budget.steps_used >= budget.steps_limit
        or budget.llm_calls_this_turn >= budget.llm_calls_limit
        or budget.tool_calls_this_turn >= budget.tool_calls_limit
    )


# ==================== 小工具 ====================


def _error_content(reason: str, hint: str, *, field: str | None = None) -> str:
    """失败回填成模型能读的 JSON —— 和 `ToolError.render()` 同一个形状。"""
    payload: dict[str, Any] = {"ok": False, "reason": reason, "hint": hint}
    if field is not None:
        payload["field"] = field
    return json.dumps(payload, ensure_ascii=False)


def _graph_rev(envelopes: list[ToolEnvelope]) -> int:
    return max((env.graph_rev for env in envelopes), default=0)


def _ms(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)
