"""测试替身（fake）。

**为什么需要它们**：P3 的判定/循环链路一碰就是 LLM + Java 两个外部依赖，
两个都不是确定性的 —— LLM 每次措辞不同，Java 要联网。拿它们做断言，
测出来的就是「今天这两个恰好在」而不是「我们的逻辑对」。

替身让链路变得**可预测**：给定输入，输出完全固定。所以 P3 的分支逻辑
（低置信回澄清、NAVIGATE 不花第二次 LLM、预算耗尽即停）都能被钉死。

命名用 fake 不用 mock：这些是**有真实行为的手写替身**，不是「记录调用参数」的桩。
"""

from typing import Any

from app.core.llm import LLMResult
from app.models.context import AgentContext
from app.models.retrieval import Candidate, Retrieval
from app.models.tool import CallChain, ClassNode, NodeKind, ToolEnvelope


class FakeLLM:
    """按剧本吐回复的 LLM。

    用法：
        llm = FakeLLM(['{"intent": "EXPLORE_FLOW", "confidence": 0.9}'])
        await classify_intent(ctx, "订单流程是什么", llm)
        assert llm.call_count == 1

    剧本的元素可以是**字符串**（正常返回）、**异常实例**（这一次调用抛它）
    或 **`LLMResult`**（原样返回，用来排 tool_calls）—— 后者用来测降级：
    比如
        FakeLLM([LLMTransportError("超时"), '{"message": "..."}'])
    表示「第一次调用挂了、第二次正常」，一轮里两层降级都能覆盖到。

    `replies` 用完之后再调会**直接抛 AssertionError**，而不是循环使用或返回空。
    这是刻意的：`call_count` 是好几条测试的核心断言（比如「NAVIGATE 不该调 LLM #2」），
    剧本耗尽却静默继续，会把「多调了一次」这个 bug 伪装成正常。
    """

    def __init__(self, replies: list[str | Exception | LLMResult]) -> None:
        self._replies = list(replies)
        self.calls: list[dict[str, object]] = []

    @property
    def call_count(self) -> int:
        return len(self.calls)

    async def complete(
        self,
        messages: list[dict[str, Any]],
        *,
        json_mode: bool = False,
        temperature: float = 0.0,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
    ) -> LLMResult:
        self.calls.append({
            # 记录调用当时的消息，避免后续原地 append 改写已经发过的请求。
            "messages": list(messages),
            "json_mode": json_mode,
            "temperature": temperature,
            "tools": tools,
            "tool_choice": tool_choice,
        })

        if not self._replies:
            raise AssertionError(
                f"FakeLLM 的剧本用完了，但又被调了第 {len(self.calls)} 次 —— 多半是多调了一次 LLM"
            )
        item = self._replies.pop(0)
        if isinstance(item, Exception):
            raise item
        if isinstance(item, LLMResult):
            return item
        return LLMResult(content=item, tokens_in=11, tokens_out=22)


class FakeJava:
    """记录调用并返回固定信封的 JavaClient 替身。

    只实现被 registry 用到的 5 个方法。**没有 `_post`、没有 httpx** ——
    它是靠鸭子类型顶替真 client 的，一旦哪天 registry 开始调别的方法，它会立刻
    `AttributeError` 炸出来。这正是想要的效果：接口变了，测试当场就红。
    """

    def __init__(
        self,
        envelope: ToolEnvelope | None = None,
        *,
        raises: Exception | None = None,
        method_body_envelope: ToolEnvelope | None = None,
        brief_envelope: ToolEnvelope | None = None,
        domains_envelope: ToolEnvelope | None = None,
        domain_detail_envelope: ToolEnvelope | None = None,
        capabilities_envelope: ToolEnvelope | None = None,
        capability_detail_envelope: ToolEnvelope | None = None,
    ) -> None:
        self._envelope = envelope if envelope is not None else ok_overview()
        self._raises = raises
        #: method-body 单独的信封。锁定方法时一轮会打两次 Java（主工具 + 方法源码），
        #: 用一个信封冒充两个工具，会让「代码真的进了 prompt」这条断言测不出来。
        self._method_body_envelope = method_body_envelope
        #: brief 单独的信封：data 是 BriefResponse，和 overview 的信封不可互换。
        self._brief_envelope = (
            brief_envelope if brief_envelope is not None else ok_brief()
        )
        #: R9 领域/能力四个工具各自独立的信封 —— data 类型互不兼容。
        self._domains_envelope = domains_envelope
        self._domain_detail_envelope = domain_detail_envelope
        self._capabilities_envelope = capabilities_envelope
        self._capability_detail_envelope = capability_detail_envelope
        self.calls: list[tuple[str, int, str | None]] = []
        #: 每次调用的关键字参数。用来验「slots 的 direction/depth 真的传下去了」——
        #: 这正是 P2 契约测试里「参数静默降级」那个坑的翻版，值得在 P3 也盯一次。
        self.kwargs: list[dict[str, object]] = []

    @property
    def call_count(self) -> int:
        return len(self.calls)

    async def _record(
        self, name: str, project_id: int, uid: str | None = None,
        *, env: ToolEnvelope | None = None, **kw: object
    ) -> ToolEnvelope:
        self.calls.append((name, project_id, uid))
        self.kwargs.append(kw)
        if self._raises is not None:
            raise self._raises
        return env if env is not None else self._envelope

    async def overview(self, project_id: int) -> ToolEnvelope:
        return await self._record("overview", project_id)

    async def classes(self, project_id: int, limit: int = 40) -> ToolEnvelope:
        return await self._record("classes", project_id, limit=limit)

    async def class_relations(self, project_id: int, uid: str, **kw) -> ToolEnvelope:
        return await self._record("class-relations", project_id, uid, **kw)

    async def call_chain(self, project_id: int, uid: str, **kw) -> ToolEnvelope:
        return await self._record("call-chain", project_id, uid, **kw)

    async def method_body(self, project_id: int, uid: str | None = None, **kw) -> ToolEnvelope:
        return await self._record("method-body", project_id, uid,
                                  env=self._method_body_envelope, **kw)

    async def project_brief(
        self, project_id: int, target: str = "claude"
    ) -> ToolEnvelope:
        return await self._record("project-brief", project_id, env=self._brief_envelope,
                                  target=target)

    # ── R9：领域/能力四个工具 ─────────────────────────────────────────────

    async def list_domains(self, project_id: int) -> ToolEnvelope:
        return await self._record(
            "list-domains", project_id, env=self._domains_envelope
        )

    async def get_domain(self, project_id: int, area_uid: str) -> ToolEnvelope:
        return await self._record(
            "get-domain", project_id, area_uid, env=self._domain_detail_envelope
        )

    async def list_capabilities(
        self, project_id: int, area_uid: str | None = None, limit: int = 40
    ) -> ToolEnvelope:
        return await self._record(
            "list-capabilities", project_id, area_uid,
            env=self._capabilities_envelope, limit=limit,
        )

    async def get_capability(
        self, project_id: int, capability_uid: str
    ) -> ToolEnvelope:
        return await self._record(
            "get-capability", project_id, capability_uid,
            env=self._capability_detail_envelope,
        )


# ==================== 信封构造 ====================

ORDER_CONTROLLER = "com.hmall.trade.controller.OrderController"
ORDER_SERVICE = "com.hmall.trade.service.impl.OrderServiceImpl"


def ok_overview() -> ToolEnvelope:
    from app.models.tool import ProjectOverview

    return ToolEnvelope(
        ok=True,
        data=ProjectOverview(project_type="微服务", summary="电商交易系统"),
        evidence=[],
        truncated=False,
        graph_rev=1,
    )


def ok_brief(filename: str = "CLAUDE.md", graph_rev: int = 1) -> ToolEnvelope:
    """项目说明信封。内容里的 projectId 是 agent 复用的关键线索。"""
    from app.models.tool import BriefResponse

    return ToolEnvelope(
        ok=True,
        data=BriefResponse(
            filename=filename,
            content=f"# {filename}\nprojectId: 1\ngraphRev={graph_rev}",
            graph_rev=graph_rev,
        ),
        evidence=[],
        truncated=False,
        graph_rev=graph_rev,
    )


def ok_chain() -> ToolEnvelope:
    """一条最小但形状完整的调用链：起点 + 一个下游 + 一个跨服务断点。

    带一条 Evidence —— 否则 citations 会全被 guard 丢掉，测不出「有出处」这条。
    """
    from app.models.tool import (
        ChainEdge, ChainNode, Evidence, EvidenceKind, Gap, GapReason, RelationType,
    )

    start = ClassNode(
        qualified_name=ORDER_CONTROLLER, simple_name="OrderController",
        package_name="com.hmall.trade.controller", kind=NodeKind.CLASS,
    )
    downstream = ChainNode(uid=ORDER_SERVICE, depth=1, via_fanout=False, edge_count=1,
                           module="trade")
    return ToolEnvelope(
        ok=True,
        data=CallChain(
            start=start,
            nodes=[downstream],
            edges=[ChainEdge(from_=ORDER_CONTROLLER, to=ORDER_SERVICE,
                             rel=RelationType.CALLS, call_count=1, via_fanout=False)],
            gaps=[Gap(at=ORDER_SERVICE, reason=GapReason.REMOTE_SERVICE)],
            truncated=False,
        ),
        evidence=[Evidence(kind=EvidenceKind.EDGE, from_=ORDER_CONTROLLER,
                           to=ORDER_SERVICE, rel=RelationType.CALLS, count=1)],
        truncated=False,
        graph_rev=1,
    )


def ok_classes() -> ToolEnvelope:
    """类清单信封：**没有 evidence** —— 多步循环必须能从 data 里捞出 uid，
    否则「先列清单、再查清单里的类」这条路永远走不通。"""
    from app.models.tool import ClassNode, NodeKind

    def node(uid: str, package: str, simple: str) -> ClassNode:
        return ClassNode(qualified_name=uid, simple_name=simple,
                         package_name=package, kind=NodeKind.CLASS)

    return ToolEnvelope(
        ok=True,
        data=[
            node(ORDER_CONTROLLER, "com.hmall.trade.controller", "OrderController"),
            node(ORDER_SERVICE, "com.hmall.trade.service.impl", "OrderServiceImpl"),
        ],
        evidence=[],
        truncated=False,
        graph_rev=1,
    )


def classes_with(*uids: str) -> ToolEnvelope:
    """任意类清单。用来验「源码提到的类能不能靠项目花名册落实」。"""
    from app.models.tool import ClassNode, NodeKind

    return ToolEnvelope(
        ok=True,
        data=[
            ClassNode(qualified_name=uid, simple_name=uid.rsplit(".", 1)[-1],
                      package_name=uid.rsplit(".", 1)[0], kind=NodeKind.CLASS)
            for uid in uids
        ],
        evidence=[],
        truncated=False,
        graph_rev=1,
    )


def failed(note: str = "类不存在") -> ToolEnvelope:
    return ToolEnvelope(ok=False, data=None, evidence=[], truncated=False, note=note, graph_rev=1)


#: 锁定方法用的固定 uid —— method_uid 的格式是 `owner#signature`
LOCKED_METHOD = f"{ORDER_SERVICE}#cleanToken(String)"
LOCKED_CODE = "public void cleanToken(String token) { tokenCache.remove(token); }"


def ok_domains() -> ToolEnvelope:
    """领域列表信封：领域 uid 只用于导航，所以没有 evidence。"""
    from app.models.domain import DomainSummary

    return ToolEnvelope(
        ok=True,
        data=[
            DomainSummary(
                area_uid="order", name="订单", kind="business",
                description="订单域", class_count=12, capability_count=3,
            ),
            DomainSummary(
                area_uid="infrastructure", name="基础设施", kind="infrastructure",
                description="公共设施", class_count=40, capability_count=0,
            ),
        ],
        evidence=[],
        truncated=False,
        graph_rev=1,
    )


def ok_domain_detail() -> ToolEnvelope:
    """领域详情信封：一个能力 + 一条跨领域调用。"""
    from app.models.domain import AreaCall, CapabilitySummary, DomainDetail, DomainSummary

    area = DomainSummary(
        area_uid="order", name="订单", kind="business",
        description="订单域", class_count=12, capability_count=1,
    )
    cap = CapabilitySummary(
        capability_uid="POST /orders", name="POST /orders", description="下单",
        area_uid="order", area_name="订单", entry_uid=f"{ORDER_CONTROLLER}#create()",
        entry_class_uid=ORDER_CONTROLLER, entry_kind="HTTP", member_count=2,
    )
    return ToolEnvelope(
        ok=True,
        data=DomainDetail(
            area=area,
            capabilities=[cap],
            area_calls=[AreaCall(
                to_area_uid="pay", to_area_name="支付", count=2,
                from_class_uids=[ORDER_SERVICE],
            )],
        ),
        evidence=[],
        truncated=False,
        graph_rev=1,
    )


def ok_capabilities() -> ToolEnvelope:
    """能力平铺清单信封。"""
    from app.models.domain import CapabilitySummary

    return ToolEnvelope(
        ok=True,
        data=[CapabilitySummary(
            capability_uid="POST /orders", name="POST /orders", description="下单",
            area_uid="order", area_name="订单",
            entry_uid=f"{ORDER_CONTROLLER}#create()", entry_class_uid=ORDER_CONTROLLER,
            entry_kind="HTTP", member_count=2,
        )],
        evidence=[],
        truncated=False,
        graph_rev=1,
    )


def ok_capability_detail() -> ToolEnvelope:
    """能力详情信封：入口类 + 成员边。"""
    from app.models.capability import CapabilityMember
    from app.models.domain import (
        CapabilityDetail,
        CapabilityEdge,
        CapabilitySummary,
    )

    cap = CapabilitySummary(
        capability_uid="SCHEDULED a.Job#run()", name="SCHEDULED a.Job#run()",
        description="定时任务", area_uid="order", area_name="订单",
        entry_uid="a.Job#run()", entry_class_uid="a.Job",
        entry_kind="SCHEDULED", member_count=2,
    )
    return ToolEnvelope(
        ok=True,
        data=CapabilityDetail(
            capability=cap,
            members=[
                CapabilityMember(uid="a.Job", name="Job", role="entry", depth=0),
                CapabilityMember(uid="a.Service", name="Service",
                                 role="business", depth=1),
            ],
            edges=[CapabilityEdge(from_uid="a.Job", to_uid="a.Service")],
            area_calls=[],
        ),
        evidence=[],
        truncated=False,
        graph_rev=1,
    )


def ok_method_body(code: str = LOCKED_CODE) -> ToolEnvelope:
    """一段最小的 method-body 信封。

    带一条 METHOD evidence —— 讲解的 citedUids 只能用 evidence 里的 uid，
    没有它，测试就分不清「代码进了 prompt」和「代码被 guard 丢掉了」。
    """
    from app.models.tool import Evidence, EvidenceKind, MethodBody, MethodCode

    return ToolEnvelope(
        ok=True,
        data=MethodBody(
            methods=[MethodCode(
                uid=LOCKED_METHOD, start_line=42, end_line=44,
                signature="cleanToken(String)", owner=ORDER_SERVICE, code=code,
            )],
            truncated=False,
        ),
        evidence=[Evidence(kind=EvidenceKind.METHOD, from_=LOCKED_METHOD)],
        truncated=False,
        graph_rev=1,
    )


class FakeContextStore:
    """内存版 `ConversationStore`（R5）。

    **为什么需要它**：`test_contract.py` / `test_viewport.py` 走的是真 app
    （`TestClient(app)` 会跑 lifespan，于是建真的 Redis + MySQL 连接）。
    测试的红只应该代表「逻辑漂移了」，不该因为本机没起 MySQL 就红 ——
    和 conftest 里「Java 不可达就 skip」是同一条铁律。

    语义必须和真门面对齐：
      - `load` 取不到就返回新建的，不返回 None
      - `load_or_none` 不存在返回 None，不创建
      - `commit_turn` 成功返回 True；替身里永远成功
    """

    def __init__(self) -> None:
        self._data: dict[tuple[int, str], AgentContext] = {}
        self._turns: dict[tuple[int, str], int] = {}

    async def load(self, user_id: int, project_id: int,
                   conversation_id: str) -> AgentContext:
        key = (project_id, conversation_id)
        if key not in self._data:
            self._data[key] = AgentContext(conversation_id=conversation_id, project_id=project_id)
        return self._data[key]

    async def load_or_none(self, user_id: int, project_id: int,
                           conversation_id: str) -> AgentContext | None:
        """语义必须和真 store 一致：**不存在返回 None，不创建**（P4.2 决策 A）。"""
        return self._data.get((project_id, conversation_id))

    async def save(self, ctx: AgentContext) -> None:
        self._data[(ctx.project_id, ctx.conversation_id)] = ctx

    async def commit_turn(self, ctx: AgentContext, user_id: int,
                          project_id: int) -> bool:
        key = (project_id, ctx.conversation_id)
        self._turns[key] = self._turns.get(key, 0) + 1
        ctx.budget.turns = self._turns[key]
        ctx.prune_window(40, 48000)
        self._data[key] = ctx
        return True

    async def evict_project(self, project_id: int) -> int:
        doomed = [k for k in self._data if k[0] == project_id]
        for k in doomed:
            del self._data[k]
        return len(doomed)

    # ── 同步辅助：给测试用 ────────────────────────────────────────────────
    # 真 store 的方法是 async，但测试函数大多是同步的，await 不了。
    # 这两个只在替身上有，真 store 不需要（生产代码永远 async 上下文）。

    def seed(self, project_id: int, conversation_id: str, **kwargs) -> AgentContext:
        """塞一个**已存在**的会话。

        测试 viewport 上报前必须先有会话 —— 因为那条路由**不会**自己创建（决策 A）。
        """
        ctx = AgentContext(conversation_id=conversation_id, project_id=project_id, **kwargs)
        self._data[(project_id, conversation_id)] = ctx
        return ctx

    def peek(self, project_id: int, conversation_id: str) -> AgentContext | None:
        """同步读，用来断言「写进去了没」/「有没有被偷偷创建」。"""
        return self._data.get((project_id, conversation_id))


class FakeMemory:
    """记忆服务替身：召回固定命中、记录写入。

    真的 `MemoryService` 在 `memory_enabled=False` 时自己 no-op，
    所以替身只在显式传进 `run_agent_turn` 时生效 —— 测试不依赖那个开关。
    """

    def __init__(self, hits: list | None = None) -> None:
        self.hits = list(hits or [])
        self.enabled = True
        self.recall_calls: list[tuple[int, int, str]] = []
        self.remembered: list = []
        self.profile = ""
        self.used = []

    async def profile_context(self, user_id, project_id):
        return self.profile

    async def mark_used(self, ids):
        self.used.extend(ids)

    async def recall(self, user_id: int, project_id: int, query: str, *, k=None, graph_rev=None) -> list:
        self.recall_calls.append((user_id, project_id, query))
        return list(self.hits)

    async def remember(self, user_id: int, project_id: int, draft) -> tuple[None, str]:
        self.remembered.append(draft)
        return (None, "inserted")


class FakeRetriever:
    """检索替身。

    默认**返回空候选、原因是 absent** —— 等价于"这个项目没索引过"，
    于是主链路的行为和 R4 之前一模一样。这正是绝大多数测试想要的前提：
    它们验的是意图/工具/讲解，不是检索。

    要用到候选的测试传 `candidates=[...]`，并让 `skipped=None` 表示"真的查了"。
    """

    def __init__(
        self,
        candidates: list[Candidate] | None = None,
        *,
        skipped: str | None = "absent",
        partial: str | None = None,
    ) -> None:
        self._result = Retrieval(
            candidates=list(candidates or []),
            attempted=skipped is None,
            reason=skipped,
            partial=partial,
        )
        self.calls: list[tuple[int, str]] = []

    async def search(self, project_id: int, query: str, k: int | None = None) -> Retrieval:
        self.calls.append((project_id, query))
        return self._result


def candidate(
    uid: str, simple: str | None = None, *, kind: str = "CLASS",
    desc: str | None = None, score: float = 0.03,
    methods: tuple[str, ...] = (),
) -> Candidate:
    """构造候选的小工具。默认从 uid 切出简单名与包名。"""
    head = uid.partition("#")[0]
    return Candidate(
        uid=uid,
        simple_name=simple or head.rsplit(".", 1)[-1],
        package_name=head.rsplit(".", 1)[0],
        kind=kind,
        description=desc,
        rev=1,
        score=score,
        methods=methods,
    )
