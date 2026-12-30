"""4B 蒸馏批次。模型推理前先读，返回后重新锁会话并原子结算。"""

from dataclasses import dataclass, field
from datetime import timedelta

from sqlalchemy import func, select, update

from app.models.memory import MemoryDraft, MemoryStatus
from app.models.profile import ProfileUpdate
from app.store.profile_repo import merge_profile
from app.store.conversation_repo import ConversationRepo
from app.store.memory_repo import MemoryRepo
from app.store.orm import Conversation, Memory, Turn


@dataclass(frozen=True)
class DistillBatch:
    user_id: int
    project_id: int
    conversation_id: str
    head: int
    turns: tuple[Turn, ...]


@dataclass
class IndexChanges:
    rows: list[Memory] = field(default_factory=list)
    invalidated_ids: set[int] = field(default_factory=set)


def _head_query(user_id: int, project_id: int, conversation_id: str):
    return select(Conversation.turn_count).where(
        Conversation.id == conversation_id,
        Conversation.user_id == user_id,
        Conversation.project_id == project_id,
    )


class DistillationRepo:
    def __init__(self, conversations: ConversationRepo) -> None:
        self._conversations = conversations

    async def read_batch(
        self, user_id: int, project_id: int, conversation_id: str, *,
        limit: int, idle_minutes: int
    ) -> DistillBatch | None:
        owner = (user_id, project_id, conversation_id)
        async with self._conversations.database.session() as s:
            # 排队期间用户可能继续提问或回滚，不能沿用扫描时的空闲判断。
            now = (await s.execute(select(func.now()))).scalar_one()
            query = _head_query(*owner).where(
                Conversation.updated_at < now - timedelta(minutes=idle_minutes)
            )
            head = (await s.execute(query)).scalar_one_or_none()
            if head is None:
                return None
            turns = await self._conversations.undistilled_in_session(s, *owner, limit=limit)
            return DistillBatch(*owner, head, tuple(turns)) if turns else None

    async def commit_batch(
        self, batch: DistillBatch, drafts: list[MemoryDraft],
        updates: list[ProfileUpdate] | None = None,
    ) -> IndexChanges | None:
        """None 表示本批过时。合法空结果及短会话跳过也必须走相同的复核。"""
        uid, pid, cid = batch.user_id, batch.project_id, batch.conversation_id
        ids = [t.id for t in batch.turns]
        if not ids:
            return None

        changes = IndexChanges()
        written: dict[int, Memory] = {}
        async with self._conversations.database.session() as s, s.begin():
            # 与 commit_turn / rollback_to 使用同一把行锁。等锁后再读流水，
            # 防止另一个 worker 已经消费了同一批，但 head 没有变化。
            head = (await s.execute(
                _head_query(uid, pid, cid).with_for_update()
            )).scalar_one_or_none()
            if head != batch.head:
                return None

            current = await self._conversations.undistilled_in_session(
                s, uid, pid, cid, limit=len(ids)
            )
            if [t.id for t in current] != ids:
                return None
            sources = {t.turn_no for t in current}
            for draft in drafts:
                if draft.source_conversation_id != cid or draft.source_turn_no not in sources:
                    raise ValueError("记忆来源不属于当前批次")
                row, action = await MemoryRepo.upsert_in_session(
                    s, uid, pid, draft, invalidated_ids=changes.invalidated_ids
                )
                if action != "ignored":
                    written[row.id] = row

            if updates:
                if any(item.source_turn_no not in sources for item in updates):
                    raise ValueError("画像来源不属于当前批次")
                await merge_profile(s, uid, pid, cid, updates, {t.turn_no: t.id for t in current})

            result = await s.execute(
                update(Turn).where(
                    Turn.user_id == uid, Turn.project_id == pid,
                    Turn.conversation_id == cid, Turn.id.in_(ids),
                    Turn.status == "ACTIVE", Turn.outcome != "NAVIGATE",
                    Turn.memory_distilled_at.is_(None),
                ).values(memory_distilled_at=func.now(3))
            )
            if result.rowcount != len(ids):
                raise RuntimeError("待蒸馏流水发生变化，回滚整批")

            # 同批可能先新增再被后面的偏好替代，只同步最终状态。
            changes.rows = [r for r in written.values() if r.status == MemoryStatus.ACTIVE]
            changes.invalidated_ids.difference_update(r.id for r in changes.rows)
        return changes
