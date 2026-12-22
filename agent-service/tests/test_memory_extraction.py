"""4B 提取器的离线反例：来源、类型、限额、无效批次和历史兼容。"""

import json
from types import SimpleNamespace

import pytest

from app.core.memory_extraction import build_distill_messages, parse_memories
from app.models.memory import MemoryHit, MemoryTrust, MemoryType

UID = "com.x.Pay"
FACT = {"type": "FACT", "sourceTurnNo": 1, "subjectUids": [UID],
        "text": "异常被吞导致未回滚"}
PREF = {"type": "PREFERENCE", "sourceTurnNo": 5, "text": "以后先给调用链"}


def _turns():
    return [
        SimpleNamespace(
            turn_no=1, conversation_id="c", question="事务失败的根因？",
            answer_message="## 根因\n\n- **异常被吞导致未回滚**。",
            outcome="OK", graph_rev=3, evidence_json=[UID],
            tool_calls_json=[{"data": "不要展示这个工具正文"}],
        ),
        SimpleNamespace(
            turn_no=5, conversation_id="c", question="以后先给调用链。",
            answer_message="好的", outcome="OK", graph_rev=8, evidence_json=["com.x.Stock"],
        ),
    ]


def _parse(items, turns=None):
    return parse_memories(
        json.dumps({"memories": items}), turns=turns or _turns(), conversation_id="c",
    )


def test_bind_type_specific_sources_and_skip_partial_rejections():
    turns = _turns()
    turns[1].graph_rev, turns[1].evidence_json = 0, []
    system, user = build_distill_messages(turns)
    assert "sourceTurnNo" in system["content"] and "PREFERENCE" in system["content"]
    assert "第 5 轮" in user["content"] and "工具正文" not in user["content"]
    fact, preference = _parse([FACT, FACT | {"sourceTurnNo": 5}, PREF], turns)
    assert (fact.source_turn_no, fact.graph_rev, fact.subject_uids) == (1, 3, (UID,))
    assert preference.type == MemoryType.PREFERENCE
    assert preference.source_turn_no == 5 and not preference.subject_uids
    assert preference.graph_rev == 0 and preference.trust == MemoryTrust.DISTILLED


@pytest.mark.parametrize("change", [
    {"type": "OPEN_QUESTION"}, {"type": "CORRECTION"},
    {"sourceTurnNo": True}, {"sourceTurnNo": 1.0}, {"sourceTurnNo": "1"},
    {"sourceTurnNo": 4}, {"sourceTurnNo": 5}, {"sourceTurnNo": 0},
    {"subjectUids": [UID, "com.x.Stock"]}, {"subjectUids": UID},
    {"subjectUids": []}, {"graphRev": 9}, {"confidence": True},
    {"text": "回滚"}, {"text": "字" * 121}, {"text": "异常被吞导致未回滚，已修复"},
])
def test_invalid_candidates_cannot_be_consumed_as_empty(change):
    with pytest.raises(ValueError):
        _parse([FACT | change])


def test_empty_and_malformed_are_different():
    assert _parse([]) == []
    for raw in ("not json", "{}", '{"memories":[{"type":"FACT"}]}'):
        with pytest.raises(ValueError):
            parse_memories(raw, turns=_turns(), conversation_id="c")


def test_caps_valid_results_and_never_relabels_early_fact():
    result = _parse([FACT] * 4)
    assert len(result) == 3
    assert all((d.graph_rev, d.source_turn_no) == (3, 1) for d in result)


@pytest.mark.parametrize("change", [
    {"outcome": "DEGRADED"}, {"degraded": True}, {"outcome": "NAVIGATE"},
    {"graph_rev": 0}, {"conversation_id": "other"},
    {"answer_message": "可能是异常被吞导致未回滚。"},
    {"answer_message": "字" * 600 + "。异常被吞导致未回滚"},
    {"evidence_json": ["com.x.Other"] * 30 + [UID]},
])
def test_fact_must_be_supported_by_visible_source(change):
    turns = _turns()
    vars(turns[0]).update(change)
    with pytest.raises(ValueError):
        _parse([FACT], turns)


@pytest.mark.parametrize("question,text", [
    ("这次只看源码", "这次只看源码"),
    ("这次只看源码", "以后先给调用链"),
    ("以后先给调用链", "以后先给源码"),
    ("以后先给调用链？", "以后先给调用链"),
    ("以后再查库存事务", "以后再查库存事务"),
    ("超时默认值是多少", "超时默认值是多少"),
    ("这次先给调用链，以后只看源码", "以后只看源码"),
])
def test_preference_cannot_come_from_temporary_or_assistant_only(question, text):
    turns = _turns()
    turns[1].question, turns[1].answer_message = question, text
    with pytest.raises(ValueError):
        _parse([PREF | {"text": text}], turns)


def test_render_preference_and_historical_open_question():
    assert MemoryHit(1, "偏好内容", MemoryType.PREFERENCE).label == "偏好"
    assert MemoryHit(2, "待办", MemoryType.OPEN_QUESTION).label == "未决"
