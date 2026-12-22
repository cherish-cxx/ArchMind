"""4A 回滚与选轮。"""

from datetime import timedelta

import pytest
from sqlalchemy import delete, func, select, update

from app.models.context import AgentContext
from app.store.conversation_repo import ConversationRepo
from app.store.orm import ContextSnapshot, Conversation, Turn
from distill_db import sqlite_db  # noqa: F401


async def forked(repo, cid):
    ctx = AgentContext(conversation_id=cid, project_id=7)
    for no in (1, 2, 3, 5):
        if no == 5:
            ctx = await repo.rollback_to(1, 7, cid, 1)
        ctx.begin_turn(f"q{no}")
        ctx.append_answer(f"a{no}")
        ctx.finish_turn("OK", 1)
        await repo.commit_turn(ctx, 1, 7)


async def test_filter_before_limit_and_restore_old_path(sqlite_db):
    repo = ConversationRepo(sqlite_db)
    await forked(repo, "a")
    batch = await repo.load_undistilled_turns(1, 7, "a", limit=2)
    assert [t.turn_no for t in batch] == [1, 5]
    messages = await repo.load_recent_messages(1, 7, "a", limit_turns=2)
    assert [m["content"] for m in messages if m["role"] == "user"] == ["q1", "q5"]
    assert await repo.load_undistilled_turns(2, 7, "a") == []
    assert await repo.load_undistilled_turns(1, 8, "a") == []
    await repo.mark_turns_distilled([t.id for t in batch])
    assert await repo.load_undistilled_turns(1, 7, "a") == []
    await repo.rollback_to(1, 7, "a", 3)
    batch = await repo.load_undistilled_turns(1, 7, "a")
    assert [t.turn_no for t in batch] == [2, 3]


async def age(s, minutes=60):
    now = (await s.execute(select(func.now()))).scalar_one()
    await s.execute(update(Conversation).values(updated_at=now - timedelta(minutes=minutes)))
    return now


async def test_skips_old_only_pages_and_counts_eligible_sessions(sqlite_db, monkeypatch):
    # 同一时间戳跨页，验证游标带会话 id，不因时间相同而跳过。
    monkeypatch.setattr("app.store.conversation_repo._SCAN_PAGE_SIZE", 5)
    repo = ConversationRepo(sqlite_db)
    for idx in range(12):
        await forked(repo, f"a{idx:02}")
    async with sqlite_db.session() as s, s.begin():
        now = await age(s)
        await s.execute(update(Turn).where(
            Turn.turn_no.in_([1, 5]), Turn.conversation_id < "a10",
        ).values(memory_distilled_at=now))
    assert await repo.idle_conversations_for_distill(30, limit=1) == [("a10", 1, 7)]
    assert await repo.idle_conversations_for_distill(30) == [("a10", 1, 7), ("a11", 1, 7)]
    # 旧路径的待处理流水一直保留。切回旧路径后从 fork 重新计算空闲时间。
    await repo.rollback_to(1, 7, "a00", 3)
    assert ("a00", 1, 7) not in await repo.idle_conversations_for_distill(30)
    async with sqlite_db.session() as s, s.begin():
        await age(s)
    assert ("a00", 1, 7) in await repo.idle_conversations_for_distill(30)


async def test_age_floor_navigation_and_status_on_active_path(sqlite_db):
    repo = ConversationRepo(sqlite_db)
    await forked(repo, "a")
    async with sqlite_db.session() as s, s.begin():
        now = await age(s)
        await s.execute(update(Turn).where(Turn.turn_no == 5).values(outcome="NAVIGATE"))
        await s.execute(update(Turn).where(Turn.turn_no == 1).values(
            created_at=now - timedelta(days=8),
        ))
    assert await repo.idle_conversations_for_distill(30) == []
    async with sqlite_db.session() as s, s.begin():
        await s.execute(update(Turn).where(Turn.turn_no == 1).values(
            created_at=now - timedelta(hours=2), status="STALE",
        ))
    assert await repo.load_undistilled_turns(1, 7, "a") == []
    assert await repo.idle_conversations_for_distill(30) == []


@pytest.mark.parametrize("bad_parent", [999, 5])
async def test_broken_chain_fails_closed(sqlite_db, bad_parent, caplog):
    repo = ConversationRepo(sqlite_db)
    await forked(repo, "a")
    async with sqlite_db.session() as s, s.begin():
        await age(s)
        await s.execute(update(ContextSnapshot).where(
            ContextSnapshot.turn_no == 4,
        ).values(parent_turn_no=bad_parent))
    assert await repo.idle_conversations_for_distill(30) == []
    assert "invalid_chains=1" in caplog.text
    assert await repo.load_undistilled_turns(1, 7, "a") == []
    assert await repo.load_recent_messages(1, 7, "a") == []


async def test_no_snapshots_uses_legacy_path(sqlite_db):
    repo = ConversationRepo(sqlite_db)
    await forked(repo, "a")
    async with sqlite_db.session() as s, s.begin():
        await age(s)
        await s.execute(delete(ContextSnapshot))
    assert await repo.idle_conversations_for_distill(30) == [("a", 1, 7)]
    turns = await repo.load_undistilled_turns(1, 7, "a")
    assert [t.turn_no for t in turns] == [1, 2, 3, 5]
