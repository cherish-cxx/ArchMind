"""阶段五读路径，SQLite 内存表和本地 HTTP 契约替身。"""

import asyncio
import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from qdrant_client import AsyncQdrantClient
from qdrant_client.http.exceptions import ResponseHandlingException
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.orm import Session

from app.config import settings
from app.core.memory import RecallResult
from app.core.recall import RecallState, build_recall_query
from app.models.context import AgentContext, ChatMessage
from app.models.memory import MemoryDraft, MemoryType
from app.models.response import NodeRef
from app.models.retrieval import Retrieval
from app.models.tool import ToolEnvelope
from app.store.orm import Memory
from app.tools.embed_client import EmbedError
from app.tools.java_client import InternalAuthError, JavaClient, ToolTransportError
from app.tools.memory_store import MemoryStore
from test_memory_index import fact, service  # noqa: F401


def context():
    ctx = AgentContext(conversation_id="current", project_id=7, user_id=1)
    ctx.focus = NodeRef(type="CLASS", uid="com.shop.OrderService")
    ctx.begin_turn("上次它为什么要异步处理？")
    return ctx


@pytest.mark.parametrize("fields,expected", [
    ({"graphRev": 9}, 9),
    ({"graphRev": 9, "ok": False, "data": None, "note": "该项目尚未生成项目概况"}, None),
    ({"graphRev": 9, "data": None}, None),
    ({"graphRev": 0}, None),
    ({"graphRev": -3}, None),
    ({"graphRev": True}, None),
    ({"graphRev": "9"}, None),
    ({"graphRev": 9, "ok": "true"}, None),
    ({}, None),
])
async def test_overview_contract_without_rag(fields, expected):
    requests = []

    def respond(request):
        requests.append((request.method, request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={
            "ok": True, "data": {"summary": "概况"}, "truncated": False,
            "evidence": [], **fields,
        })

    ctx, state = context(), RecallState()
    async with httpx.AsyncClient(
        base_url="http://java.test", transport=httpx.MockTransport(respond), trust_env=False,
    ) as client:
        with patch("app.tools.java_client.httpx.AsyncClient", return_value=client):
            java = JavaClient()
        assert await state.resolve_turn_rev(ctx, java) == expected
        assert await state.resolve_turn_rev(ctx, java) == expected
    assert requests == [("POST", "/internal/tools/overview", {"projectId": 7, "args": {}})]
    assert state.rev_requests == 1 and state.rev_source == "overview"
    assert ctx.turn.envelopes == [] and ctx.turn.evidence == []


def envelope(rev, ok=True):
    return ToolEnvelope(ok=ok, graph_rev=rev, truncated=False, data=[] if ok else None)


async def test_observed_revision_overrides_stale_index_and_conflict_lasts_one_turn():
    ctx, state, java = context(), RecallState(), AsyncMock()
    ctx.turn.retrieval = Retrieval(graph_rev=2)
    state.observe(envelope(7, ok=False))
    state.observe(envelope(0))
    state.observe(envelope(8))
    assert await state.resolve_turn_rev(ctx, java) == 8
    assert state.rev_source == "java_tool" and state.rev_requests == 0
    state.observe(envelope(9))
    assert state.conflict and state.rev is None
    assert await state.resolve_turn_rev(ctx, java) is None
    java.overview.assert_not_called()
    java.overview.return_value = envelope(9)
    assert await RecallState().resolve_turn_rev(ctx, java) == 9


async def test_inflight_overview_and_observation_conflict():
    ctx, state, java = context(), RecallState(), AsyncMock()
    entered, release = asyncio.Event(), asyncio.Event()

    async def overview(_):
        entered.set()
        await release.wait()
        return envelope(3)

    java.overview.side_effect = overview
    tasks = [asyncio.create_task(state.resolve_turn_rev(ctx, java)) for _ in range(2)]
    await asyncio.wait_for(entered.wait(), 1)
    state.observe(envelope(4))
    release.set()
    assert await asyncio.gather(*tasks) == [None, None]
    assert state.conflict and state.rev_requests == 1


async def test_version_cancellation_reaps_request():
    ctx, state, java = context(), RecallState(), AsyncMock()
    entered, exited = asyncio.Event(), asyncio.Event()

    async def overview(_):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            exited.set()

    java.overview.side_effect = overview
    task = asyncio.create_task(state.resolve_turn_rev(ctx, java))
    await asyncio.wait_for(entered.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert exited.is_set()


async def test_version_failures_do_not_reuse_index_or_retry_timeout():
    ctx, java = context(), AsyncMock()
    ctx.turn.retrieval = Retrieval(graph_rev=2)
    java.overview.side_effect = ToolTransportError(kind="read_timeout")
    state = RecallState()
    for _ in range(2):
        with pytest.raises(TimeoutError):
            await state.resolve_turn_rev(ctx, java)
    java.overview.assert_awaited_once_with(7)
    java.overview.side_effect = ConnectionError()
    assert await RecallState().resolve_turn_rev(ctx, java) is None
    java.overview.side_effect = InternalAuthError()
    with pytest.raises(InternalAuthError):
        await RecallState().resolve_turn_rev(ctx, java)


def test_query_keeps_explicit_target_and_limits_implicit_context():
    ctx = context()
    ctx.method_uid = "com.shop.OrderService#create(java.lang.String)"
    for explicit in ["PaymentService 支付超时原因", "支付模块的退款策略",
                     "之前 PaymentApi 的设计", "这个支付模块的退款策略"]:
        assert build_recall_query(explicit, ctx) == (explicit, ["model"])
    query, sources = build_recall_query("  它的   设计理由  ", ctx)
    assert query.startswith("它的 设计理由") and query.count("OrderService#create") == 1
    assert "异步处理" in query and sources == ["model", "method", "question"]
    ctx.method_uid = None
    assert "focus" in build_recall_query("上次结论", ctx)[1]
    ctx.turn.question = "旧设计是 PaymentService 的哪一条？"
    query, sources = build_recall_query("上次的结论", ctx)
    assert "PaymentService" in query and "OrderService" not in query
    assert sources == ["model", "question"]
    ctx.turn.question = "支付模块的退款策略有变吗？"
    query, sources = build_recall_query("上次的结论", ctx)
    assert "支付模块" in query and "OrderService" not in query
    assert len(build_recall_query("字" * 5000, ctx)[0]) <= 512


def test_recent_entity_only_no_history_or_tool_body():
    ctx = context()
    ctx.focus = None
    ctx.messages = [
        ChatMessage(role="user", content="ObsoleteService"),
        *[ChatMessage(role="user", content="无关") for _ in range(10)],
        ChatMessage(role="assistant", content="SECRET", meta={"citations": [{"uid": "com.NewService"}]}),
        ChatMessage(role="tool", content="PrivateService 工具结果"),
    ]
    ctx.begin_turn("它呢？")
    query, sources = build_recall_query("设计原因", ctx)
    assert "NewService" in query and "recent" in sources
    assert all(word not in query for word in ["SECRET", "PrivateService", "工具结果", "ObsoleteService"])
    ctx.begin_turn("它呢？")
    ctx.messages = [ChatMessage(role="user", content="ObsoleteService")] + [
        ChatMessage(role="assistant", content="SECRET") for _ in range(10)
    ]
    ctx.turn_start = len(ctx.messages)
    assert "ObsoleteService" not in build_recall_query("设计原因", ctx)[0]


def points(*ids):
    return [SimpleNamespace(payload={"memoryId": i, "text": "untrusted"}, score=rank)
            for rank, i in enumerate(ids, 1)]


async def test_only_visible_committed_facts_across_conversations_and_forks(service):
    ctx = context()
    # 回滚后旧分支已提交的事实仍保留。未提交草稿、已回滚事务没有可回查的行。
    ctx.turn.memory_draft = MemoryDraft(type=MemoryType.FACT, text="草稿")
    engine = service._repo._db.engine
    with Session(engine) as s, s.begin():
        s.add_all([
            fact(1, source_conversation_id="other"),
            fact(2, source_conversation_id=ctx.conversation_id, source_turn_no=8),
            fact(3, user_id=2), fact(4, project_id=8), fact(5, graph_rev=2),
            fact(6, type="PREFERENCE"), fact(7, scope="USER"),
            fact(8, expires_at=datetime(2000, 1, 1)),
            fact(9, status="stale"), fact(10, status="superseded"),
            fact(11, status="rejected"), fact(12, status="expired"),
        ])
    with Session(engine) as s:
        s.add(fact(13))
        s.flush()
        s.rollback()
    service._store.query.return_value = points(2, 1, 2, *range(3, 15))
    result = await service.recall_result(1, 7, "order", graph_rev=3, k=20)
    assert result.status == "ok"
    assert [(h.id, h.text, h.score) for h in result.hits] == [(2, "current 2", 1), (1, "current 1", 2)]
    for candidates in [points(*range(3, 15)), [], points(True, -1, "1", 2**63)]:
        service._store.query.return_value = candidates
        assert await service.recall_result(1, 7, "order", graph_rev=3, k=20) == RecallResult("empty")


@pytest.mark.parametrize("rev", [None, 0, -1, True, "3", 3.0])
async def test_invalid_version_never_embeds(service, rev):
    result = await service.recall_result(1, 7, "order", graph_rev=rev, k=3)
    assert result.status == "unavailable" and result.hits == []
    service._embed.embed.assert_not_called()
    service._store.query.assert_not_called()


@pytest.mark.parametrize("stage", ["embed", "query", "active_facts"])
@pytest.mark.parametrize("error,status", [(TimeoutError, "timeout"), (RuntimeError, "unavailable")])
async def test_dependency_failures_are_not_empty(service, stage, error, status, caplog):
    service._index_repo.active_facts = AsyncMock()
    target = {"embed": service._embed, "query": service._store, "active_facts": service._index_repo}[stage]
    getattr(target, stage).side_effect = error("SENSITIVE")
    result = await service.recall_result(1, 7, "PRIVATE", graph_rev=3, k=3)
    assert result.status == status and result.reason and not result.hits
    assert await service.recall(1, 7, "PRIVATE", graph_rev=3) == []
    assert all(word not in str(result) + caplog.text for word in ["SENSITIVE", "PRIVATE"])
    getattr(target, stage).side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await service.recall_result(1, 7, "order", graph_rev=3, k=3)


async def test_wrapper_timeouts_and_missing_dependencies(service):
    async def recall():
        return await service.recall_result(1, 7, "order", graph_rev=3, k=3)

    service._embed.embed.return_value = []
    assert (await recall()).status == "unavailable"
    wrapped = EmbedError()
    wrapped.__cause__ = httpx.ReadTimeout("private")
    service._embed.embed.side_effect = wrapped
    assert (await recall()).status == "timeout"
    service._embed.embed.side_effect = None
    service._embed.embed.return_value = [([0.5], {})]
    service._index_repo.active_facts = AsyncMock(side_effect=PoolTimeout())
    assert (await recall()).status == "timeout"
    service._store.query.side_effect = ResponseHandlingException(httpx.ConnectTimeout("private"))
    assert (await recall()).status == "timeout"


@pytest.mark.filterwarnings("ignore:Payload indexes have no effect in the local Qdrant.*:UserWarning")
async def test_local_qdrant_hybrid_search_and_stale_points(service, monkeypatch):
    client = AsyncQdrantClient(location=":memory:")
    monkeypatch.setattr("app.tools.memory_store.AsyncQdrantClient", lambda **kw: client)
    service._store = MemoryStore(collection="test_recall")
    service._embed.embed.return_value = [([0.5] * 1024, {2: 0.3})]

    async def recall():
        return await service.recall_result(1, 7, "order", graph_rev=3, k=3)

    try:
        assert (await recall()).status == "unavailable"
        with Session(service._repo._db.engine) as s, s.begin():
            s.add_all([fact(1), fact(2, user_id=2), fact(3, project_id=8)])
        for mid in (1, 2, 3):
            await service._sync_one(mid)
        assert (await client.count("test_recall")).count == 3
        assert [h.id for h in (await recall()).hits] == [1]
        with Session(service._repo._db.engine) as s, s.begin():
            s.get(Memory, 1).status = "stale"
        assert (await recall()).status == "empty"
    finally:
        await service._store.aclose()


async def test_hung_dependency_timeout_and_fatal_auth(service, monkeypatch):
    monkeypatch.setattr(settings, "memory_recall_timeout", 0.02)

    async def block(*args, **kwargs):
        await asyncio.Event().wait()

    service._embed.embed.side_effect = block
    result = await asyncio.wait_for(service.recall_result(1, 7, "order", graph_rev=3, k=3), 1)
    assert result.status == "timeout"
    service._embed.embed.side_effect = InternalAuthError()
    with pytest.raises(InternalAuthError):
        await service.recall_result(1, 7, "order", graph_rev=3, k=3)
