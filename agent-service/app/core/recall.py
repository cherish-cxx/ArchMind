"""按需补全记忆查询和确认本轮图版本。此处不读取索引版本、不生成工具证据。"""

import asyncio
import re

import httpx

from app.config import settings
from app.models.context import AgentContext, MessageRole
from app.models.memory import normalize_text
from app.models.tool import ToolEnvelope
from app.tools.java_client import InternalAuthError, JavaClient, ToolTransportError


class RecallState:
    """由单个项目的一轮对话独占。所有版本请求在调用者任务内执行，取消时同步回收。"""

    def __init__(self) -> None:
        self.rev: int | None = None
        self.rev_source = "none"
        self.rev_requests = 0
        self.conflict = False
        self._lock = asyncio.Lock()
        self._timed_out = False

    def observe(self, envelope: ToolEnvelope, *, source: str = "java_tool") -> None:
        """仅接收本轮当前项目的 Java 工具响应。失败信封也可能携带版本，必须忽略。"""
        if self.conflict or envelope.ok is not True or envelope.data is None:
            return
        rev = envelope.graph_rev
        if type(rev) is not int or rev <= 0:
            # 已观察到有效快照后又返回 0，项目可能正在重建，不能继续复用旧快照。
            if self.rev is not None:
                self.rev, self.conflict = None, True
            return
        if self.rev is None:
            self.rev, self.rev_source = rev, source
        elif rev != self.rev:
            self.rev, self.conflict = None, True

    async def resolve_turn_rev(self, ctx: AgentContext, java: JavaClient) -> int | None:
        # 等待同一个调用完成，包括等待期间另一个 Java 工具返回不同版本的情形。
        async with self._lock:
            if self.conflict or self.rev is not None:
                return self.rev
            if self._timed_out:
                raise TimeoutError
            if self.rev_requests:
                return None
            self.rev_requests += 1
            self.rev_source = "overview"
            try:
                async with asyncio.timeout(settings.memory_recall_timeout):
                    self.observe(await java.overview(ctx.project_id), source="overview")
            except InternalAuthError:
                raise
            except asyncio.CancelledError:
                # 外层的剩余时限也可能先到。等待者不重发请求，原调用仍向上传播取消。
                self._timed_out = True
                raise
            except Exception as exc:
                if isinstance(exc, (TimeoutError, httpx.TimeoutException)) or (
                    isinstance(exc, ToolTransportError) and exc.kind.endswith("_timeout")
                ):
                    self._timed_out = True
                    raise TimeoutError from exc
                return self.rev
            return self.rev


# 这些模式只判断已发起的查询是否缺少对象，绝不触发工具调用。
_IDENTIFIER = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]*(?:[.#][A-Za-z_$][A-Za-z0-9_$]*)*")
_REFERENCE = re.compile(r"(?<!其)它|这个|那个|这里|那里|该(?:方法|类|接口|模块)|这段|上述|当前")
_NAMED_OBJECT = re.compile(r"[\u4e00-\u9fff]{2,}(?:模块|系统|服务|领域|组件|接口|流程)")
_GENERIC = re.compile(
    r"(?:上次|之前|以前|原来|当时|历史|过去|最近|刚才|我们|讨论|记住|记得|回忆|"
    r"继续|接着|查询|说过|的|设计|选择|方案|原因|理由|决策|结论|记忆|约定|纠正|"
    r"记录|更正|内容|是什么|怎么|为什么|做法|处理|细节|[？?。！!，,、\s])+"
)


def _has_target(text: str) -> bool:
    # “这个支付模块”有明确对象，“这个模块”才需要找上下文。
    stripped = _GENERIC.sub(" ", _REFERENCE.sub(" ", text))
    return bool(_IDENTIFIER.search(text) or _NAMED_OBJECT.search(stripped))


def _recent_entity(ctx: AgentContext) -> str | None:
    """只从前八条工作窗口消息提取一个实体，不拼接历史正文或工具返回。"""
    for msg in reversed(ctx.messages[max(0, ctx.turn_start - 8):ctx.turn_start]):
        if msg.role == MessageRole.USER:
            match = _IDENTIFIER.search((msg.content or "")[:240])
            if match:
                return match.group()
        elif msg.role == MessageRole.ASSISTANT and msg.meta:
            for item in msg.meta.get("citations") or ():
                if isinstance(item, dict) and isinstance(item.get("uid"), str) and item["uid"]:
                    return item["uid"]
            for uid in msg.meta.get("uids") or ():
                if isinstance(uid, str) and uid:
                    return uid
    return None


def build_recall_query(query: str, ctx: AgentContext) -> tuple[str, list[str]]:
    """优先保留模型指定的对象。缺少对象时才补一个锚点和一小段当前问题。"""
    text = normalize_text(query)[:512]
    sources = ["model"]
    if not text or _has_target(text) or not (
        _REFERENCE.search(text) or _GENERIC.fullmatch(text)
    ):
        return text, sources

    question = normalize_text(ctx.turn.question)[:96]
    if not _has_target(question):
        if ctx.method_uid:
            entity, source = ctx.method_uid, "method"
        elif ctx.focus:
            entity, source = ctx.focus.uid, "focus"
        else:
            entity, source = _recent_entity(ctx), "recent"
        if entity:
            # 去掉包名和参数列表，保留 Class#method。
            owner, sep, method = entity.partition("#")
            anchor = (owner.rsplit(".", 1)[-1] + sep + method.partition("(")[0])[:96]
            if anchor and anchor not in text and len(text) + len(anchor) < 512:
                text += " " + anchor
                sources.append(source)

    if question and question not in text and len(text) + len(question) < 512:
        text += " " + question
        sources.append("question")
    return text, sources
