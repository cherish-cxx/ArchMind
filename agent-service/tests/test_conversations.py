"""会话索引 / 历史读取的接口形状。

这组测试只锁一件事：**“一个项目多个会话”对外暴露成什么形状**。
底层不再连真 MySQL —— 替身直接返回行对象，避免环境问题把契约测试变红。
"""

from datetime import datetime
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.api.agent import get_context_store
from app.config import INTERNAL_TOKEN_HEADER, settings
from app.main import app
from app.models.context import AgentContext, ChatMessage, MessageRole

_PROJECT_ID = 1001
_USER_ID = 2001
_H = {INTERNAL_TOKEN_HEADER: settings.internal_token}


class FakeConversationStore:
    def __init__(self):
        self.rows = [
            SimpleNamespace(
                id="c_a", project_id=_PROJECT_ID, title="它和订单服务怎么交互",
                turn_count=2, status="ACTIVE",
                created_at=datetime(2026, 11, 6, 10, 0, 0),
                updated_at=datetime(2026, 11, 6, 10, 5, 0),
            ),
            SimpleNamespace(
                id="c_b", project_id=_PROJECT_ID, title="调用链是什么",
                turn_count=1, status="ACTIVE",
                created_at=datetime(2026, 11, 5, 9, 0, 0),
                updated_at=datetime(2026, 11, 5, 9, 1, 0),
            ),
        ]
        self.turns = [
            SimpleNamespace(
                question="它和订单服务怎么交互", answer_message="通过 RPC 调用。",
                headline="跨服务调用", sections_json=[{
                    "title": "调用路径", "body": "Controller → Service",
                    "citedUids": ["a.C"],
                }],
                citations_json=[{"uid": "a.C", "kind": "CLASS"}],
                steps_json=[{"n": 1, "type": "TOOL", "detail": "class-relations", "ms": 12}],
                intent=None, confidence=0.9, graph_rev=3, latency_ms=1200,
                created_at=datetime(2026, 11, 6, 10, 5, 0),
            ),
        ]
        self.conversation_id = "c_a"
        self.active_turn_nos = None          # None = 未回滚，全部可见（既有测试不用改）

    async def list_conversations(self, user_id, project_id=None, limit=50):
        return self.rows

    async def rollback(self, user_id, project_id, conversation_id, target_turn_no):
        # 假替身：线性历史里活跃线 = turn_no <= target 的轮次（真实现走 parent_turn_no 链）
        self.active_turn_nos = {t.turn_no for t in self.turns if t.turn_no <= target_turn_no}
        ctx = AgentContext(conversation_id=conversation_id, project_id=project_id, user_id=user_id)
        ctx.budget.turns = max(t.turn_no for t in self.turns) + 1   # 真实现里是新 fork 的 turn_no
        for t in self.turns:
            if t.turn_no <= target_turn_no:
                ctx.messages.append(ChatMessage(role=MessageRole.USER, content=t.question))
                ctx.messages.append(ChatMessage(role=MessageRole.ASSISTANT, content=t.answer_message))
        return ctx

    async def load_turns(self, user_id, project_id, conversation_id):
        if conversation_id != "c_a":
            return []
        if self.active_turn_nos is None:
            return self.turns
        return [t for t in self.turns if t.turn_no in self.active_turn_nos]


@pytest.fixture
def store():
    s = FakeConversationStore()
    app.dependency_overrides[get_context_store] = lambda: s
    try:
        yield s
    finally:
        app.dependency_overrides.clear()


@pytest.fixture
def client(store):
    with TestClient(app) as c:
        yield c


def test_list_conversations_is_an_index_not_history(client):
    body = client.get(
        "/internal/agent/conversations",
        headers=_H,
        params={"userId": _USER_ID, "projectId": _PROJECT_ID},
    ).json()

    assert [c["id"] for c in body["conversations"]] == ["c_a", "c_b"]
    first = body["conversations"][0]
    assert first["title"] == "它和订单服务怎么交互"
    assert first["turnCount"] == 2
    assert first["updatedAt"].startswith("2026-11-06T10:05:00")
    assert "messages" not in first


def test_history_rebuilds_user_and_agent_turns(client):
    body = client.get(
        "/internal/agent/conversations/c_a/messages",
        headers=_H,
        params={"userId": _USER_ID, "projectId": _PROJECT_ID},
    ).json()

    assert body["exists"] is True
    assert [m["role"] for m in body["messages"]] == ["user", "agent"]
    assert body["messages"][0]["text"] == "它和订单服务怎么交互"
    agent = body["messages"][1]
    assert agent["headline"] == "跨服务调用"
    assert agent["sections"][0]["citedUids"] == ["a.C"]
    assert agent["meta"]["graphRev"] == 3


def test_missing_conversation_reports_expired_not_empty(client):
    body = client.get(
        "/internal/agent/conversations/c_missing/messages",
        headers=_H,
        params={"userId": _USER_ID, "projectId": _PROJECT_ID},
    ).json()

    assert body["exists"] is False
    assert body["reason"] == "SESSION_GONE"
    assert body["messages"] == []


def test_rollback_returns_forked_state(client, store):
    store.turns = [                          # 3 轮历史
        SimpleNamespace(question="q1", answer_message="a1", turn_no=1,
                        headline=None, sections_json=[], citations_json=[], steps_json=[],
                        intent=None, confidence=0.9, graph_rev=0, latency_ms=10, created_at=datetime(2026, 11, 6, 10, 0, 0)),
        SimpleNamespace(question="q2", answer_message="a2", turn_no=2,
                        headline=None, sections_json=[], citations_json=[], steps_json=[],
                        intent=None, confidence=0.9, graph_rev=0, latency_ms=10, created_at=datetime(2026, 11, 6, 10, 1, 0)),
        SimpleNamespace(question="q3", answer_message="a3", turn_no=3,
                        headline=None, sections_json=[], citations_json=[], steps_json=[],
                        intent=None, confidence=0.9, graph_rev=0, latency_ms=10, created_at=datetime(2026, 11, 6, 10, 2, 0)),
    ]
    # 依赖 FakeConversationStore 的 rollback 替身（见 Step 8）：线性历史里把活跃线截到 target 往前
    body = client.post(
        f"/internal/agent/conversations/{store.conversation_id}/rollback",
        headers=_H,
        json={"userId": _USER_ID, "projectId": _PROJECT_ID, "targetTurnNo": 1},
    )
    assert body.status_code == 200
    assert body.json()["revertedTo"] == 1           # 端点回显目标轮

    # 活跃线 = head 祖先链：回滚到第 1 轮后只剩第 1 轮；旧分支第 2/3 轮不进 /messages
    turns = client.get(
        "/internal/agent/conversations/c_a/messages",
        headers=_H, params={"userId": _USER_ID, "projectId": _PROJECT_ID},
    ).json()["messages"]
    stories = [(t["role"], t["text"]) for t in turns if t["role"] == "agent"]
    assert ("agent", "a1") in stories
    assert ("agent", "a3") not in stories
