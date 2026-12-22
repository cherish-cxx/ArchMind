"""Java `/internal/tools/*` 的客户端 —— Python 侧**唯一会讲 HTTP 的地方**。

边界只此一处：这之上全是 Python 对象和 snake_case，这之下全是 camelCase 的 JSON。

三条硬约束（**违反任何一条都静默失效，不报错**）：
  ① `args` 的 key 必须 camelCase —— Java 用 `strArg`/`intArg` 取值，找不到就吃默认值；
     Python 这边顺手写 `method_uid` 会得到 HTTP 200 + 参数被忽略。
  ② 数字必须是 JSON number —— `intArg` 判的是 `raw instanceof Number`，
     发 `"maxDepth": "2"` 同样落回默认值。
  ③ 超时必须显式设 —— 级联超时 C1 的第一道闸，不依赖 Java 侧默认值。

关于预算：设计文档写「maxNodes 硬上限 40」是**错的**。40 是控制器的默认值，
真正的硬上限在 `CallChainServiceImpl.MAX_NODES_HARD = 200`。
也就是说 **Java 不会替 Agent 拦到 40** —— 想让预算生效，只能这边显式传。
"""

import logging
import socket
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, TypeVar

import httpx
from pydantic import ValidationError

from app.config import INTERNAL_TOKEN_HEADER, settings
from app.models.capability import CapabilityCardPage
from app.models.domain import (
    CapabilityDetail,
    CapabilitySummary,
    DomainDetail,
    DomainSummary,
)
from app.models.tool import (
    BriefResponse,
    CallChain,
    ChainDirection,
    ClassCardPage,
    ClassNode,
    ClassPage,
    ClassRelations,
    DescribeStatus,
    MethodBody,
    ProjectOverview,
    RelationDirection,
    ToolEnvelope,
)

logger = logging.getLogger(__name__)

# ── 常量：与 Java `InternalToolController` 的默认值对齐 ──────────────────────
# 这些是 **Agent 自己的预算**，不是 Java 的硬上限。必须显式传下去才生效。
DEFAULT_LIMIT = 40          # classes / class-relations 的单次返回上限
DEFAULT_CHAIN_DEPTH = 2     # 往下 2 层：正好覆盖「接口 → 实现 → 它调了谁」
DEFAULT_MAX_NODES = 40      # 调用链单次节点预算
DEFAULT_MAX_METHODS = 3
DEFAULT_MAX_LINES = 120
#: 索引分页：Java 侧硬上限 200，和它对齐
DEFAULT_PAGE_SIZE = 200
#: 方法级锁定（methodUid）只切 1 个方法，行数放宽到 Java 侧硬上限 300 ——
#: 120 行很容易把带事务的长方法切成半截。
DEFAULT_METHOD_MAX_LINES = 300

# 工具级超时（设计 §8）
TOOL_TIMEOUT_SECONDS = 8.0

_PREFIX = "/internal/tools"
_PATH_OVERVIEW = f"{_PREFIX}/overview"
_PATH_CLASSES = f"{_PREFIX}/classes"
_PATH_CLASS_RELATIONS = f"{_PREFIX}/class-relations"
_PATH_CALL_CHAIN = f"{_PREFIX}/call-chain"
_PATH_METHOD_BODY = f"{_PREFIX}/method-body"
_PATH_CLASSES_PAGE = f"{_PREFIX}/classes/page"
_PATH_CLASSES_CARDS = f"{_PREFIX}/classes/cards"
_PATH_CAPABILITY_CARDS = f"{_PREFIX}/capabilities/cards"
_PATH_DOMAINS = f"{_PREFIX}/domains"
_PATH_DOMAIN = f"{_PREFIX}/domain"
_PATH_CAPABILITIES = f"{_PREFIX}/capabilities"
_PATH_CAPABILITY = f"{_PREFIX}/capability"
_PATH_DESCRIBE_STATUS = "/internal/describe/status"
_PATH_BRIEF = "/internal/mcp/brief"


class JavaClientError(Exception):
    """java_client 抛出的所有异常的基类。"""


class InternalAuthError(JavaClientError):
    """401 —— 两边 `INTERNAL_TOKEN` 对不上。

    这是**配置错误**不是业务结果，必须炸出来。要在 P3 的循环里**先于**降级逻辑处理，
    否则一条配置错误会被当成「工具暂时答不了」而静默降级。
    """


class ToolTransportError(JavaClientError):
    """一次请求的传输事实。上层按调用场景决定是否重发，不解析异常文案。"""

    def __init__(
        self,
        message: str = "工具请求失败",
        *,
        kind: str = "unknown",
        status_code: int | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.status_code = status_code
        self.retry_after = retry_after


class ToolContractError(JavaClientError):
    """拿到了响应，但无法按约定格式读取。禁止将原始响应带入错误消息。"""

    def __init__(self, message: str = "工具响应格式异常", *, kind: str = "invalid_dto") -> None:
        super().__init__(message)
        self.kind = kind


def _retry_after(value: str | None) -> float | None:
    """只接受非负整数秒或 HTTP 日期，避免无效的限流提示被当作立即重试。"""
    raw = (value or "").strip()
    if not raw:
        return None
    if raw.isascii() and raw.isdigit():
        return float(raw)
    try:
        target = parsedate_to_datetime(raw)
    except (ValueError, TypeError, OverflowError):
        return None
    # 旧式 asctime 日期没有时区，HTTP 约定使用 GMT。
    if target.tzinfo is None:
        target = target.replace(tzinfo=UTC)
    return max(0.0, (target - datetime.now(UTC)).total_seconds())


def _transport_kind(error: httpx.TransportError) -> str:
    if isinstance(error, httpx.ConnectTimeout):
        return "connect_timeout"
    if isinstance(error, httpx.ReadTimeout):
        return "read_timeout"
    if isinstance(error, httpx.WriteTimeout):
        return "write_timeout"
    if isinstance(error, httpx.PoolTimeout):
        return "pool_timeout"

    # HTTPX 可能把证书错误和临时网络故障都包装成 ConnectError。
    # 仅依据底层异常类型和错误码辨认具体原因，无可靠信号时保持 unknown。
    cause: BaseException | None = error
    seen: set[int] = set()
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        if isinstance(cause, ConnectionResetError):
            return "connection_reset"
        if isinstance(error, httpx.ConnectError) and (
            isinstance(cause, ConnectionRefusedError)
            or isinstance(cause, socket.gaierror) and cause.errno == socket.EAI_AGAIN
        ):
            return "connect_error"
        cause = cause.__cause__ or cause.__context__
    return "unknown"


TModel = TypeVar("TModel")


def _decode_json(response: httpx.Response) -> Any:
    # 深层嵌套可能超出 JSON 解码器的递归上限。只在这一处捕获，避免掩盖程序错误。
    try:
        return response.json()
    except (ValueError, RecursionError) as exc:
        raise ToolContractError(kind="invalid_json") from exc


def _decode_envelope(
    response: httpx.Response, envelope: type[ToolEnvelope[TModel]]
) -> ToolEnvelope[TModel]:
    payload = _decode_json(response)
    try:
        return envelope.model_validate(payload)
    except ValidationError as exc:
        raise ToolContractError(kind="invalid_dto") from exc


class JavaClient:
    """Java 内部工具接口的客户端。

    **实例持有连接池**（`httpx.AsyncClient`），由 `main.py` 的 lifespan 建一次、
    整个服务共用，关停时 `aclose()`。

    为什么必须共享：每次调用新建 client 会丢掉连接复用，更关键的是**丢掉连接池自带的
    并发上限** —— P3 的循环一轮可能并发发好几个工具调用，没有闸门就可能一下子打爆 Java。
    """

    def __init__(self, base_url: str | None = None, token: str | None = None) -> None:
        # base_url / token 允许覆盖，只是为了让契约测试能指向别处
        self._client = httpx.AsyncClient(
            base_url=base_url or settings.java_base_url,
            timeout=TOOL_TIMEOUT_SECONDS,
            headers={INTERNAL_TOKEN_HEADER: token or settings.internal_token},
            # ★ 必须关掉 env 代理。Windows 上 httpx 会从**注册表**读系统代理
            # （本机是 Clash 挂在 127.0.0.1:7897），trust_env 一旦为 True，
            # 连 http://localhost:8080 都会被丢给代理 —— 表现为超时 / 502，
            # 而同一台机器上 curl 可能照常，极难排查。
            # 服务间调用打的是固定地址（本地 localhost / 容器 backend:8080），
            # 本来就不该走用户的桌面代理。
            trust_env=False,
        )

    async def aclose(self) -> None:
        """由 lifespan 在服务关停时调用。忘了调会报 ResourceWarning。"""
        await self._client.aclose()

    # ── 五个工具 ────────────────────────────────────────────────────────────

    async def overview(self, project_id: int) -> ToolEnvelope[ProjectOverview]:
        """项目概况。数据源是 `project_overview` 表，**不碰图** —— 未落图的项目也能答。"""
        return await self._post(_PATH_OVERVIEW, project_id, {}, ToolEnvelope[ProjectOverview])

    async def classes(
        self, project_id: int, limit: int = DEFAULT_LIMIT
    ) -> ToolEnvelope[list[ClassNode]]:
        """项目里有哪些类。兜底用：用户没给锚点时，让 LLM 在清单里选而不是硬猜。"""
        return await self._post(
            _PATH_CLASSES, project_id, {"limit": limit}, ToolEnvelope[list[ClassNode]]
        )

    async def class_relations(
        self,
        project_id: int,
        uid: str,
        direction: RelationDirection = RelationDirection.BOTH,
        limit: int = DEFAULT_LIMIT,
    ) -> ToolEnvelope[ClassRelations]:
        """某个类的上下游关系（用户点一下类看关联）。

        ⚠️ 这里的 direction 是 `RelationDirection`（UP/DOWN/**BOTH**），
        和 `call_chain` 的不是同一个枚举，**别混用**。
        """
        return await self._post(
            _PATH_CLASS_RELATIONS,
            project_id,
            {"uid": uid, "direction": direction, "limit": limit},
            ToolEnvelope[ClassRelations],
        )

    async def call_chain(
        self,
        project_id: int,
        uid: str,
        direction: ChainDirection = ChainDirection.DOWN,
        method_uid: str | None = None,
        max_depth: int = DEFAULT_CHAIN_DEPTH,
        max_nodes: int = DEFAULT_MAX_NODES,
    ) -> ToolEnvelope[CallChain]:
        """调用链。Agent 的核心场景。

        ⚠️ direction 只有 `DOWN` / `UP`，**没有 BOTH**（DOWN 是多层 BFS、UP 是单层反查）。
        传别的值 Java 会返回 `ok:false`。

        `method_uid` 可选：不传就从整个类出发，传了就只看这一个方法的下游。
        """
        args: dict[str, Any] = {
            "uid": uid,
            # 预算显式传 —— 约束 ③。不传的话 Java 用它的默认值，Agent 的预算形同虚设
            "maxDepth": max_depth,
            "maxNodes": max_nodes,
            "direction": direction,
        }
        if method_uid is not None:
            args["methodUid"] = method_uid
        return await self._post(_PATH_CALL_CHAIN, project_id, args, ToolEnvelope[CallChain])

    async def method_body(
        self,
        project_id: int,
        uid: str | None = None,
        method_uid: str | None = None,
        max_methods: int = DEFAULT_MAX_METHODS,
        max_lines: int = DEFAULT_MAX_LINES,
    ) -> ToolEnvelope[MethodBody]:
        """方法源码切片。「讲解深度」的唯一来源。

        `uid`（类）和 `method_uid`（方法）**二选一**。给的是接口方法 uid 时，
        Java 会顺 `IMPLEMENTS + signature` 自动跳到实现类，并在 `resolvedFrom` 里标明原 uid。
        """
        args: dict[str, Any] = {"maxMethods": max_methods, "maxLines": max_lines}
        if uid is not None:
            args["uid"] = uid
        if method_uid is not None:
            args["methodUid"] = method_uid
        return await self._post(_PATH_METHOD_BODY, project_id, args, ToolEnvelope[MethodBody])

    # ── R4：索引所需的两类读接口 ────────────────────────────────────────────

    async def classes_page(
        self, project_id: int, after_uid: str | None = None, limit: int = DEFAULT_PAGE_SIZE
    ) -> ToolEnvelope[ClassPage]:
        """按 uid 游标拉一页类。`after_uid=None` 是第一页；`next_cursor=None` 表示拉完了。"""
        params: dict[str, Any] = {"projectId": project_id, "limit": limit}
        if after_uid:
            params["afterUid"] = after_uid
        resp = await self._send("GET", _PATH_CLASSES_PAGE, params=params)
        return _decode_envelope(resp, ToolEnvelope[ClassPage])

    async def class_cards_page(
        self, project_id: int, after_uid: str | None = None, limit: int = DEFAULT_PAGE_SIZE
    ) -> ToolEnvelope[ClassCardPage]:
        """索引专用：一页类卡片（类信息 + 方法摘要 + 上下游摘要）。

        分页与 rev 语义和 `classes_page` 完全一致；调用方仍需在每页校验 rev。
        """
        params: dict[str, Any] = {"projectId": project_id, "limit": limit}
        if after_uid:
            params["afterUid"] = after_uid
        resp = await self._send("GET", _PATH_CLASSES_CARDS, params=params)
        return _decode_envelope(resp, ToolEnvelope[ClassCardPage])

    async def capability_cards_page(
        self, project_id: int, after_uid: str | None = None, limit: int = DEFAULT_PAGE_SIZE
    ) -> ToolEnvelope[CapabilityCardPage]:
        """索引专用：一页能力卡片（领域 + 入口 + 成员类摘要）。

        `after_uid` 是**不透明**的能力 uid（可能含空格、`/`、`#`），原样放进
        query 交给 httpx 编码 —— 不要自己 `quote`，也不要 trim 或切分。
        分页与 rev 语义和 `class_cards_page` 一致；调用方仍需在每页校验 rev。
        """
        params: dict[str, Any] = {"projectId": project_id, "limit": limit}
        if after_uid:
            params["afterUid"] = after_uid
        resp = await self._send("GET", _PATH_CAPABILITY_CARDS, params=params)
        return _decode_envelope(resp, ToolEnvelope[CapabilityCardPage])

    async def describe_status(self, project_id: int) -> DescribeStatus:
        """描述覆盖情况。只有 `pending == 0` 且分析完成才允许建索引。"""
        resp = await self._send("GET", _PATH_DESCRIBE_STATUS, params={"projectId": project_id})
        payload = _decode_json(resp)
        if not isinstance(payload, dict):
            raise ToolContractError(kind="invalid_dto")
        if payload.get("code") != 0 or payload.get("data") is None:
            raise JavaClientError("describe/status 查询失败")
        try:
            return DescribeStatus.model_validate(payload["data"])
        except ValidationError as exc:
            raise ToolContractError(kind="invalid_dto") from exc

    # ── R7：项目说明（MCP brief） ──────────────────────────────────────────

    async def project_brief(
        self, project_id: int, target: str
    ) -> ToolEnvelope[BriefResponse]:
        """项目说明（AGENTS.md / CLAUDE.md 草稿）。

        `target` 由调用方校验（claude / agents），这里只透传；Java 侧渲染
        并返回 `ToolEnvelope<BriefResponse>`。GET 查询参数，不走 `_post`
        的 `{projectId, args}` 信封。
        """
        resp = await self._send(
            "GET",
            _PATH_BRIEF,
            params={"projectId": project_id, "target": target},
        )
        return _decode_envelope(resp, ToolEnvelope[BriefResponse])

    # ── R9：领域/能力两级下钻 ──────────────────────────────────────────────

    async def list_domains(self, project_id: int) -> ToolEnvelope[list[DomainSummary]]:
        """全部业务领域一句话摘要。领域 uid 只用于导航，不可引用。"""
        resp = await self._send("GET", _PATH_DOMAINS, params={"projectId": project_id})
        return _decode_envelope(resp, ToolEnvelope[list[DomainSummary]])

    async def get_domain(self, project_id: int, area_uid: str) -> ToolEnvelope[DomainDetail]:
        """单个领域详情：领域摘要 + 能力清单 + 跨领域调用。"""
        resp = await self._send(
            "GET", _PATH_DOMAIN, params={"projectId": project_id, "areaUid": area_uid}
        )
        return _decode_envelope(resp, ToolEnvelope[DomainDetail])

    async def list_capabilities(
        self, project_id: int, area_uid: str | None = None, limit: int = 40
    ) -> ToolEnvelope[list[CapabilitySummary]]:
        """能力平铺清单，可按领域过滤；超出 limit 时 Java 返回 truncated=true。"""
        params: dict[str, Any] = {"projectId": project_id, "limit": limit}
        if area_uid:
            params["areaUid"] = area_uid
        resp = await self._send("GET", _PATH_CAPABILITIES, params=params)
        return _decode_envelope(resp, ToolEnvelope[list[CapabilitySummary]])

    async def get_capability(
        self, project_id: int, capability_uid: str
    ) -> ToolEnvelope[CapabilityDetail]:
        """单个能力详情：入口、成员类、成员边、跨领域调用。

        `capability_uid` 是**不透明**字符串（可能含空格、`/`、`#`），只能放
        query 交给 httpx 编码 —— 不要拼进 path，也不要 trim 或 quote。
        """
        resp = await self._send(
            "GET",
            _PATH_CAPABILITY,
            params={"projectId": project_id, "capabilityUid": capability_uid},
        )
        return _decode_envelope(resp, ToolEnvelope[CapabilityDetail])

    # ── 唯一的 HTTP 出口 ────────────────────────────────────────────────────
    # 这里是Java client的唯一HTTP出口，所有工具方法全部复用这个发送方法完成网络请求
    async def _post(
        self,
        path: str,
        project_id: int,
        args: dict[str, Any],
        envelope: type[ToolEnvelope[TModel]],
    ) -> ToolEnvelope[TModel]:
        """
        发一个请求、收一个信封。所有 HTTP 细节只在这里出现。

        **不能只看 HTTP status**：Java 侧所有「工具答不了」都是 200 + `ok:false`
        （`ToolEnvelope` 的明确设计，避免把业务结果变成 500）。
        """
        # projectId 由 Java 注入，不是用户身份 —— 内部接口不收 JWT，租户边界靠这个字段守
        body = {"projectId": project_id, "args": args}
        resp = await self._send("POST", path, json=body)
        return _decode_envelope(resp, envelope)

    async def _send(
        self,
        method: str,
        path: str,
        *,
        json: Any = None,
        params: dict[str, Any] | None = None,
    ) -> httpx.Response:
        """所有内部接口共用的发送与错误分类。"""
        try:
            # 先看状态码。若让 HTTPX 预读错误正文，损坏的 gzip 会掩盖 401 或 503。
            async with self._client.stream(method, path, json=json, params=params) as resp:
                if resp.status_code == 401:
                    logger.error("内部接口鉴权失败，请检查两端的内部鉴权配置")
                    raise InternalAuthError("Java 侧拒绝鉴权（401）")
                if resp.status_code != 200:
                    logger.warning("工具请求失败 method=%s status=%s", method, resp.status_code)
                    raise ToolTransportError(
                        f"工具请求返回 HTTP {resp.status_code}",
                        kind="http",
                        status_code=resp.status_code,
                        retry_after=_retry_after(resp.headers.get("Retry-After")),
                    )
                # 200 + ok:false 也是有效信封，保留正文供调用方在流关闭后解析。
                await resp.aread()
                return resp
        except httpx.DecodingError as exc:
            raise ToolContractError(kind="invalid_encoding") from exc
        except httpx.TransportError as exc:
            kind = _transport_kind(exc)
            logger.warning("工具请求失败 method=%s kind=%s", method, kind)
            raise ToolTransportError(kind=kind) from exc
