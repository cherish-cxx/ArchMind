"""记忆向量的候选回查与限时领取。每次外部调用前后分别开短事务。"""

from datetime import datetime, timedelta, timezone

from sqlalchemy import func, or_, select

from app.models.memory import MemoryScope, MemoryStatus, MemoryType
from app.store.db import Database
from app.store.orm import Memory

_RETRY_MINUTES = (1, 5, 30)


def _now() -> datetime:
    # 租期也用作领取凭证，精度匹配 MySQL DATETIME(3)。
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    return now.replace(microsecond=now.microsecond // 1000 * 1000)


class IndexRepo:
    def __init__(self, db: Database):
        self._db = db

    async def active_facts(
        self, user_id: int, project_id: int, ids: list[int], graph_rev: int,
    ) -> list[Memory]:
        async with self._db.session() as s:
            return list(await s.scalars(select(Memory).where(
                Memory.id.in_(ids),
                Memory.user_id == user_id, Memory.project_id == project_id,
                Memory.scope == MemoryScope.PROJECT,
                Memory.type == MemoryType.FACT, Memory.status == MemoryStatus.ACTIVE,
                Memory.graph_rev == graph_rev,
                or_(Memory.expires_at.is_(None), Memory.expires_at > func.now(3)),
            )))

    async def claim(self, memory_id: int | None = None) -> Memory | None:
        now = _now()
        stmt = select(Memory).where(
            Memory.index_status == "PENDING",
            or_(Memory.next_retry_at.is_(None), Memory.next_retry_at <= now),
        )
        if memory_id is not None:
            stmt = stmt.where(Memory.id == memory_id)
        async with self._db.session() as s, s.begin():
            row = await s.scalar(stmt.order_by(Memory.next_retry_at, Memory.id)
                                 .limit(1).with_for_update(skip_locked=True))
            if row is not None:
                row.next_retry_at = now + timedelta(minutes=2)
            return row

    async def finish(self, job: Memory, *, success: bool) -> bool:
        """锁定当前版本再结算。返回 True 仅表示已领取行被物理删除，须清点。"""
        async with self._db.session() as s, s.begin():
            row = await s.scalar(select(Memory).where(Memory.id == job.id).with_for_update())
            if row is None:
                return True
            if row.index_version != job.index_version:
                # 旧任务可能最后才完成（包括超时），即使新版已同步也要修复。
                # 新版已在排队或执行时，其后续结果可能先于本次旧写，撤销租约再排。
                row.index_status = "PENDING"
                row.next_retry_at = None
                return False
            if row.index_status != "PENDING" or row.next_retry_at != job.next_retry_at:
                return False
            row.next_retry_at = None
            if success:
                row.index_status = "INDEXED" if row.status == MemoryStatus.ACTIVE else "NOT_REQUIRED"
                row.index_retry_count = 0
            elif row.index_retry_count < len(_RETRY_MINUTES):
                minutes = _RETRY_MINUTES[row.index_retry_count]
                row.next_retry_at = _now() + timedelta(minutes=minutes)
                row.index_retry_count += 1
            else:
                row.index_status = "FAILED"
            return False
