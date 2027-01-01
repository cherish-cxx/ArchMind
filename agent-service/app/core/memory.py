"""显式草稿、记忆索引与召回。

显式草稿随会话轮次提交，后台领取待同步行。remember 保留给评测脚本。
向量服务只决定候选，MySQL 提供可用正文，任何一层查询失败都跳过召回。
"""

import asyncio
import logging
import re
from dataclasses import dataclass, field
from typing import Literal

import httpx
from qdrant_client.http.exceptions import ResponseHandlingException
from qdrant_client.models import PointStruct, SparseVector
from sqlalchemy.exc import TimeoutError as PoolTimeout

from app.config import settings
from app.models.memory import (
    MAX_TEXT_CHARS,
    MemoryDraft,
    MemoryHit,
    MemoryTrust,
    MemoryType,
    normalize_text,
)
from app.store.index_repo import IndexRepo
from app.store.memory_repo import MemoryRepo, preference_slot
from app.store.orm import Memory
from app.tools.embed_client import EmbedClient
from app.tools.java_client import InternalAuthError
from app.tools.memory_store import MemoryStore, point_id

# : 日志logging来自上面的import logging
#: 这里的logging.getlogger是使用工具箱里的getLogger工具
#：（。。。）是交给logging的参数
#：__name__是当前文件的名字
#：从文件中获取的日志就赋值给logger
logger = logging.getLogger(__name__)

#: 触发词。只做"用户让我记"这一类，不做"这句话看起来值得记"——
#: 后者属于蒸馏，不让模型在回答时顺手写记忆。
_EXPLICIT_MARKERS = ("记住", "记一下", "记下来", "备注一下", "别忘了")
_TRIM = "：:，,。.、;；!！?？ \t\r\n"

#: 注入 prompt 的条数上限。再多就不是"提示"而是"新的一份上下文"。
PROMPT_MEMORY_LIMIT = 5

#: 指代表达。`(?<!其)它` 是为了不把「其他」当指代；「这个」故意不收 ——
#: 「这个项目」在概览问题里太常见，收了等于每轮都查记忆。
_REFERRAL = re.compile(r"(?<!其)它|那个|上次|刚才|之前|接着|继续")

#: 明确指向"窗口之外"的说法。这几类不要求窗口为空 —— 它们本来就在说以前的事。
_CROSS_SESSION = re.compile(r"上次|之前|刚才")


def has_referral(message: str) -> bool:
    return bool(_REFERRAL.search(message))

#:def定义一个函数：has_cross_session_reference，参数是message，返回值是bool 目标：回答这句话中是否有“上次”、“之前”、“刚才”这类词
def has_cross_session_reference(message: str) -> bool:
    return bool(_CROSS_SESSION.search(message))

#：*的意思是：后面这些参数必须写明名字才能够传，否则会报错
#：补充**的意思是：后面这些参数可以不写明名字，但是必须按照顺序传，否则会报错
#：message参数：用户的回答
#：turns参数：用户的回答的轮数
#：last_outcome参数：用户的回答的上一轮的结果
#：has_anchor参数：用户的回答中是否有锚点
#：candidate_count参数：用户的回答的候选实体的数量
#：window_entities参数：用户的回答的窗口实体的集合
#：返回值是str或None 目标：根据不同的触发条件返回不同的触发原因
def should_recall(
    *,
    message: str,
    turns: int,
    last_outcome: str | None,
    has_anchor: bool,
    candidate_count: int,
    window_entities: set[str],
) -> str | None:
    """这一轮要不要查记忆。返回触发原因（写进 steps），`None` 表示不查。

    顺序即优先级：冷启动 → 上一轮澄清 → 指代无着落 → 类检索空手。
    **有锚点一律不查** —— 和 `_retrieve` 同一条规则：明确的指代不需要再猜。
    1.因为明确指代不是代词，所以不需要再猜，锚点直接进入上下文不需要格外的记忆支撑。
    2.turns参数：用户的回答的轮数，turns参数的值为0，说明是冷启动，所以不查询记忆。
    3.last_outcome参数：用户的回答的上一轮的结果，last_outcome参数的值为"CLARIFY"，说明是上一轮澄清，所以不查询记忆。（但是后续需要完善，即使是澄清的问题也可以有记忆支撑优化用户体验）
    5.candidate_count参数：用户的回答的候选实体的数量，candidate_count参数的值为0，说明没有候选实体，所以不查询记忆。
    6.window_entities参数：用户的回答的窗口实体的集合，window_entities参数的值为空集合，说明没有窗口实体，所以不查询记忆。
    记忆是附加路径，这里宁多勿漏：漏掉一条纠正的代价，远大于多花一次召回。
    """
    if has_anchor:
        return None
    if turns == 0:
        return "cold_start"
    if last_outcome == "CLARIFY":
        return "after_clarify"
    # 「上次 / 之前」本身就在说窗口之外，不用等窗口变空，利用上面定义的两个小函数进行判断
    if has_cross_session_reference(message):
        return "cross_session_reference"
    if has_referral(message) and not window_entities:
        return "unresolved_reference"
    if candidate_count == 0:
        return "no_candidates"
    return None

#：给下面的pick_subjects当翻译器
# 用户说"记住 LoginService 的缓存要清"，可证据里存的是 com.example.LoginService#login 这种长编号。直接拿长编号去用户那句话里找，肯定找不到。
# 所以要先用 simple_name 把它削成 LoginService，再问一句：这个短名有没有出现在用户原话里？ 出现了，就认为"用户点名的是这个类"，把它挑出来
def simple_name(uid: str) -> str:
    # 按#这个字符把字符串切开，切完得到一个列表，1的意思是最多只切一刀
    head = uid.split("#", 1)[0]
    return head.rsplit(".", 1)[-1]


def detect_explicit(message: str) -> str | None:
    """命中"记住…"时返回要去记的正文，未命中返回 None。

    支持前后两种位置：`记住：X` 取 `X`；`X，记住` 取 `X`。
    返回空串是合法的 —— 它表示"记住这个结论"，正文由回答的 headline 兜底。
    """
    for marker in _EXPLICIT_MARKERS:
        idx = message.find(marker)
        if idx < 0:
            continue
        rest = message[idx + len(marker):].strip(_TRIM)
        if len(rest) < 2:
            rest = message[:idx].strip(_TRIM)
        return rest
    return None

#：message：用户的原话
#：evidence_uids：证据的uid列表
#：focus_uid：焦点实体的uid
def pick_subjects(
    message: str, evidence_uids: list[str], focus_uid: str | None
) -> tuple[str, ...]:
    """从**本轮 evidence** 里挑出这条记忆指向的实体。

    优先级：消息里点名的类 → 当前焦点（且它在 evidence 里）→ 不写。
    不写比瞎指好：一条指错类的记忆会在下一次会话里被当成事实注入。
    """
    # 约等于准备了一个空名单，把整理里的编号一个个通过循环拿出来，通过simple_name削成短名
    # 然后再通过循环把短名一个个拿出来，通过if判断短名是否在用户的原话里
    # 如果在用户的原话里，就把短名加入到这个名单里
    # 如果不在用户的原话里，就跳过这个短名
    # 最后把这个名单返回给pick_subjects函数

    '''展开版的完整写法
    matched_list = []                       # 1. 先准备一个空名单
    for uid in evidence_uids:               # 2. 把证据里的编号，一个一个拿出来
        short = simple_name(uid)            # 3. 削成短名（上一轮讲的那个函数）
        if short and short in message:      # 4. 短名非空，而且出现在用户原话里
            matched_list.append(uid)        # 5. 符合 → 把这个【完整 uid】收进名单
    matched = tuple(matched_list)           # 6. 名单定稿，转成不可改的元组

    '''
    matched = tuple(
        uid for uid in evidence_uids if simple_name(uid) and simple_name(uid) in message
    )
    if matched:
        return matched
    if focus_uid and focus_uid in evidence_uids:
        return (focus_uid,)
    return ()


def _truncate(text: str) -> str:
    """超过单条上限时，优先在句末截断，找不到句末才硬截。"""
    head = text[:MAX_TEXT_CHARS]
    for sep in "。！？；;":
        idx = head.rfind(sep)
        if idx >= 20:
            return head[: idx + 1]
    return head[: MAX_TEXT_CHARS - 1] + "…"


def explicit_draft(
    *,
    message: str,
    evidence_uids: list[str],
    focus_uid: str | None,
    graph_rev: int,
    conversation_id: str,
    turn_no: int | None,
    headline: str | None = None,
) -> MemoryDraft | None:
    """用户显式记忆 → `MemoryDraft`；不满足条件返回 None。

    用户原文无需图证据。只有借用回答摘要时才要求可定位的主体。
    """
    rest = detect_explicit(message)
    if rest is None:
        return None

    text = normalize_text(rest if len(rest) >= 2 else (headline or ""))
    if len(text) < 2:
        return None
    if len(text) > MAX_TEXT_CHARS:
        text = _truncate(text)

    subjects = pick_subjects(message, evidence_uids, focus_uid)
    if not subjects and len(rest) < 2:
        return None

    pref = preference_slot(text) is not None
    return MemoryDraft(
        type=MemoryType.PREFERENCE if pref else MemoryType.FACT,
        text=text,
        subject_uids=() if pref else subjects,
        graph_rev=0 if pref else graph_rev,
        trust=MemoryTrust.EXPLICIT,
        source_conversation_id=conversation_id,
        source_turn_no=turn_no,
    )

# 把向量召回出来的记忆条目，睥睨改装成一段直接塞进prompt的文本，控制上限条数，没召回就返回空字符串避免污染prompt
def render_memories(hits: list[MemoryHit] | None) -> str:
    """召回结果 → prompt 里的一段。空列表返回空串（保证没记忆时 prompt 不变）。"""
    if not hits:
        return ""
    lines = ["=== 记忆参考（过去会话的结论，未查证，不是本轮证据）==="]
    for hit in hits[:PROMPT_MEMORY_LIMIT]:
        lines.append(f"- [{hit.label}] {hit.text}")
    return "\n".join(lines)

@dataclass(frozen=True)
class RecallResult:
    """只包含通过可见性校验的命中，不能从空结果推断其他租户或版本的存在。"""

    status: Literal["ok", "empty", "unavailable", "timeout", "duplicate", "budget_exceeded"]
    hits: list[MemoryHit] = field(default_factory=list)
    reason: str | None = None


def _is_timeout(error: BaseException | None) -> bool:
    """EmbedClient 用 raise from 包装 HTTP 异常，Qdrant 另用 source。"""
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, (TimeoutError, httpx.TimeoutException, PoolTimeout)):
            return True
        error = error.source if isinstance(error, ResponseHandlingException) else error.__cause__
    return False


class MemoryService:
    def __init__(
        self, repo: MemoryRepo, store: MemoryStore, embed: EmbedClient
    ) -> None:
        self._repo = repo
        self._index_repo = IndexRepo(repo._db)
        self._store = store
        self._embed = embed

    @property
    def enabled(self) -> bool:
        """总开关。关掉时连 steps 都不该多一条 —— 审计里不该出现空跑的召回。"""
        return settings.memory_enabled

    # ==================== 写 ====================

    async def remember(
        self, user_id: int, project_id: int, draft: MemoryDraft
    ) -> tuple[object, str] | None:
        """写一条记忆并建索引。返回 `(行, 动作)`；未启用时返回 None。

        索引失败**不回滚 MySQL**：行是真相，索引可以重建。
        """
        if not settings.memory_enabled:
            return None
        row, action = await self._repo.upsert(user_id, project_id, draft)
        if action != "ignored":
            await self._sync_one(row.id)
        return row, action

    async def sync_distilled(self, rows: list[Memory], invalidated_ids: set[int]) -> None:
        """仅在整批提交后同步向量，避免把已回滚或已替代的草稿写进索引。"""
        if not self.enabled:
            return
        for memory_id in sorted(invalidated_ids):
            await self._sync_one(memory_id)
        for row in rows:
            await self._sync_one(row.id)

    async def run_indexer(self) -> None:
        """持久化状态兼作任务清单。进程中断后租约到期即可重新领取。"""
        loop = asyncio.get_running_loop()
        expire_at = 0.0
        while self.enabled:
            if loop.time() >= expire_at:
                expire_at = loop.time() + 60
                try:
                    await self._repo.expire_due()
                except Exception:
                    logger.warning("扫描到期记忆失败", exc_info=True)
            if not await self._sync_one():
                await asyncio.sleep(1)

    async def _sync_one(self, memory_id: int | None = None) -> bool:
        try:
            job = await self._index_repo.claim(memory_id)
            if job is None:
                return False
            try:
                await asyncio.wait_for(self._publish(job), timeout=60)
                success = True
            except Exception:
                success = False
                logger.warning("同步记忆索引失败 id=%s", job.id, exc_info=True)
            if await self._index_repo.finish(job, success=success):
                await self._store.delete_ids([job.id])
            return True
        except Exception:
            logger.warning("领取或结算记忆索引失败", exc_info=True)
            return False

    async def _publish(self, row: Memory) -> None:
        if row.status != "active":
            await self._store.delete_ids([row.id])
            return
        vectors = await self._embed.embed([row.text], timeout=settings.memory_recall_timeout)
        if not vectors:
            raise ValueError("记忆向量为空")
        dense, sparse = vectors[0]
        indices = sorted(sparse)
        await self._store.upsert([PointStruct(
            id=point_id(row.id),
            vector={
                "dense": dense,
                "sparse": SparseVector(indices=indices, values=[sparse[i] for i in indices]),
            },
            payload={
                "memoryId": row.id, "userId": row.user_id,
                "projectId": row.project_id, "status": row.status,
            },
        )])

    async def enforce_capacity(self, user_id: int, project_id: int) -> None:
        """按类型上限淘汰，清理失败由持久化任务重试。"""
        if not settings.memory_enabled:
            return
        try:
            expired = await self._repo.expire_capacity(
                user_id, project_id, MemoryType.FACT, settings.memory_fact_cap
            )
            expired += await self._repo.expire_capacity(
                user_id, project_id, MemoryType.OPEN_QUESTION,
                settings.memory_open_cap,
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("记忆容量淘汰失败：%s", e)
            return
        for memory_id in expired:
            await self._sync_one(memory_id)

    async def mark_stale(self, project_id: int, current_rev: int) -> int:
        """图谱翻版后把旧 rev 的事实置失效，并删掉索引点。返回处理条数。

        **调用方还没有接上**：重新分析成功后的 Java 网关还没调它。
        在那之前，跨 rev 的失效只能靠这里手动触发（评测脚本就是这么做的）。
        """
        if not settings.memory_enabled:
            return 0
        try:
            ids = await self._repo.mark_stale(project_id, current_rev)
        except Exception as e:  # noqa: BLE001
            logger.warning("标记记忆 stale 失败 project=%s：%s", project_id, e)
            return 0
        for memory_id in ids:
            await self._sync_one(memory_id)
        return len(ids)

    async def profile_context(self, user_id: int, project_id: int) -> str:
        if not self.enabled:
            return ""
        from app.store.profile_repo import load_profile

        async with self._repo._db.session() as s:
            return await load_profile(s, user_id, project_id)

    async def mark_used(self, ids: list[int]) -> None:
        if not self.enabled or not ids:
            return
        try:
            await self._repo.mark_used(list(dict.fromkeys(ids)))
        except Exception:
            logger.warning("回写记忆使用次数失败")

    async def recall(
        self, user_id: int, project_id: int, query: str, *,
        graph_rev: int | None = None, k: int | None = None,
    ) -> list[MemoryHit]:
        """保留规则模式和旧检索评测的列表接口。"""
        result = await self.recall_result(user_id, project_id, query, graph_rev=graph_rev, k=k)
        return result.hits

    async def recall_result(
        self, user_id: int, project_id: int, query: str, *,
        graph_rev: int | None, k: int | None,
    ) -> RecallResult:
        """向量只决定候选顺序，正文和可见性只认数据库。三段 I/O 共享剩余时限。"""
        if not self.enabled:
            return RecallResult("unavailable", reason="disabled")
        if type(graph_rev) is not int or graph_rev <= 0:
            return RecallResult("unavailable", reason="invalid_revision")
        if not query.strip():
            return RecallResult("unavailable", reason="invalid_query")
        stage = "embedding"
        try:
            timeout = settings.memory_recall_timeout
            async with asyncio.timeout(timeout):
                vectors = await self._embed.embed([query], timeout=timeout)
                if not vectors or not vectors[0][0]:
                    return RecallResult("unavailable", reason=stage)
                dense, sparse = vectors[0]
                stage = "vector_store"
                points = await self._store.query(user_id, project_id, dense, sparse, limit=k)
                scores = {}
                for point in points:
                    mid = (point.payload or {}).get("memoryId")
                    if type(mid) is int and 0 < mid < 2**63:
                        scores.setdefault(mid, float(point.score or 0))
                if not scores:
                    return RecallResult("empty")
                stage = "database"
                rows = await self._index_repo.active_facts(
                    user_id, project_id, list(scores), graph_rev,
                )
            by_id = {row.id: row for row in rows}
            hits = [
                MemoryHit(id=mid, text=row.text, type=MemoryType(row.type),
                          subject_uids=tuple(row.subject_uids or ()), score=score)
                for mid, score in scores.items() if (row := by_id.get(mid)) is not None
            ]
            return RecallResult("ok" if hits else "empty", hits)
        except InternalAuthError:
            raise
        except Exception as exc:
            return RecallResult("timeout" if _is_timeout(exc) else "unavailable", reason=stage)
