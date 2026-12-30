"""R5 持久化集成测试。

**默认跳过**：只在显式设置 `AGENT_TEST_MYSQL=1` 时运行，避免误写生产库。
运行前需要先 `alembic upgrade head`。

    AGENT_TEST_MYSQL=1 .venv/Scripts/python -m pytest tests/test_persistence.py -v

铁律和 `java_alive` 一致：**环境问题不该制造假红** —— 连不上就 skip。
"""

import os
import uuid

import pytest
from sqlalchemy import delete, select, text

from app.models.context import AgentContext
from app.store.db import Database
from app.store.conversation_repo import ConversationRepo, RollbackError
from app.store.orm import ContextSnapshot, Conversation, Turn
from fakes import FakeContextStore

pytestmark = pytest.mark.asyncio

_USER_ID = 2001
_PROJECT_ID = 999_900_001


@pytest.fixture
async def repo():
    if os.getenv("AGENT_TEST_MYSQL") != "1":
        pytest.skip("未设置 AGENT_TEST_MYSQL=1，跳过持久化集成测试")

    db = Database()
    try:
        async with db.session() as s:
            await s.execute(text("SELECT 1"))
            has_table = (await s.execute(text(
                "SELECT COUNT(*) FROM information_schema.tables "
                "WHERE table_schema = DATABASE() AND table_name = 'agent_turn'"
            ))).scalar_one()
    except Exception as e:  # noqa: BLE001
        await db.aclose()
        pytest.skip(f"MySQL 不可达或未迁移：{e}")

    if not has_table:
        await db.aclose()
        pytest.skip("agent_turn 不存在，先跑 alembic upgrade head")

    r = ConversationRepo(db)
    try:
        yield r
    finally:
        async with db.session() as s:
            async with s.begin():
                await s.execute(delete(Conversation).where(
                    Conversation.project_id == _PROJECT_ID
                ))
        await r.aclose()


def _ctx(cid: str) -> AgentContext:
    return AgentContext(conversation_id=cid, project_id=_PROJECT_ID)


async def test_turn_no_is_contiguous_and_context_round_trips(repo):
    cid = f"c_test_{uuid.uuid4().hex[:8]}"

    ctx = _ctx(cid)
    ctx.begin_turn("第一个问题")
    ctx.append_answer("第一个回答")
    ctx.finish_turn("OK", 12)
    assert await repo.commit_turn(ctx, _USER_ID, _PROJECT_ID) == 1

    ctx.begin_turn("第二个问题")
    ctx.append_answer("第二个回答")
    ctx.finish_turn("OK", 9)
    assert await repo.commit_turn(ctx, _USER_ID, _PROJECT_ID) == 2

    loaded = await repo.load_context(_USER_ID, _PROJECT_ID, cid)
    assert loaded is not None
    users = [m.content for m in loaded.messages if m.role.value == "user"]
    assert users == ["第一个问题", "第二个问题"]
    assert loaded.budget.turns == 2


async def test_cross_tenant_read_returns_none(repo):
    cid = f"c_test_{uuid.uuid4().hex[:8]}"
    ctx = _ctx(cid)
    ctx.begin_turn("私有问题")
    ctx.finish_turn("OK", 1)
    await repo.commit_turn(ctx, _USER_ID, _PROJECT_ID)

    assert await repo.load_context(_USER_ID + 1, _PROJECT_ID, cid) is None
    assert await repo.load_context(_USER_ID, _PROJECT_ID + 1, cid) is None


async def test_commit_to_foreign_conversation_is_forbidden(repo):
    from app.store.conversation_repo import ConversationForbidden

    cid = f"c_test_{uuid.uuid4().hex[:8]}"
    ctx = _ctx(cid)
    ctx.begin_turn("A 的问题")
    ctx.finish_turn("OK", 1)
    await repo.commit_turn(ctx, _USER_ID, _PROJECT_ID)

    other = _ctx(cid)
    other.begin_turn("B 想写进 A 的会话")
    other.finish_turn("OK", 1)
    with pytest.raises(ConversationForbidden):
        await repo.commit_turn(other, _USER_ID + 1, _PROJECT_ID)


async def test_context_table_stores_one_row_per_turn(repo):
    cid = f"c_test_{uuid.uuid4().hex[:8]}"
    # 同一会话直接向快照表插 turn 1、turn 2 两行 —— 旧表 PK=conversation_id 只放得下一行
    async with repo._db.session() as s:
        async with s.begin():
            # FK：快照行引用 agent_conversation，必须先建会话行再插快照
            s.add(Conversation(id=cid, user_id=_USER_ID, project_id=_PROJECT_ID, turn_count=0))
            await s.flush()
            s.add(ContextSnapshot(
                conversation_id=cid, turn_no=1, user_id=_USER_ID,
                project_id=_PROJECT_ID, parent_turn_no=None,
                snapshot_source="input", snapshot_ts="2026-12-15T00:00:00+00:00",
                state_json={"n": 1},
            ))
            s.add(ContextSnapshot(
                conversation_id=cid, turn_no=2, user_id=_USER_ID,
                project_id=_PROJECT_ID, parent_turn_no=1,
                snapshot_source="loop", snapshot_ts="2026-12-15T00:00:01+00:00",
                state_json={"n": 2},
            ))
        rows = (await s.execute(
            select(ContextSnapshot.state_json).where(ContextSnapshot.conversation_id == cid)
        )).scalars().all()
    assert len(rows) == 2


async def test_duplicate_snapshot_turn_raises(repo):
    cid = f"c_test_{uuid.uuid4().hex[:8]}"
    async with repo._db.session() as s:
        async with s.begin():
            # FK：先建会话行
            s.add(Conversation(id=cid, user_id=_USER_ID, project_id=_PROJECT_ID, turn_count=0))
            await s.flush()
            s.add(ContextSnapshot(
                conversation_id=cid, turn_no=5, user_id=_USER_ID,
                project_id=_PROJECT_ID, parent_turn_no=None,
                snapshot_source="loop", snapshot_ts="2026-12-15T00:00:00+00:00",
                state_json={"n": 1},
            ))
    # 另开事务再插同轮：必须由数据库复合主键兜底拒绝
    async with repo._db.session() as s:
        with pytest.raises(Exception):    # IntegrityError
            s.add(ContextSnapshot(
                conversation_id=cid, turn_no=5, user_id=_USER_ID,
                project_id=_PROJECT_ID, parent_turn_no=None,
                snapshot_source="loop", snapshot_ts="2026-12-15T00:00:01+00:00",
                state_json={"n": 2},
            ))
            await s.flush()


async def test_commit_appends_snapshot_row_and_loads_latest(repo):
    cid = f"c_test_{uuid.uuid4().hex[:8]}"
    ctx = _ctx(cid)
    for i, q in enumerate(["问题一", "问题二", "问题三"], start=1):
        ctx.begin_turn(q); ctx.append_answer(f"答{i}"); ctx.finish_turn("OK", 1)
        assert await repo.commit_turn(ctx, _USER_ID, _PROJECT_ID) == i

    loaded = await repo.load_context(_USER_ID, _PROJECT_ID, cid)
    assert loaded is not None and loaded.budget.turns == 3
    users = [m.content for m in loaded.messages if m.role.value == "user"]
    assert users == ["问题一", "问题二", "问题三"]

    # 任意轮可单独读（时间旅行的读侧）
    snap2 = await repo.load_snapshot(_USER_ID, _PROJECT_ID, cid, 2)
    assert snap2 is not None
    assert [m.content for m in snap2.messages if m.role.value == "user"] == ["问题一", "问题二"]
    assert await repo.load_snapshot(_USER_ID, _PROJECT_ID, cid, 99) is None


async def test_rollback_to_forks_and_keeps_old_branch(repo):
    cid = f"c_test_{uuid.uuid4().hex[:8]}"
    ctx = _ctx(cid)
    for q in ["问题一", "问题二", "问题三"]:
        ctx.begin_turn(q); ctx.append_answer(f"答: {q}"); ctx.finish_turn("OK", 1)
        await repo.commit_turn(ctx, _USER_ID, _PROJECT_ID)
    # 回滚到第 2 轮
    fork = await repo.rollback_to(_USER_ID, _PROJECT_ID, cid, 2)
    assert fork.budget.turns == 4                     # 新 fork 行拿新 turn_no
    assert fork.messages[-1].content == "答: 问题二"    # 状态还原到第 2 轮轮末
    # 旧分支第 3 轮快照仍在（LangGraph time travel 语义：不删历史）
    snap3 = await repo.load_snapshot(_USER_ID, _PROJECT_ID, cid, 3)
    assert snap3 is not None
    assert snap3.budget.turns == 3
    # 最新 head 是 fork 行
    latest = await repo.load_context(_USER_ID, _PROJECT_ID, cid)
    assert latest.budget.turns == 4
    assert [m.content for m in latest.messages if m.role.value == "user"] == ["问题一", "问题二"]


async def test_rollback_unknown_turn_raises(repo):
    cid = f"c_test_{uuid.uuid4().hex[:8]}"
    ctx = _ctx(cid)
    ctx.begin_turn("一问"); ctx.finish_turn("OK", 1)
    await repo.commit_turn(ctx, _USER_ID, _PROJECT_ID)
    with pytest.raises(RollbackError) as exc:
        await repo.rollback_to(_USER_ID, _PROJECT_ID, cid, 7)
    assert exc.value.reason == "unknown_turn"


async def test_rollback_to_current_turn_raises(repo):
    cid = f"c_test_{uuid.uuid4().hex[:8]}"
    ctx = _ctx(cid)
    for i in range(2):
        ctx.begin_turn(f"q{i}"); ctx.finish_turn("OK", 1)
        await repo.commit_turn(ctx, _USER_ID, _PROJECT_ID)
    with pytest.raises(RollbackError) as exc:
        await repo.rollback_to(_USER_ID, _PROJECT_ID, cid, 2)  # 回退对象就是当前 → 幂等防重
    assert exc.value.reason == "is_current"


async def test_fork_from_old_branch_remains_usable(repo):
    cid = f"c_test_{uuid.uuid4().hex[:8]}"
    ctx = _ctx(cid)
    for q in ["问题一", "问题二", "问题三"]:
        ctx.begin_turn(q); ctx.append_answer(f"答: {q}"); ctx.finish_turn("OK", 1)
        await repo.commit_turn(ctx, _USER_ID, _PROJECT_ID)

    # 从第 1 轮 fork 新分支（新 head = turn 4，parent=1）
    fork1 = await repo.rollback_to(_USER_ID, _PROJECT_ID, cid, 1)
    assert fork1.budget.turns == 4
    # 在新分支上继续一问 → turn 5（parent=4）
    fork1.begin_turn("新分支问题"); fork1.append_answer("新分支答"); fork1.finish_turn("OK", 1)
    assert await repo.commit_turn(fork1, _USER_ID, _PROJECT_ID) == 5

    # 旧分支还在：从旧分支第 3 轮再 fork → turn 6（parent=3）
    fork2 = await repo.rollback_to(_USER_ID, _PROJECT_ID, cid, 3)
    assert fork2.budget.turns == 6
    assert fork2.messages[-1].content == "答: 问题三"     # 状态回到旧分支第 3 轮末
    # 两条线（旧 1-2-3、新 1-4-5、再 fork 1-2-3-6）的快照全在
    assert await repo.load_snapshot(_USER_ID, _PROJECT_ID, cid, 4) is not None
    assert await repo.load_snapshot(_USER_ID, _PROJECT_ID, cid, 5) is not None
    latest = await repo.load_context(_USER_ID, _PROJECT_ID, cid)
    assert latest.budget.turns == 6


async def test_commit_on_legacy_conversation_without_snapshots_starts_input(repo):
    cid = f"c_test_{uuid.uuid4().hex[:8]}"
    # 迁移 0003 后旧会话行保留 turn_count=5，但新表零快照行
    async with repo._db.session() as s:
        async with s.begin():
            s.add(Conversation(
                id=cid, user_id=_USER_ID, project_id=_PROJECT_ID, turn_count=5,
            ))
    ctx = _ctx(cid)
    ctx.begin_turn("迁移后第一问"); ctx.append_answer("第一答"); ctx.finish_turn("OK", 1)
    assert await repo.commit_turn(ctx, _USER_ID, _PROJECT_ID) == 6

    async with repo._db.session() as s:
        row = (await s.execute(
            select(ContextSnapshot)
            .where(ContextSnapshot.conversation_id == cid, ContextSnapshot.turn_no == 6)
        )).scalar_one()
    assert row.parent_turn_no is None
    assert row.snapshot_source == "input"


async def test_rollback_refreshes_redis(repo):
    cid = f"c_test_{uuid.uuid4().hex[:8]}"
    ctx = _ctx(cid)
    for q in ["问题一", "问题二", "问题三"]:
        ctx.begin_turn(q); ctx.append_answer(f"答: {q}"); ctx.finish_turn("OK", 1)
        await repo.commit_turn(ctx, _USER_ID, _PROJECT_ID)

    # Redis 层用假 ContextStore；塞一个 rollback 前的旧 ctx（第 1 轮末）模拟不同步
    cs = FakeContextStore()
    stale = await repo.load_snapshot(_USER_ID, _PROJECT_ID, cid, 1)
    assert stale is not None                  # 第 1 轮快照存在
    await cs.save(stale)
    assert cs.peek(_PROJECT_ID, cid).budget.turns == 1   # Redis 此刻是旧 head

    from app.store.conversation_store import ConversationStore
    store = ConversationStore(context_store=cs, repo=repo)   # 参数名见 conversation_store.py:25
    forked = await store.rollback(_USER_ID, _PROJECT_ID, cid, 1)
    assert forked.budget.turns == 4           # 新 fork 行拿新 turn_no
    got = await cs.load_or_none(_USER_ID, _PROJECT_ID, cid)
    assert got is not None and got.budget.turns == 4   # Redis 已是 fork head，不再是 stale


async def test_load_turns_follows_head_lineage(repo):
    cid = f"c_test_{uuid.uuid4().hex[:8]}"
    ctx = _ctx(cid)
    for q in ["问题一", "问题二", "问题三"]:
        ctx.begin_turn(q); ctx.append_answer(f"答: {q}"); ctx.finish_turn("OK", 1)
        await repo.commit_turn(ctx, _USER_ID, _PROJECT_ID)

    fork = await repo.rollback_to(_USER_ID, _PROJECT_ID, cid, 1)    # head=4, parent=1
    fork.begin_turn("新分支问题"); fork.append_answer("新分支答"); fork.finish_turn("OK", 1)
    await repo.commit_turn(fork, _USER_ID, _PROJECT_ID)            # turn 5, parent=4

    turns = await repo.load_turns(_USER_ID, _PROJECT_ID, cid)
    assert [t.turn_no for t in turns] == [1, 5]     # 活跃线：1 → fork 4 → 5

    batch = await repo.load_undistilled_turns(_USER_ID, _PROJECT_ID, cid, limit=2)
    assert [t.turn_no for t in batch] == [1, 5]
    assert await repo.mark_turns_distilled([t.id for t in batch]) == 2
    assert await repo.load_undistilled_turns(_USER_ID, _PROJECT_ID, cid) == []

    # 旧分支流水仍在库（没删、没改 status）
    from sqlalchemy import select
    async with repo._db.session() as s:
        nos = (await s.execute(
            select(Turn.turn_no).where(Turn.conversation_id == cid).order_by(Turn.turn_no)
        )).scalars().all()
    assert list(nos) == [1, 2, 3, 5]

    # 旧分支还能继续用：从旧分支第 3 轮再 fork → head=6；活跃线变 1,2,3
    await repo.rollback_to(_USER_ID, _PROJECT_ID, cid, 3)
    turns = await repo.load_turns(_USER_ID, _PROJECT_ID, cid)
    assert [t.turn_no for t in turns] == [1, 2, 3]
    batch = await repo.load_undistilled_turns(_USER_ID, _PROJECT_ID, cid)
    assert [t.turn_no for t in batch] == [2, 3]


async def test_load_stale_redis_refreshes_from_mysql(repo):
    cid = f"c_test_{uuid.uuid4().hex[:8]}"
    ctx = _ctx(cid)
    for q in ["问题一", "问题二", "问题三"]:
        ctx.begin_turn(q); ctx.finish_turn("OK", 1)
        await repo.commit_turn(ctx, _USER_ID, _PROJECT_ID)

    cs = FakeContextStore()
    stale = await repo.load_snapshot(_USER_ID, _PROJECT_ID, cid, 1)   # 第 1 轮末
    assert stale is not None
    await cs.save(stale)                       # Redis 落后：只有 1 轮
    assert cs.peek(_PROJECT_ID, cid).budget.turns == 1

    from app.store.conversation_store import ConversationStore
    store = ConversationStore(context_store=cs, repo=repo)
    got = await store.load_or_none(_USER_ID, _PROJECT_ID, cid)
    assert got is not None and got.budget.turns == 3   # 对齐到 MySQL 最新 3 轮
    assert cs.peek(_PROJECT_ID, cid).budget.turns == 3   # 且回填进 Redis


@pytest.mark.parametrize("failure", ["savepoint", "outer", "cancel", "redis", "ignored"])
async def test_explicit_commit_publication_boundary(monkeypatch, failure):
    import asyncio
    from unittest.mock import AsyncMock, MagicMock

    from app.models.memory import MemoryDraft, MemoryTrust, MemoryType
    from app.store.conversation_store import ConversationStore
    from app.store.memory_repo import MemoryRepo

    db, session, cache = MagicMock(), MagicMock(), AsyncMock()
    db.session.return_value.__aenter__.return_value = session
    session.execute = AsyncMock()
    session.execute.return_value = MagicMock(**{"scalar_one_or_none.return_value": None})
    session.flush = AsyncMock()
    save = AsyncMock(return_value=(None, "ignored" if failure == "ignored" else "inserted"))
    monkeypatch.setattr(MemoryRepo, "upsert_in_session", save)
    if failure == "savepoint":
        save.side_effect = ValueError("recoverable")
    if failure == "outer":
        session.begin.return_value.__aexit__.side_effect = RuntimeError("commit failed")
    if failure == "cancel":
        save.side_effect = asyncio.CancelledError()
    if failure == "redis":
        cache.save.side_effect = TimeoutError()
    ctx = _ctx("c_test")
    ctx.begin_turn("记住 订单走缓存")
    ctx.append_answer("回答")
    ctx.turn.answer_message = "回答"
    ctx.turn.memory_draft = MemoryDraft(
        type=MemoryType.FACT, text="订单走缓存", trust=MemoryTrust.EXPLICIT,
    )
    store = ConversationStore(cache, ConversationRepo(db))
    if failure == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await store.commit_turn(ctx, _USER_ID, _PROJECT_ID)
        assert session.begin.return_value.__aexit__.await_args.args[0] is asyncio.CancelledError
    else:
        assert await store.commit_turn(ctx, _USER_ID, _PROJECT_ID) == (failure != "outer")
    if failure == "savepoint":
        assert session.begin_nested.return_value.__aexit__.await_args.args[0] is ValueError
    assert cache.save.await_count == int(failure not in {"outer", "cancel"})
    assert ctx.turn.answer_message == ctx.messages[-1].content
    assert ("已保存" in ctx.turn.answer_message) == (failure == "redis")


@pytest.mark.parametrize("failure", ["savepoint", "outer", "cancel"])
async def test_mysql_explicit_failures_leave_no_orphan_memory(repo, monkeypatch, failure):
    import asyncio
    from unittest.mock import AsyncMock

    from app.models.memory import MemoryDraft, MemoryTrust, MemoryType
    from app.store.conversation_store import ConversationStore
    from app.store.memory_repo import MemoryRepo
    from app.store.orm import Memory

    cid = "c_test_" + uuid.uuid4().hex
    ctx = _ctx(cid)
    ctx.begin_turn(f"记住 {cid} 走缓存")
    ctx.append_answer("回答")
    ctx.turn.answer_message = "回答"
    ctx.turn.memory_draft = MemoryDraft(
        type=MemoryType.FACT, text=f"{cid} 走缓存", trust=MemoryTrust.EXPLICIT,
    )
    upsert = MemoryRepo.upsert_in_session
    flushed = False

    async def inject(*args, **kwargs):
        nonlocal flushed
        result = await upsert(*args, **kwargs)
        flushed = True
        if failure == "savepoint":
            raise ValueError("after memory insert")
        if failure == "cancel":
            raise asyncio.CancelledError()
        return result

    monkeypatch.setattr(MemoryRepo, "upsert_in_session", staticmethod(inject))
    if failure == "outer":
        # 序列化快照时失败，保存点已经释放。
        def fail_snapshot(*args, **kwargs):
            raise ValueError("snapshot failed")
        monkeypatch.setattr(AgentContext, "model_dump", fail_snapshot)

    store = ConversationStore(AsyncMock(), repo)
    try:
        if failure == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await store.commit_turn(ctx, _USER_ID, _PROJECT_ID)
        else:
            assert await store.commit_turn(ctx, _USER_ID, _PROJECT_ID) == (failure == "savepoint")
        assert flushed and ctx.turn.answer_message == "回答"
        async with repo.database.session() as s:
            assert (await s.scalar(select(Memory.id).where(Memory.source_conversation_id == cid))) is None
            answer = await s.scalar(select(Turn.answer_message).where(Turn.conversation_id == cid))
            assert answer == ("回答" if failure == "savepoint" else None)
    finally:
        async with repo.database.session() as s, s.begin():
            await s.execute(delete(Memory).where(Memory.source_conversation_id == cid))


async def test_mysql_explicit_profile_with_real_turn(repo, monkeypatch):
    from app.config import settings
    from app.core.turn_support import stage_explicit
    from app.store.orm import UserProfile
    from app.store.profile_repo import load_profile
    from fakes import FakeMemory

    monkeypatch.setattr(settings, "memory_enabled", True)
    uid = uuid.uuid4().int % (2**60) + 10**12
    ctx = _ctx("c_test_" + uuid.uuid4().hex)
    try:
        for number, message in enumerate(["记住我是学生", "记住以后先给源码"], 1):
            ctx.begin_turn(message)
            ctx.append_answer("回答")
            ctx.turn.answer_message = "回答"
            stage_explicit(ctx, message, 0, FakeMemory())
            ctx.finish_turn("OK", 12)
            assert await repo.commit_turn(ctx, uid, _PROJECT_ID) == number
            assert "已保存" in ctx.turn.answer_message
        async with repo.database.session() as s:
            row = await s.scalar(select(UserProfile).where(UserProfile.user_id == uid))
            assert row.sources_json["role"]["turnNo"] == 1
            other = await load_profile(s, uid, _PROJECT_ID + 1)
            assert "我是学生" in other and "先给源码" not in other
            assert "先给源码" in await load_profile(s, uid, _PROJECT_ID)
    finally:
        from app.store.orm import Memory
        async with repo.database.session() as s, s.begin():
            await s.execute(delete(UserProfile).where(UserProfile.user_id == uid))
            await s.execute(delete(Memory).where(Memory.user_id == uid, Memory.project_id == _PROJECT_ID))
