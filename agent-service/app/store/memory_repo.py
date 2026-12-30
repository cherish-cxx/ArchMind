"""记忆仓库。调用方决定事务范围，向量增删始终在提交后执行。"""

import logging
import re

from sqlalchemy import case, delete, func, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.memory import (
    MemoryDraft,
    MemoryStatus,
    MemoryTrust,
    MemoryType,
    hash_text,
    normalize_text,
)
from app.store.db import Database
from app.store.orm import Memory, Turn

logger = logging.getLogger(__name__)


def decide_merge(status: str | None, existing_rev: int, draft_rev: int) -> str:
    """命中已有行时怎么办。

    - 没命中 → `insert`
    - `active` 且版本未倒退 → `update`（刷新文本、证据、置信度）
    - `stale` 且新 rev **更高** → `revive`
    - 其余（`expired` / `rejected` / `superseded`）→ `ignore`

    为什么是严格大于：`stale` 意味着图已经翻到了更新的版本。同样的结论若来自
    **旧 rev 的积压回合**（`draft_rev == existing_rev`），它证明不了"新图里还有它"，
    复活了就是拿旧证据冒充新证据。只有在新 rev 下重新推导出来（`>`）才算数。
    """
    if status is None:
        return "insert"
    if status == MemoryStatus.ACTIVE and draft_rev >= existing_rev:
        return "update"
    if status == MemoryStatus.STALE and draft_rev > existing_rev:
        return "revive"
    return "ignore"


class MemoryRepo:
    def __init__(self, database: Database | None = None) -> None:
        self._db = database or Database()

    async def aclose(self) -> None:
        await self._db.aclose()

    # ==================== 写 ====================

    async def upsert(
        self, user_id: int, project_id: int, draft: MemoryDraft
    ) -> tuple[Memory, str]:
        """原单条写入口仅按同文合并，保留显式记忆的现有事务边界。"""
        async with self._db.session() as s:
            async with s.begin():
                return await self.upsert_in_session(
                    s, user_id, project_id, draft, merge_related=False
                )

    @staticmethod
    async def upsert_in_session(
        s: AsyncSession, user_id: int, project_id: int, draft: MemoryDraft, *,
        invalidated_ids: set[int] | None = None, merge_related: bool = True,
    ) -> tuple[Memory, str]:
        """不提交事务。失效 ID 只在外层提交成功后才可用于清理向量。"""
        scoped = select(Memory).where(
            Memory.user_id == user_id, Memory.project_id == project_id,
            Memory.scope == draft.scope.value, Memory.type == draft.type.value,
        )
        row = (await s.execute(
            scoped.where(Memory.text_hash == draft.text_hash).with_for_update()
        )).scalar_one_or_none()

        action = decide_merge(
            row.status if row else None, row.graph_rev if row else 0, draft.graph_rev
        )
        pref = draft.type == MemoryType.PREFERENCE
        if row is not None:
            # 用户可以改回之前的偏好，复用原唯一键。下方先核对真实表达顺序。
            if pref and merge_related and row.status == MemoryStatus.SUPERSEDED:
                action = "revive"
            if action == "ignore" or not _compatible(row, draft, reviving=action == "revive" and pref):
                return row, "ignored"

        replaced = []
        conflicts = []
        if merge_related and pref:
            slot = preference_slot(draft.text)
            if slot:
                options = (await s.execute(
                    scoped.where(Memory.status == MemoryStatus.ACTIVE).with_for_update()
                )).scalars()
                replaced = [
                    old for old in options
                    if old is not row and preference_slot(old.text) == slot
                ]
            prior = [*replaced, *([row] if row is not None else [])]
            if prior and not await _is_latest(s, user_id, project_id, draft, prior):
                return prior[0], "ignored"
        elif merge_related and draft.type == MemoryType.FACT and draft.subject_uids:
            opposites = _opposite_hashes(draft.text)
            if opposites:
                options = (await s.execute(
                    scoped.where(
                        Memory.graph_rev == draft.graph_rev,
                        Memory.status == MemoryStatus.ACTIVE,
                        Memory.text_hash.in_(opposites),
                    ).with_for_update()
                )).scalars()
                conflicts = [
                    old for old in options
                    if set(old.subject_uids or ()) == set(draft.subject_uids)
                ]

        if row is None:
            row = Memory(
                user_id=user_id, project_id=project_id, scope=draft.scope.value,
                type=draft.type.value, text_hash=draft.text_hash,
            )
            s.add(row)
        _apply(row, draft)
        if conflicts:
            # 同版本、同主体、相反断言需要重新查证。两边都暂停，保留审计。
            for fact in [row, *conflicts]:
                fact.index_status = "PENDING"
                fact.index_retry_count = 0
                fact.next_retry_at = None
                fact.index_version = (fact.index_version or 0) + 1
                fact.status = MemoryStatus.STALE.value
        await s.flush()
        for old in replaced:
            old.index_status = "NOT_REQUIRED"
            old.index_version = (old.index_version or 0) + 1
            old.status = MemoryStatus.SUPERSEDED.value
            old.superseded_by = row.id
        if replaced:
            await s.flush()
        if invalidated_ids is not None:
            invalidated_ids.update(old.id for old in replaced + conflicts)
            if conflicts:
                invalidated_ids.add(row.id)
            else:
                invalidated_ids.discard(row.id)
        if conflicts:
            return row, "ignored"
        return row, {"insert": "inserted", "update": "updated", "revive": "revived"}[action]

    async def mark_stale(self, project_id: int, current_rev: int) -> list[int]:
        """重新分析后：旧 rev 的事实置 `stale`，行保留。**返回被置 stale 的 id**。

        立即阻止数据库回查命中，后台按版本清理向量。

        只动 `FACT` —— 未决问题不一定绑图，偏好/纠正更不该跟着 rev 走。
        """
        async with self._db.session() as s:
            async with s.begin():
                ids = (await s.execute(
                    select(Memory.id).where(
                        Memory.project_id == project_id,
                        Memory.type == MemoryType.FACT.value,
                        Memory.status == MemoryStatus.ACTIVE.value,
                        Memory.graph_rev != current_rev,
                    ).with_for_update()
                )).scalars().all()
                if not ids:
                    return []
                await s.execute(
                    update(Memory)
                    .where(Memory.id.in_(ids))
                    .values(index_status=case((Memory.type == "FACT", "PENDING"), else_="NOT_REQUIRED"),
                            index_retry_count=0, next_retry_at=None, index_version=Memory.index_version + 1,
                            status=MemoryStatus.STALE.value)
                )
        logger.info("projectId=%s 标记 %s 条记忆为 stale（rev=%s）", project_id, len(ids), current_rev)
        return [int(i) for i in ids]

    async def mark_used(self, ids: list[int]) -> None:
        """召回后回写使用次数 —— 容量淘汰和"哪些记忆真有用"的唯一依据。"""
        if not ids:
            return
        async with self._db.session() as s:
            async with s.begin():
                await s.execute(
                    update(Memory)
                    .where(Memory.id.in_(ids))
                    .values(use_count=Memory.use_count + 1, last_used_at=func.now(3))
                )

    async def expire_capacity(
        self, user_id: int, project_id: int, memory_type: MemoryType, cap: int
    ) -> list[int]:
        """某类型超过上限时，淘汰最久未使用的一批。**返回被淘汰的 id**。

        技术事实进入待清理队列，返回 ID 供调用方提前同步。
        """
        async with self._db.session() as s:
            async with s.begin():
                ids = (await s.execute(
                    select(Memory.id)
                    .where(
                        Memory.user_id == user_id,
                        Memory.project_id == project_id,
                        Memory.type == memory_type.value,
                        Memory.status == MemoryStatus.ACTIVE.value,
                    )
                    # **降序**：先保留最近用过的 cap 条，offset 之后才是最久未用的。
                    # 同一毫秒创建的多条必须再按 id 定序，否则淘汰哪条是随机的。
                    .order_by(
                        func.coalesce(Memory.last_used_at, Memory.created_at).desc(),
                        Memory.id.desc(),
                    )
                    .offset(cap)
                    .limit(1000).with_for_update()
                )).scalars().all()

                if not ids:
                    return []
                await s.execute(
                    update(Memory)
                    .where(Memory.id.in_(ids))
                    .values(index_status=case((Memory.type == "FACT", "PENDING"), else_="NOT_REQUIRED"),
                            index_retry_count=0, next_retry_at=None, index_version=Memory.index_version + 1,
                            status=MemoryStatus.EXPIRED.value)
                )
        logger.info(
            "projectId=%s 淘汰 %s 条 %s 记忆（上限 %s）",
            project_id, len(ids), memory_type.value, cap,
        )
        return [int(i) for i in ids]

    async def expire_due(self) -> list[int]:
        """到期扫描：`expires_at < now` 的 active 记忆置 expired。返回被淘汰的 id。

        同一事务登记清理任务，后台按批次处理。
        """
        async with self._db.session() as s:
            async with s.begin():
                ids = (await s.execute(
                    select(Memory.id).where(
                        Memory.status == MemoryStatus.ACTIVE.value,
                        Memory.expires_at.is_not(None),
                        Memory.expires_at <= func.now(3),
                    ).limit(1000).with_for_update(skip_locked=True)
                )).scalars().all()
                if not ids:
                    return []
                await s.execute(
                    update(Memory)
                    .where(Memory.id.in_(ids))
                    .values(index_status=case((Memory.type == "FACT", "PENDING"), else_="NOT_REQUIRED"),
                            index_retry_count=0, next_retry_at=None, index_version=Memory.index_version + 1,
                            status=MemoryStatus.EXPIRED.value)
                )
        if ids:
            logger.info("到期记忆 %s 条已置 expired", len(ids))
        return [int(i) for i in ids]

    async def purge_project(self, project_id: int) -> int:
        """项目删除：记忆随项目一起清掉（**硬删，这是唯一会删行的路径**）。"""
        async with self._db.session() as s:
            async with s.begin():
                from app.store.profile_repo import clear_project_sources
                await clear_project_sources(s, project_id)
                n = (await s.execute(
                    delete(Memory).where(Memory.project_id == project_id)
                )).rowcount
        logger.info("清掉 projectId=%s 的 %s 条记忆", project_id, n)
        return int(n or 0)

    # ==================== 读 ====================

    async def get(self, memory_id: int) -> Memory | None:
        async with self._db.session() as s:
            return await s.get(Memory, memory_id)

    async def list_active(
        self,
        user_id: int,
        project_id: int,
        *,
        types: tuple[MemoryType, ...] | None = None,
        limit: int = 20,
    ) -> list[Memory]:
        """冷启动与候选补充用。**只返回 active** —— 失效的一律不出现。"""
        async with self._db.session() as s:
            stmt = select(Memory).where(
                Memory.user_id == user_id,
                Memory.project_id == project_id,
                Memory.status == MemoryStatus.ACTIVE.value,
            )
            if types:
                stmt = stmt.where(Memory.type.in_([t.value for t in types]))
            stmt = stmt.order_by(Memory.updated_at.desc()).limit(limit)
            return list((await s.execute(stmt)).scalars().all())

    async def list_by_subject(
        self, user_id: int, project_id: int, subject_uid: str, *, limit: int = 20
    ) -> list[Memory]:
        """按 subject 精确查（未决续接、同一实体的多条结论）。"""
        async with self._db.session() as s:
            stmt = (
                select(Memory)
                .where(
                    Memory.user_id == user_id,
                    Memory.project_id == project_id,
                    Memory.primary_subject_uid == subject_uid,
                    Memory.status == MemoryStatus.ACTIVE.value,
                )
                .order_by(Memory.updated_at.desc())
                .limit(limit)
            )
            return list((await s.execute(stmt)).scalars().all())


def _compatible(row: Memory, draft: MemoryDraft, *, reviving: bool = False) -> bool:
    if set(row.subject_uids or ()) != set(draft.subject_uids):
        return False
    if row.source_turn_no is not None and draft.source_turn_no is None:
        return False
    return not (
        not reviving and row.graph_rev == draft.graph_rev
        and row.trust == MemoryTrust.EXPLICIT
        and draft.trust != MemoryTrust.EXPLICIT
    )


def _apply(row: Memory, draft: MemoryDraft) -> None:
    # 不能只换版本或主体，否则会出现“新版蒸馏、旧版用户确认”的混合来源。
    row.index_version = (row.index_version or 0) + 1
    row.index_status = "PENDING" if draft.type == MemoryType.FACT else "NOT_REQUIRED"
    row.index_retry_count = 0
    row.next_retry_at = None
    row.text = normalize_text(draft.text)
    row.subject_uids = list(draft.subject_uids)
    row.primary_subject_uid = draft.primary_subject_uid
    row.graph_rev = draft.graph_rev
    row.confidence = draft.confidence
    row.trust = draft.trust.value
    row.source_conversation_id = draft.source_conversation_id
    row.source_turn_no = draft.source_turn_no
    row.expires_at = draft.expires_at
    row.status = MemoryStatus.ACTIVE.value
    row.superseded_by = None


def preference_slot(text: str) -> str | None:
    """只替换单一、可确定的偏好类别。不同话题和补充说明宁可独立保留。"""
    from app.models.profile import is_project_role
    if is_project_role(text):
        return "project_role"
    text = normalize_text(text).rstrip("。！.!")
    if re.search(r"这次|本次|这轮|仅|如果|同时|另外|以及|并且", text):
        return None
    if re.fullmatch(
        r"(?:以后|今后|往后|每次|默认|请|我|希望|喜欢|习惯|偏好|改为|改成|回答时|回复时|都|，| )*"
        r"(?:用|使用|改用|改为)?(?:中文|英文|英语|汉语)(?:回答|回复|输出|讲解)?", text
    ):
        return "language"
    if re.fullmatch(
        r"(?:以后|今后|往后|每次|默认|请|我|希望|喜欢|习惯|偏好|改为|改成|讲解代码时|解释代码时|讲解时|都|，| )*"
        r"(?:先|优先|直接|只|不再|不用|不要|不需要)(?:给我|给出|给|看|展示|显示|讲解|解释|查看)?"
        r"(?:调用链|调用路径|源码|源代码)(?:，?(?:再|直接|不再|改为先)(?:看|讲解|展示|给)?(?:源码|调用链))?", text
    ):
        return "explanation_order"
    return None


async def _is_latest(
    s: AsyncSession, user_id: int, project_id: int, draft: MemoryDraft, prior: list[Memory],
) -> bool:
    """不能以蒸馏时间判断哪一条偏好更晚。来源缺失时不替代。"""
    new = (draft.source_conversation_id, draft.source_turn_no)
    keys = {(old.source_conversation_id, old.source_turn_no) for old in prior}
    if any(not cid or not no for cid, no in keys | {new}):
        return False
    if all(cid == new[0] for cid, _ in keys):
        return all(new[1] > no for _, no in keys)
    records = (await s.execute(
        select(Turn.conversation_id, Turn.turn_no, Turn.created_at, Turn.id).where(
            Turn.user_id == user_id, Turn.project_id == project_id,
            tuple_(Turn.conversation_id, Turn.turn_no).in_(keys | {new}),
        )
    )).all()
    order = {(cid, no): (created, tid) for cid, no, created, tid in records}
    return new in order and all(k in order and order[new] > order[k] for k in keys)


def _opposite_hashes(text: str) -> set[str]:
    """只识别原文仅差一个否定词的明确矛盾，不通过词重叠率猜测语义。"""
    pairs = re.finditer(r"(?<![不未没])不?(?:会|能|支持|触发|允许|包含|执行|调用|回滚|扣减)", text)
    opposites = set()
    for match in pairs:
        i = match.start()
        opposite = text[:i] + (text[i + 1:] if text[i] == "不" else "不" + text[i:])
        opposites.add(hash_text(opposite))
    return opposites
