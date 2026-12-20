"""模型实际收到的文本决定补充引用范围，信封本身仍应保持完整。"""

import json

import pytest

from app.core.prompt import (
    bound_tool_content,
    render_bounded_tool_result,
    render_tool_result,
)
from fakes import (
    classes_with, failed, ok_capabilities, ok_chain, ok_domains, ok_method_body, ok_overview,
)


@pytest.mark.parametrize("env", [
    ok_method_body(), ok_chain(), ok_overview(), classes_with("p.Order"),
    failed("文件不存在或不可读"),
])
def test_short_messages_keep_existing_format(env):
    assert render_bounded_tool_result(env, 8000).content == render_tool_result(env)


def test_visible_source_excludes_method_metadata_and_read_errors():
    code = "CartService cart = new CartService();"
    env = ok_method_body(code)
    first = env.data.methods[0]
    first.resolved_from = "pkg.CartApi#create()"
    env.data.methods.append(first.model_copy(update={
        "uid": "pkg.Bad#run()", "code": "Hidden hidden;", "error": "读取文件内容失败: /secret",
    }))
    result = render_bounded_tool_result(env, 8000)
    assert result.visible_source == code
    assert "CartApi" in result.content and "读取文件内容失败" in result.content
    assert "Hidden" not in result.content and "/secret" not in result.content


def test_long_method_stops_at_complete_line_and_preserves_original_code():
    line = "VisibleType item = build();\n"
    code = line * 400 + "HiddenType end;"
    env = ok_method_body(code)
    result = render_bounded_tool_result(env, 8000)
    assert len(result.content) <= 8000 and "已截断" in result.content
    assert result.visible_source.strip().endswith("build();")
    assert result.visible_source in result.content
    assert "HiddenType" not in result.content
    assert env.data.methods[0].code == code and not env.truncated


def test_long_single_line_cannot_grant_a_partial_type_name():
    env = ok_method_body("Visible item; " + "Long" * 3000)
    result = render_bounded_tool_result(env, 8000)
    assert len(result.content) <= 8000 and "已截断" in result.content
    assert result.visible_source.strip() == "Visible item;"


def test_method_that_exactly_fits_has_no_marker():
    env = ok_method_body("Order item;")
    full = render_tool_result(env)
    result = render_bounded_tool_result(env, len(full))
    assert result.content == full and result.visible_source == "Order item;"


def test_whole_method_preferred_to_more_partial_code():
    env = ok_method_body("First item;")
    env.data.methods.append(env.data.methods[0].model_copy(update={
        "uid": "p.Next#get()", "code": "Second item;\n" * 700,
    }))
    result = render_bounded_tool_result(env, 8000)
    assert result.visible_source == "First item;"
    assert "p.Next" not in result.content and "已截断" in result.content


def test_json_fallback_retains_complete_objects_and_marker():
    env = classes_with(*(f"p.Order{i}" for i in range(100)))
    result = render_bounded_tool_result(env, 8000)
    payload = json.loads(result.content)
    assert len(result.content) <= 8000 and payload["truncated"]
    assert "已截断" in payload["hint"]
    assert 0 < len(payload["items"]) < len(env.data)
    for i, item in enumerate(payload["items"]):
        assert item == env.data[i].model_dump(by_alias=True)


def test_unusually_long_item_and_small_budgets_do_not_break_json():
    raw = json.dumps([{"label": "a" * 9000}])
    for limit in (2, 10, 30, 100, 8000):
        text = bound_tool_content(raw, limit)
        assert len(text) <= limit
        json.loads(text)
    assert "已截断" in bound_tool_content(raw, 8000)


def test_error_json_keeps_failure_reason_after_clipping():
    raw = json.dumps({"ok": False, "reason": "invalid_arguments", "field": "uid",
                      "hint": '检查 "uid"。\n' * 1500}, ensure_ascii=False)
    result = bound_tool_content(raw, 8000)
    data = json.loads(result)
    assert len(result) <= 8000 and not data["ok"] and data["field"] == "uid"
    assert data["reason"] == "invalid_arguments" and "已截断" in data["hint"]


@pytest.mark.parametrize("env", [ok_chain(), ok_domains(), ok_capabilities()])
def test_text_keeps_complete_entries(env):
    if isinstance(env.data, list):
        env.data *= 50
    else:
        node = env.data.nodes[0]
        env.data.nodes = [node.model_copy(update={"uid": f"p.Node{i}"}) for i in range(80)]
    original = render_tool_result(env)
    result = render_bounded_tool_result(env, 300)
    assert len(result.content) <= 300 and "已截断" in result.content
    kept = result.content.splitlines()[:-1]
    assert len(kept) >= 2 and kept == original.splitlines()[:len(kept)]
    assert not result.visible_source


@pytest.mark.parametrize("note", [
    "类不存在: secret",
    "文件不存在或不可读: C:/secret",
    "java.net.ConnectException: http://secret:8080/\n at Customer.query()",
    "Authorization: Bearer secret",
])
def test_business_failure_exposes_only_public_reason(note):
    env = failed(note)
    result = render_bounded_tool_result(env, 8000)
    assert "secret" not in result.content and "Customer.query" not in result.content
    assert json.loads(result.content)["note"]
    assert not result.visible_source


def test_failed_envelope_cannot_expose_code_even_if_it_contains_methods():
    env = ok_method_body("Hidden item;").model_copy(update={"ok": False, "note": "类不存在: p.Hidden"})
    result = render_bounded_tool_result(env, 8000)
    assert json.loads(result.content) == {"ok": False, "note": "类不存在"}
    assert not result.visible_source
