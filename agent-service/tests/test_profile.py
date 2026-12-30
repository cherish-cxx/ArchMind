import json

import pytest
from sqlalchemy import select

from app.config import settings
from app.core.memory_extraction import parse_profile_updates
from app.models.profile import explicit_updates, is_project_role
from app.store.orm import Turn, UserProfile
from app.store.profile_repo import clear_project_sources, load_profile, save_explicit_profile
from distill_db import sqlite_db  # noqa: F401


@pytest.fixture(autouse=True)
def enable(monkeypatch):
    monkeypatch.setattr(settings, "memory_enabled", True)


async def test_explicit_partial_update_and_delete(sqlite_db, monkeypatch):
    async with sqlite_db.session() as s, s.begin():
        for n in range(1, 7):
            s.add(Turn(user_id=1, project_id=2, conversation_id="abc", turn_no=n,
                       transcript_json=[], llm_calls_json=[], tool_calls_json=[], evidence_json=[],
                       sections_json=[], citations_json=[], ui_commands_json=[], steps_json=[]))
        await s.flush()

        async def save(n, text):
            return await save_explicit_profile(s, 1, 2, "abc", n, "记住：" + text)

        assert await save(1, "我是 Java 后端开发者，我现在大三")
        assert await save(3, "我是架构师")
        assert not await save(2, "我是测试工程师")
        assert not await save(4, "我是架构师")
        assert await save(5, "所有项目都用中文回答")
        row = (await s.execute(select(UserProfile))).scalar_one()
        assert row.profile_json["role"] == "我是架构师"
        assert "大三" in row.profile_json["stage"]
        assert row.sources_json["stage"]["turnNo"] == 1
        assert "中文" in await load_profile(s, 1, 3)
        assert not await load_profile(s, 2, 2)
        await clear_project_sources(s, 2)
        assert "架构师" in await load_profile(s, 1, 2)
        assert "projectId" not in json.dumps(row.sources_json)
        monkeypatch.setattr(settings, "memory_enabled", False)
        assert not await load_profile(s, 1, 2)
        assert await save(6, "我是学生") is None


def test_scope_and_temporary():
    for text in ("我在这个项目里是前端开发", "我是本项目的负责人"):
        assert is_project_role(text)
        assert not explicit_updates(text, 1)
    for text in ("这次我是测试", "我是小白吗？", "我不确定我是学生", "以后先给调用链"):
        assert not explicit_updates(text, 1)
    assert parse_profile_updates('{"memories":[]}', turns=[]) == []


async def test_two_project_roles(sqlite_db):
    from app.models.memory import MemoryDraft, MemoryType
    from app.store.memory_repo import MemoryRepo

    repo = MemoryRepo(sqlite_db)
    for pid, role in [(1, "后端"), (2, "前端")]:
        await repo.upsert(1, pid, MemoryDraft(
            type=MemoryType.PREFERENCE, text=f"我在本项目负责{role}",
            source_conversation_id=str(pid), source_turn_no=1,
        ))
    async with sqlite_db.session() as s:
        first = await load_profile(s, 1, 1)
        second = await load_profile(s, 1, 2)
        assert "后端" in first and "前端" not in first
        assert "前端" in second and "后端" not in second
        assert not await load_profile(s, 2, 1)
