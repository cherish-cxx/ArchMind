"""工具的统一执行入口（R6 第一阶段）。

一次工具调用只走这里：

    normalize_args -> 起点检查 -> ToolSpec.execute -> ToolEnvelope

它不认识 LLM —— 只认识工具名和已声明的参数。派发已经归模型，
执行层只负责「这次调用协议上是否成立」。

失败策略：

- 参数/起点错误抛 `ToolError`（结构化，可被循环回喂）；
- 传输或响应契约错误原样向上抛，交给调用方决定重试或降级；
- `InternalAuthError` 原样向上抛 —— 配置错误必须炸。
"""

from dataclasses import dataclass

from app.models.tool import ToolEnvelope
from app.tools.args import normalize_args
from app.tools.errors import ToolError
from app.tools.java_client import JavaClient
from app.tools.registry import TOOLS, ToolContext, ToolSpec, owner_of


@dataclass(frozen=True)
class PreparedTool:
    """校验后的派发输入。保留显式参数名，区分默认行数和主动指定的行数。"""

    spec: ToolSpec
    ctx: ToolContext
    args: dict[str, object]
    explicit_fields: frozenset[str]


def prepare_tool(
    name: str,
    ctx: ToolContext,
    raw_args: dict[str, object] | None = None,
) -> PreparedTool:
    """只准备，不外发。查缓存前也必须通过当前锚点校验。"""
    spec = TOOLS.get(name)
    if spec is None:
        raise ToolError.unknown_tool(name, sorted(TOOLS))

    normalized = normalize_args(name, raw_args)
    _check_anchor(spec, ctx, normalized.args)
    return PreparedTool(spec, ctx, normalized.args, frozenset(raw_args or ()))


async def execute_prepared(prepared: PreparedTool, java: JavaClient) -> ToolEnvelope:
    """只发一次，重试与预算归上层执行策略管理。"""
    return await prepared.spec.execute(java, prepared.ctx, prepared.args)


async def execute_tool(
    name: str,
    java: JavaClient,
    ctx: ToolContext,
    raw_args: dict[str, object] | None = None,
) -> ToolEnvelope:
    """保留无需轮内策略的调用入口，例如源码引用的花名册校验。"""
    return await execute_prepared(prepare_tool(name, ctx, raw_args), java)


def _check_anchor(spec: ToolSpec, ctx: ToolContext, args: dict[str, object]) -> None:
    """起点不满足时抛出 —— 错误信息要能让模型自己改对。

    参数里的 uid 必须在本轮已见过的实体里，否则告诉它有哪些可选。
    """
    if not spec.needs_anchor:
        return

    known = ctx.known_uids or frozenset()
    uid = args.get("uid")
    if isinstance(uid, str) and uid in known:
        return
    method_uid = args.get("methodUid")
    if isinstance(method_uid, str) and (
        method_uid in known or owner_of(method_uid) in known
    ):
        return

    given = uid if isinstance(uid, str) else method_uid
    sample = sorted(known)[:5]
    hint = (
        f"{given} 不在本轮已见过的实体里；先用 classes 或 call-chain 找到它，"
        f"或从这些已知起点里选：{sample}"
        if sample
        else f"{spec.name} 需要一个起点，但本轮还没查到任何实体；先调 classes 或 overview"
    )
    raise ToolError.invalid_arguments(field="uid", hint=hint)
