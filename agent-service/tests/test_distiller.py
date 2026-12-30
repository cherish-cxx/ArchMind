"""用真实仓库验证蒸馏边界。开启 AGENT_TEST_MYSQL 后另跑 InnoDB 行锁测试。"""

import asyncio
import json
import os
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import delete, func, select, update

from app.config import settings
from app.core.distiller import MemoryDistiller
from app.core.llm import LLMTransportError
from app.core.memory import MemoryService
from app.models.context import AgentContext
from app.models.memory import MemoryDraft, MemoryTrust, MemoryType
from app.store.conversation_repo import ConversationRepo
from app.store.db import Database
from app.store.memory_repo import MemoryRepo
from app.store.orm import Conversation, Memory, Turn
from distill_db import sqlite_db  # noqa: F401


QUESTIONS = ("以后先给调用链", "以后默认使用中文回答")
VALID = json.dumps({"memories": [
    {"type": "PREFERENCE", "text": q, "sourceTurnNo": n}
    for n, q in enumerate(QUESTIONS, 1)
]})


@pytest.fixture(params=["sqlite", "mysql"] if os.getenv("AGENT_TEST_MYSQL") == "1" else ["sqlite"])
async def case(request, sqlite_db, monkeypatch):
    db = Database() if request.param == "mysql" else sqlite_db
    repo = ConversationRepo(db)
    cid, pid = uuid4().hex, uuid4().int % 10**9 + 10**9
    monkeypatch.setattr(settings, "memory_enabled", True)
    monkeypatch.setattr(settings, "memory_settle_idle_minutes", 30)
    monkeypatch.setattr(settings, "memory_settle_min_turns", 2)
    ctx = AgentContext(conversation_id=cid, project_id=pid)
    try:
        for question in QUESTIONS:
            ctx.begin_turn(question)
            ctx.append_answer("好的")
            ctx.finish_turn("OK", 1)
            await repo.commit_turn(ctx, 1, pid)
        await make_idle(db, cid)
        repo.idle_conversations_for_distill = AsyncMock(return_value=[(cid, 1, pid)])
        memory, llm, redis = AsyncMock(), AsyncMock(), AsyncMock()
        llm.complete.return_value = SimpleNamespace(text=VALID)
        redis.set.return_value = True
        distiller = MemoryDistiller(repo, memory, llm, redis)
        yield SimpleNamespace(
            db=db, repo=repo, cid=cid, pid=pid, memory=memory,
            llm=llm, redis=redis, distiller=distiller,
        )
    finally:
        if request.param == "mysql":
            async with db.session() as s, s.begin():
                await s.execute(delete(Memory).where(Memory.source_conversation_id == cid))
                await s.execute(delete(Conversation).where(Conversation.id == cid))
            await db.aclose()


async def make_idle(db, cid):
    async with db.session() as s, s.begin():
        now = (await s.execute(select(func.now()))).scalar_one()
        await s.execute(update(Conversation).where(Conversation.id == cid).values(
            updated_at=now - timedelta(minutes=settings.memory_settle_idle_minutes + 1)
        ))


async def state(case):
    async with case.db.session() as s:
        rows = (await s.execute(select(Memory).where(
            Memory.source_conversation_id == case.cid, Memory.status == "active"
        ))).scalars().all()
        marks = (await s.execute(select(Turn.turn_no).where(
            Turn.conversation_id == case.cid, Turn.memory_distilled_at.is_not(None)
        ))).scalars().all()
        return {row.text: row.source_turn_no for row in rows}, set(marks)


async def test_commit_before_rollback_keeps_both_sources(case):
    await MemoryRepo(case.db).upsert(1, case.pid, MemoryDraft(
        type=MemoryType.PREFERENCE, text="以后使用表格", trust=MemoryTrust.EXPLICIT,
        source_conversation_id=case.cid, source_turn_no=2,
    ))
    case.memory.sync_distilled.side_effect = RuntimeError("index down")
    assert await case.distiller.distill_once() == 1
    await case.repo.rollback_to(1, case.pid, case.cid, 1)
    assert await state(case) == ({QUESTIONS[0]: 1, QUESTIONS[1]: 2, "以后使用表格": 2}, {1, 2})
    assert await case.distiller.distill_once() == 0
    case.llm.complete.assert_awaited_once()


async def test_rollback_while_model_running_discards_batch(case):
    started, resume = asyncio.Event(), asyncio.Event()

    async def blocked(*args, **kwargs):
        started.set()
        await resume.wait()
        return SimpleNamespace(text=VALID)

    case.llm.complete.side_effect = blocked
    task = asyncio.create_task(case.distiller.distill_once())
    try:
        await asyncio.wait_for(started.wait(), 5)
        await asyncio.wait_for(case.repo.rollback_to(1, case.pid, case.cid, 1), 5)
    finally:
        resume.set()
        done = await task
    assert done == 0
    assert await state(case) == ({}, set())
    case.memory.sync_distilled.assert_not_awaited()


async def test_second_write_failure_rolls_back_and_retries(case, monkeypatch):
    original = MemoryRepo.upsert_in_session
    calls = 0

    async def failing(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("second insert failed")
        return await original(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(MemoryRepo, "upsert_in_session", staticmethod(failing))
        assert await case.distiller.distill_once() == 0
    assert calls == 2
    assert await state(case) == ({}, set())
    case.memory.sync_distilled.assert_not_awaited()
    assert await case.distiller.distill_once() == 1
    assert await state(case) == ({QUESTIONS[0]: 1, QUESTIONS[1]: 2}, {1, 2})


async def test_two_workers_same_head_only_one_commit(case):
    batches = case.distiller._batches
    batch = await batches.read_batch(1, case.pid, case.cid, limit=30, idle_minutes=30)
    drafts = [MemoryDraft(type=MemoryType.PREFERENCE, text=QUESTIONS[0],
                          source_conversation_id=case.cid, source_turn_no=1)]
    results = await asyncio.gather(*(batches.commit_batch(batch, drafts) for _ in range(2)))
    assert results.count(None) == 1
    assert await state(case) == ({QUESTIONS[0]: 1}, {1, 2})


@pytest.mark.parametrize("raw", [None, "bad json", '{"memories":[{}]}', '{"memories":[]}'])
async def test_only_valid_empty_consumes(case, raw):
    if raw is None:
        case.llm.complete.side_effect = LLMTransportError("timeout")
    else:
        case.llm.complete.return_value = SimpleNamespace(text=raw)
    empty = raw == '{"memories":[]}'
    assert await case.distiller.distill_once() == int(empty)
    assert await state(case) == ({}, {1, 2} if empty else set())


async def test_disabled_locked_and_short_session(case, monkeypatch):
    monkeypatch.setattr(settings, "memory_enabled", False)
    assert await case.distiller.distill_once() == 0
    case.repo.idle_conversations_for_distill.assert_not_awaited()
    monkeypatch.setattr(settings, "memory_enabled", True)
    case.redis.set.return_value = False
    assert await case.distiller.distill_once() == 0
    assert await state(case) == ({}, set())
    case.redis.set.return_value = True
    await case.repo.rollback_to(1, case.pid, case.cid, 1)
    assert await case.distiller.distill_once() == 0
    assert await state(case) == ({}, set())  # 扫描后刚发生回滚，尚未空闲
    await make_idle(case.db, case.cid)
    assert await case.distiller.distill_once() == 0
    assert await state(case) == ({}, {1})
    case.llm.complete.assert_not_awaited()


async def test_project_preferences_skip_index(case):
    async with case.db.session() as s, s.begin():
        await s.execute(update(Turn).where(
            Turn.conversation_id == case.cid, Turn.turn_no == 2,
        ).values(question="以后先给源码"))
    case.llm.complete.return_value.text = VALID.replace(
        json.dumps(QUESTIONS[1]), json.dumps("以后先给源码")
    )
    assert await case.distiller.distill_once() == 1
    rows, removed = case.memory.sync_distilled.await_args.args
    assert [row.text for row in rows] == ["以后先给源码"]
    assert len(removed) == 1 and rows[0].id not in removed
    store, embed = AsyncMock(), AsyncMock()
    embed.embed.return_value = [([0.5], {1: 0.1})]
    await MemoryService(MemoryRepo(case.db), store, embed).sync_distilled(rows, removed)
    store.delete_ids.assert_not_awaited()
    store.upsert.assert_not_awaited()
    embed.embed.assert_not_awaited()


async def test_fact_binds_to_earlier_source_in_real_batch(case):
    fact = "库存异常被吞导致未回滚"
    async with case.db.session() as s, s.begin():
        await s.execute(update(Turn).where(
            Turn.conversation_id == case.cid, Turn.turn_no == 1,
        ).values(answer_message=fact, graph_rev=3, evidence_json=["Stock"]))
        await s.execute(update(Turn).where(
            Turn.conversation_id == case.cid, Turn.turn_no == 2,
        ).values(graph_rev=8, evidence_json=["Pay"]))
    case.llm.complete.return_value.text = json.dumps({"memories": [
        {"type": "FACT", "text": fact, "sourceTurnNo": 1, "subjectUids": ["Stock"]},
        {"type": "FACT", "text": fact, "sourceTurnNo": 1, "subjectUids": ["Pay"]},
    ]})
    assert await case.distiller.distill_once() == 1
    rows, removed = case.memory.sync_distilled.await_args.args
    assert not removed and len(rows) == 1
    assert (rows[0].graph_rev, rows[0].subject_uids) == (3, ["Stock"])
    assert await state(case) == ({fact: 1}, {1, 2})


async def test_profile_late_batch_only_fills_missing_fields(case):
    from app.store.profile_repo import load_profile, save_explicit_profile

    if not hasattr(case.db, "engine") or case.db.engine.dialect.name != "sqlite":
        pytest.skip("共享 MySQL 测试用户不写入全局画像")
    async with case.db.session() as s, s.begin():
        await s.execute(update(Turn).where(
            Turn.conversation_id == case.cid, Turn.turn_no == 1,
        ).values(question="我是学生，我现在大三"))
        await s.execute(update(Turn).where(
            Turn.conversation_id == case.cid, Turn.turn_no == 2,
        ).values(question="记住我是后端工程师"))
        assert await save_explicit_profile(s, 1, case.pid, case.cid, 2, "记住我是后端工程师")
    case.llm.complete.return_value = SimpleNamespace(text=json.dumps({
        "memories": [],
        "profileUpdates": [
            {"field": "role", "value": "我是学生", "sourceTurnNo": 1},
            {"field": "stage", "value": "我现在大三", "sourceTurnNo": 1},
            {"field": "learningGoal", "value": "我想学习开发", "sourceTurnNo": 1},
        ],
    }))
    assert await case.distiller.distill_once() == 1
    assert await state(case) == ({}, {1, 2})
    async with case.db.session() as s:
        data = json.loads(await load_profile(s, 1, case.pid + 1))
        assert data["profile"] == {"role": "我是后端工程师", "stage": "我现在大三"}
