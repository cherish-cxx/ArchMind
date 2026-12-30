"""真实 SQL 条件走内存 SQLite，外部向量服务用替身。"""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.config import settings
from app.core.memory import MemoryService
from app.store.memory_repo import MemoryRepo
from app.store.orm import Memory


class LocalDB:
    @asynccontextmanager
    async def session(self):
        with Session(self.engine, expire_on_commit=False) as s:
            @asynccontextmanager
            async def begin():
                with s.begin():
                    yield

            yield SimpleNamespace(
                begin=begin, scalar=AsyncMock(side_effect=s.scalar),
                scalars=AsyncMock(side_effect=s.scalars),
            )


def fact(i, **overrides):
    values = dict(id=i, user_id=1, project_id=7, type="FACT", text=f"current {i}",
                  graph_rev=3, text_hash=str(i), subject_uids=["Order"])
    return Memory(**{**values, **overrides})


@pytest.fixture
def service(monkeypatch):
    monkeypatch.setattr(settings, "memory_enabled", True)
    db = LocalDB()
    db.engine = create_engine("sqlite://")
    Memory.__table__.create(db.engine)
    embed, store = AsyncMock(), AsyncMock()
    embed.embed.return_value = [([0.4], {2: 0.1})]
    store.query.return_value = [
        SimpleNamespace(payload={"memoryId": i, "text": "obsolete", "graphRev": 3}, score=rank)
        for rank, i in enumerate([104, 101, 104, 103], 1)
    ]
    yield MemoryService(MemoryRepo(db), store, embed)
    db.engine.dispose()


async def test_ranked_recall(service):
    with Session(service._repo._db.engine) as s, s.begin():
        s.add_all([fact(101), fact(103, expires_at=datetime(2000, 1, 1)), fact(104)])
    hits = await service.recall(1, 7, "order", graph_rev=3)
    assert [(h.id, h.text, h.score) for h in hits] == [(104, "current 104", 1), (101, "current 101", 2)]
    for rev in [0, None, 4]:
        assert await service.recall(1, 7, "order", graph_rev=rev) == []
    service._repo.mark_used = AsyncMock(side_effect=TimeoutError)
    await service.mark_used([104])
    service._repo.mark_used.assert_awaited_once_with([104])
    service._store.delete_ids.assert_not_called()


async def test_invalid_missing_and_query_error(service):
    with Session(service._repo._db.engine) as s, s.begin():
        s.add_all([fact(101, user_id=9), fact(103, project_id=8), fact(104, status="expired")])
    assert await service.recall(1, 7, "order", graph_rev=3) == []
    service._repo._db.engine.dispose()  # 清空内存库，再查会抛表不存在。
    assert await service.recall(1, 7, "order", graph_rev=3) == []
    service._store.delete_ids.assert_not_called()


async def test_retry_generation_fence(service):
    engine = service._repo._db.engine
    with Session(engine) as s, s.begin():
        s.add(fact(101))
    old = await service._index_repo.claim()
    assert await service._index_repo.claim() is None
    with Session(engine) as s, s.begin():
        row = s.get(Memory, 101)
        row.index_version, row.next_retry_at, row.status = 2, None, "stale"
    await service._sync_one(101)
    await service._index_repo.finish(old, success=True)
    with Session(engine) as s:
        assert s.get(Memory, 101).index_status == "PENDING"
    await service._sync_one(101)
    assert service._store.delete_ids.await_count == 2


async def test_retry_delays_and_revival(service):
    engine = service._repo._db.engine
    with Session(engine) as s, s.begin():
        s.add(fact(101, status="stale"))
    service._store.delete_ids.side_effect = TimeoutError
    for minutes in [1, 5, 30, None]:
        await service._sync_one(101)
        assert await service.recall(1, 7, "order", graph_rev=3) == []
        with Session(engine) as s, s.begin():
            row = s.get(Memory, 101)
            if minutes is None:
                assert row.index_status == "FAILED" and row.next_retry_at is None
            else:
                delta = row.next_retry_at - datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=minutes)
                assert abs(delta.total_seconds()) < 5
                row.next_retry_at = None
    await service._sync_one(101)
    assert service._store.delete_ids.await_count == 4
    with Session(engine) as s, s.begin():
        row = s.get(Memory, 101)
        row.status, row.index_status, row.index_version = "active", "PENDING", 2
    await service.sync_distilled([], {101})
    assert service._store.delete_ids.await_count == 4
    await service._sync_one(101)
    assert service._store.upsert.await_args.args[0][0].payload == {
        "memoryId": 101, "userId": 1, "projectId": 7, "status": "active",
    }


async def test_cancelled_scanner_leaves_reclaimable_job(service):
    engine = service._repo._db.engine
    with Session(engine) as s, s.begin():
        s.add(fact(101))
    entered = asyncio.Event()

    async def block(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    service._repo.expire_due = AsyncMock()
    service._embed.embed.side_effect = block
    task = asyncio.create_task(service.run_indexer())
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert await service._index_repo.claim() is None
    with Session(engine) as s, s.begin():
        row = s.get(Memory, 101)
        assert row.index_status == "PENDING"
        row.next_retry_at = datetime(2000, 1, 1)
    assert (await service._index_repo.claim()).id == 101


async def test_late_delete_requeues_revived_fact(service):
    engine = service._repo._db.engine
    with Session(engine) as s, s.begin():
        s.add(fact(101, status="stale"))
    old_delete = await service._index_repo.claim()
    with Session(engine) as s, s.begin():
        row = s.get(Memory, 101)
        row.index_version, row.next_retry_at, row.status = 2, None, "active"
    await service._sync_one(101)
    await service._index_repo.finish(old_delete, success=True)
    await service._sync_one(101)
    assert service._store.upsert.await_count == 2
    with Session(engine) as s:
        assert s.get(Memory, 101).index_status == "INDEXED"
