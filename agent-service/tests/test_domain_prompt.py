"""领域/能力问答的提示词与结果渲染（R9 Task 5）。

全部用 Task 3 的契约模型在本地构造，不依赖网络与 Java。
"""

from app.core.agent_loop import _seed_known
from app.core.prompt import (
    _render_capability_detail,
    _render_domain_detail,
    _render_domains,
    agent_system,
)
from app.models.capability import CapabilityMember
from app.models.context import AgentContext
from app.models.domain import (
    AreaCall,
    CapabilityDetail,
    CapabilityEdge,
    CapabilitySummary,
    DomainDetail,
    DomainSummary,
)
from app.models.retrieval import CapabilityCandidate, Retrieval


def _cap(**overrides) -> CapabilitySummary:
    fields = {
        "capability_uid": "POST /orders",
        "name": "POST /orders",
        "description": "下单入口",
        "area_uid": "order",
        "area_name": "订单",
        "entry_uid": "o.OrderController#create()",
        "entry_class_uid": "o.OrderController",
        "entry_kind": "HTTP",
        "member_count": 2,
    }
    fields.update(overrides)
    return CapabilitySummary(**fields)


def test_render_domains_lists_capability_counts():
    text = _render_domains([
        DomainSummary(
            area_uid="order",
            name="订单",
            description="订单域",
            class_count=12,
            capability_count=3,
        )
    ])
    assert "订单" in text
    assert "3 个能力" in text
    assert "order" in text


def test_render_domain_detail_includes_capabilities_and_area_calls():
    detail = DomainDetail(
        area=DomainSummary(
            area_uid="order",
            name="订单",
            description="订单域",
            class_count=12,
            capability_count=1,
        ),
        capabilities=[_cap()],
        area_calls=[
            AreaCall(
                to_area_uid="pay",
                to_area_name="支付",
                count=2,
                from_class_uids=["o.OrderService"],
            )
        ],
    )
    text = _render_domain_detail(detail)
    assert "POST /orders" in text
    assert "跨领域调用" in text


def test_render_capability_detail_includes_members_and_edges():
    detail = CapabilityDetail(
        capability=_cap(
            capability_uid="POST /orders",
            entry_uid="o.C#create()",
            entry_class_uid="o.C",
        ),
        members=[
            CapabilityMember(uid="o.C", name="C", role="entry", depth=0),
            CapabilityMember(uid="o.S", name="S", role="business", depth=1),
        ],
        edges=[CapabilityEdge(from_uid="o.C", to_uid="o.S")],
    )
    text = _render_capability_detail(detail)
    assert "o.C" in text
    assert "o.S" in text
    assert "o.C → o.S" in text


def test_system_prompt_points_to_domain_tools():
    prompt = agent_system(AgentContext(conversation_id="c", project_id=1))
    assert "list-domains" in prompt
    assert "capabilityUid" in prompt


def test_seed_known_includes_capability_entry_class():
    ctx = AgentContext(conversation_id="c", project_id=1)
    retrieval = Retrieval(
        capabilities=[
            CapabilityCandidate(
                uid="POST /orders",
                name="POST /orders",
                description=None,
                area_uid="order",
                area_name="订单",
                entry_uid="o.C#create()",
                entry_kind="HTTP",
                member_count=1,
                rev=1,
                score=0.1,
            )
        ]
    )
    known = _seed_known(ctx, retrieval)
    assert "o.C" in known
