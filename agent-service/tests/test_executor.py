"""工具执行入口（R6 第一阶段）—— 参数校验、起点检查、执行体调用。

六选一删除后，`execute_tool` 是唯一的调用协议；这些用例钉住
「错在打 Java 之前被拦住」和「归一化后的参数真的传下去了」。
"""

import pytest

from app.models.tool import ChainDirection
from app.tools import registry
from app.tools.errors import ErrorReason, ToolError
from app.tools.executor import execute_tool
from app.tools.java_client import ToolTransportError
from fakes import (
    ORDER_CONTROLLER,
    FakeJava,
    ok_capabilities,
    ok_capability_detail,
    ok_chain,
    ok_domain_detail,
    ok_domains,
    ok_overview,
)

OWNER = ORDER_CONTROLLER


def ctx(*known: str) -> registry.ToolContext:
    return registry.ToolContext(
        project_id=1, known_uids=frozenset(known) if known else None
    )


async def test_unknown_tool_fails_before_java():
    java = FakeJava(ok_overview())
    with pytest.raises(ToolError) as ei:
        await execute_tool("nope", java, ctx())
    assert ei.value.reason == ErrorReason.UNKNOWN_TOOL
    assert java.call_count == 0


async def test_unknown_start_fails_before_java():
    """起点不在本轮已见实体里 —— 告诉模型有哪些可选，而不是打一次 Java 再失败。"""
    java = FakeJava(ok_chain())
    with pytest.raises(ToolError) as ei:
        await execute_tool("call-chain", java, ctx(), {"uid": OWNER})
    assert ei.value.reason == ErrorReason.INVALID_ARGUMENTS
    assert java.call_count == 0


async def test_invalid_arguments_fail_before_java():
    java = FakeJava(ok_chain())
    with pytest.raises(ToolError) as ei:
        await execute_tool(
            "call-chain", java, ctx(OWNER), {"uid": OWNER, "direction": "BOTH"}
        )
    assert ei.value.reason == ErrorReason.INVALID_ARGUMENTS
    assert ei.value.field == "direction"
    assert java.call_count == 0


async def test_executes_with_normalized_defaults():
    java = FakeJava(ok_overview())
    envelope = await execute_tool(
        "overview", java, registry.ToolContext(project_id=1)
    )
    assert envelope.ok
    assert java.calls == [("overview", 1, None)]


async def test_executes_with_enum_conversion():
    java = FakeJava(ok_chain())
    await execute_tool(
        "call-chain", java, ctx(OWNER), {"uid": OWNER, "direction": "up"}
    )
    assert java.kwargs[0]["direction"] is ChainDirection.UP
    assert java.kwargs[0]["max_depth"] == 2


async def test_transport_error_propagates():
    """传输错误交给循环变成 tool 消息 —— 执行入口不吞。"""
    java = FakeJava(ok_chain(), raises=ToolTransportError("down"))
    with pytest.raises(ToolTransportError):
        await execute_tool("call-chain", java, ctx(OWNER), {"uid": OWNER})


# ── R9：领域/能力四工具 ────────────────────────────────────────────────────


async def test_list_domains_executes_without_anchor():
    """领域列表不是类级工具：没有 known_uids 也应能直接执行。"""
    java = FakeJava(domains_envelope=ok_domains())
    envelope = await execute_tool("list-domains", java, ctx())
    assert envelope.ok
    assert java.calls == [("list-domains", 1, None)]


async def test_get_domain_passes_area_uid():
    java = FakeJava(domain_detail_envelope=ok_domain_detail())
    await execute_tool("get-domain", java, ctx(), {"areaUid": "order"})
    assert java.calls == [("get-domain", 1, "order")]


async def test_get_capability_passes_capability_uid_untouched():
    """能力 uid 是不透明的：空格和 # 必须原样到达 Java，不能收敛/切分。"""
    capability_uid = "SCHEDULED a.Job#run()"
    java = FakeJava(capability_detail_envelope=ok_capability_detail())
    await execute_tool(
        "get-capability", java, ctx(), {"capabilityUid": capability_uid}
    )
    assert java.calls == [("get-capability", 1, capability_uid)]


async def test_get_domain_missing_area_uid_fails_before_java():
    java = FakeJava(domain_detail_envelope=ok_domain_detail())
    with pytest.raises(ToolError) as ei:
        await execute_tool("get-domain", java, ctx())
    assert ei.value.reason == ErrorReason.INVALID_ARGUMENTS
    assert ei.value.field == "areaUid"
    assert java.call_count == 0


async def test_list_capabilities_defaults_limit():
    java = FakeJava(capabilities_envelope=ok_capabilities())
    await execute_tool("list-capabilities", java, ctx())
    assert java.calls == [("list-capabilities", 1, None)]
    assert java.kwargs[0]["limit"] == 40
