"""领域/能力契约 —— `/internal/tools/domains|domain|capabilities|capability` 的 Python 侧形状。

字段与 Java `DomainSummaryDto` / `CapabilitySummaryDto` / `DomainDetailDto` /
`CapabilityDetailDto` / `AreaCallDto` / `EdgeDto` 一一对应。

两个容易踩的点：
  - `areaUid` 是**领域 uid**、`capabilityUid` 是**能力 uid**，都不是类 uid；
    不能拿它们去做类级查询，也不能写进引用。
  - 能力 uid 是不透明字符串，可能含空格、`/`、`#`；这里只读不拆。
  - Java 没配 Jackson 的 NON_NULL，可为空的字段会发成显式 `null`，
    所以类型必须带 `| None`（默认值 `= None` 救不了显式 null）。
"""

from app.models.base import CamelModel
from app.models.capability import CapabilityMember


class DomainSummary(CamelModel):
    """领域摘要：uid/名称/类型/描述/类数/能力数。`area_uid` 不是类 uid。"""

    area_uid: str
    name: str
    kind: str | None = None
    description: str | None = None
    class_count: int
    capability_count: int


class CapabilitySummary(CamelModel):
    """能力摘要：能力 uid、入口方法/入口类、入口类型、成员数。"""

    capability_uid: str
    name: str
    description: str | None = None
    area_uid: str
    area_name: str
    entry_uid: str | None = None
    entry_class_uid: str | None = None
    entry_kind: str | None = None
    member_count: int = 0


class CapabilityEdge(CamelModel):
    """能力内部的类级调用边（对应 Java `EdgeDto.fromUid/toUid`）。"""

    from_uid: str
    to_uid: str


class AreaCall(CamelModel):
    """跨领域调用：本领域能力停在目标领域的次数与来源类。"""

    to_area_uid: str
    to_area_name: str
    count: int
    from_class_uids: list[str] = []


class DomainDetail(CamelModel):
    """领域详情：摘要 + 能力清单 + 跨领域调用（无能力的领域也会返回）。"""

    area: DomainSummary
    capabilities: list[CapabilitySummary] = []
    area_calls: list[AreaCall] = []


class CapabilityDetail(CamelModel):
    """能力详情：摘要 + 成员类 + 成员边 + 跨领域调用。"""

    capability: CapabilitySummary
    members: list[CapabilityMember] = []
    edges: list[CapabilityEdge] = []
    area_calls: list[AreaCall] = []
