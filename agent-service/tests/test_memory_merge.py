"""离线验证真实 SQLAlchemy 查询、唯一键与同一 session 内的状态变化。"""

from dataclasses import replace

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateTable

from app.models.memory import MemoryDraft, MemoryTrust, MemoryType
from app.store.memory_repo import MemoryRepo
from app.store.orm import Memory


class LocalSession:
    def __init__(self, session):
        self.session = session
        self.add = session.add

    async def execute(self, stmt):
        return self.session.execute(stmt)

    async def flush(self):
        self.session.flush()


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    with Session(engine, expire_on_commit=False) as db:
        # SQLite 只有 INTEGER PRIMARY KEY 才能自动发号。
        ddl = str(CreateTable(Memory.__table__).compile(engine))
        db.execute(text(ddl.replace("BIGINT", "INTEGER")))
        db.execute(text(
            "CREATE TABLE agent_turn (id INTEGER, conversation_id TEXT, turn_no INTEGER, "
            "user_id INTEGER, project_id INTEGER, created_at DATETIME)"
        ))
        yield LocalSession(db)
    engine.dispose()


def pref(message, turn):
    return MemoryDraft(
        type=MemoryType.PREFERENCE, text=message, source_conversation_id="a",
        source_turn_no=turn,
    )


def fact(message):
    return MemoryDraft(
        type=MemoryType.FACT, text=message, subject_uids=("com.x.OrderService",),
        graph_rev=4, source_conversation_id="a", source_turn_no=1,
    )


async def write(session, draft, invalidated=None, user=1):
    return await MemoryRepo.upsert_in_session(
        session, user, 7, draft, invalidated_ids=invalidated
    )


async def test_preference_late_arrival_and_reversion(session):
    invalidated = set()
    old, _ = await write(session, pref("以后先给调用链", 1))
    extra, _ = await write(session, pref("以后调用链附带方法签名", 2))
    other, _ = await write(session, pref("以后先给调用链", 1), user=2)
    current, _ = await write(session, pref("以后不用展示调用链，直接讲解源码", 4), invalidated)
    assert old.status == "superseded" and old.superseded_by == current.id
    assert invalidated == {old.id}
    assert extra.status == other.status == current.status == "active"

    _, action = await write(session, pref("以后先展示调用链", 3), invalidated)
    assert action == "ignored" and current.status == "active"
    revived, action = await write(session, pref("以后先给调用链", 5), invalidated)
    assert revived.id == old.id and action == "revived"
    assert revived.superseded_by is None and revived.source_turn_no == 5
    assert invalidated == {current.id}


async def test_preference_order_across_conversations(session):
    await session.execute(text(
        "INSERT INTO agent_turn VALUES (1, 'a', 7, 1, 7, '2026-12-15 10:01:00'),"
        "(2, 'b', 1, 1, 7, '2026-12-20 10:01:00')"
    ))
    latest, _ = await write(session, replace(pref("以后用中文回答", 1), source_conversation_id="b"))
    _, action = await write(session, pref("以后用英文回答", 7))
    assert action == "ignored" and latest.status == "active"


async def test_same_text_protects_subject_version_and_explicit_trust(session):
    draft = fact("库存异常未向上传播")
    old, _ = await write(session, replace(draft, trust=MemoryTrust.EXPLICIT))
    for attempt in (
        replace(draft, subject_uids=("com.x.Stock",)),
        replace(draft, graph_rev=3),
        replace(draft, source_turn_no=4),
    ):
        _, action = await write(session, attempt)
        assert action == "ignored"
        assert old.trust == "explicit" and old.source_turn_no == 1
        assert old.graph_rev == 4 and old.subject_uids == list(draft.subject_uids)
    new, action = await write(session, replace(
        draft, graph_rev=5, source_turn_no=3, source_conversation_id="b", confidence=0.9
    ))
    assert new.id == old.id and action == "updated"
    assert new.trust == "distilled" and new.source_turn_no == 3
    assert new.graph_rev == 5 and new.confidence == 0.9
    assert new.source_conversation_id == "b"


@pytest.mark.parametrize("reverse", [False, True])
async def test_direct_contradiction_quarantines_both_only_in_same_revision(session, reverse):
    invalidated = set()
    a, b = fact("库存异常时会回滚事务"), fact("库存异常时不会回滚事务")
    if reverse:
        a, b = b, a
    first, _ = await write(session, a)
    second, action = await write(session, b, invalidated)
    assert first.status == second.status == "stale"
    assert action == "ignored" and invalidated == {first.id, second.id}
    newer, action = await write(session, replace(a, graph_rev=5), invalidated)
    assert action == "revived" and newer.status == "active"
    assert invalidated == {second.id}


async def test_separate_subjects_and_versions_do_not_imply_conflict(session):
    a = fact("异常发生时会回滚事务")
    b = fact("异常发生时不会回滚事务")
    first, _ = await write(session, a)
    second, _ = await write(session, replace(b, subject_uids=("com.x.Stock",)))
    assert first.status == second.status == "active"
    third, _ = await write(session, a, user=2)
    fourth, _ = await write(session, replace(b, graph_rev=5), user=2)
    assert third.status == fourth.status == "active"

async def test_explicit_profile_revival_source(session):
    row, _ = await write(session, replace(pref("以后先展示调用链", 5), trust=MemoryTrust.EXPLICIT))
    assert row.index_status == "NOT_REQUIRED"
    other, _ = await write(session, pref("以后直接讲解源码", 8))
    revived, action = await write(session, pref("以后先展示调用链", 10))
    assert action == "revived" and revived.id == row.id
    assert revived.source_turn_no == 10 and revived.trust == "distilled"
    assert other.status == "superseded"
    _, action = await write(session, pref("以后先展示源码", 7))
    assert action == "ignored" and revived.status == "active"


async def test_index_generation(session):
    row, _ = await write(session, fact("下单失败"))
    assert row.index_version == 1 and row.index_status == "PENDING"
    row.index_status = "INDEXED"
    row, _ = await write(session, replace(fact("下单失败"), graph_rev=5))
    assert row.index_version == 2 and row.index_status == "PENDING"
