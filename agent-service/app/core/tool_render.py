"""模型工具消息的长度上限和可见源码。保留原始信封供审计、图合并使用。"""

import json
from dataclasses import dataclass

from app.models.tool import MethodBody


@dataclass(frozen=True)
class RenderedTool:
    content: str
    visible_source: str = ""


_HINT = "工具结果过长已截断，请缩小查询范围。"
_SUFFIX = "\n…（" + _HINT + "）"

# Java 有些业务异常会拼接路径、用户输入或内部 ID。仅放行已知原因本身。
_PUBLIC_REASONS = frozenset({
    "类不存在", "项目不存在", "项目ID为空", "领域不存在", "能力不存在",
    "该项目尚未生成项目概况，请先完成分析", "该项目尚未上传源码或未完成扫描",
    "缺少参数 areaUid", "缺少参数 capabilityUid", "缺少 projectId 或 uid",
    "缺少参数 uid（类的全限定名）", "需要 uid（类的全限定名）或 methodUid（方法 uid）",
    "direction 取值必须是 UP / DOWN / BOTH", "direction 取值必须是 DOWN / UP",
    "该类下没有方法，或指定方法不存在", "没有找到可切片的方法",
    "文件不存在或不可读", "二进制文件不支持读取文本内容", "文件过大，无法直接读取全文",
    "读取文件内容失败", "图上没有 fileId，无法定位源码", "行号越界",
    "源码路径为空，无法定位文件", "路径越出项目工作区", "接口方法无实现类，只能给出声明",
})


def public_tool_note(note: str | None) -> str:
    if not note:
        return "工具没有给出原因"
    reason = note.partition(":")[0].partition("：")[0].strip()
    if reason in _PUBLIC_REASONS:
        return reason
    return "工具未能完成查询，请检查查询起点或换用其他工具"


def _compact(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _bound_json(value: object, limit: int) -> str:
    compact = _compact(value)
    if len(compact) <= limit:
        return compact

    # 列表的末尾不能混入伪造的类节点。截断元数据与完整条目分开放。
    summary: dict[str, object] = {"truncated": True, "hint": _HINT}
    if isinstance(value, list):
        items: list[object] = []
        summary["items"] = items
        remaining = limit - len(_compact(summary))
        for item in value:
            cost = len(_compact(item)) + int(bool(items))
            if cost > remaining:
                break
            remaining -= cost
            items.append(item)
    elif isinstance(value, dict):
        # 错误消息即使需要截短，也要让模型辨认失败类别和需修正的字段。
        for key in ("ok", "reason", "field"):
            if key in value and len(_compact({**summary, key: value[key]})) <= limit:
                summary[key] = value[key]

    for candidate in (summary, {"truncated": True}, {}):
        text = _compact(candidate)
        if len(text) <= limit:
            return text
    return "0"  # limit == 1 时仍需可解析的 JSON。


def _text_prefix(text: str, capacity: int) -> str:
    if len(text) <= capacity:
        return text
    # 调用链、类关系和领域清单均按行渲染。首行本身超限才按字符兜底。
    boundary = text.rfind("\n", 0, capacity + 1)
    return text[:boundary if boundary > 0 else capacity]


def bound_tool_content(content: str, max_chars: int) -> str:
    """连同提示限制在 max_chars 字符内，错误 JSON 和类清单保持可解析。"""
    if max_chars < 1:
        raise ValueError("max_chars 必须为正数")
    if len(content) <= max_chars:
        return content
    try:
        value = json.loads(content)
    except ValueError:
        if max_chars <= len(_SUFFIX):
            return _HINT[:max_chars]
        return _text_prefix(content, max_chars - len(_SUFFIX)) + _SUFFIX
    return _bound_json(value, max_chars)


def _code_prefix(code: str, capacity: int) -> str:
    prefix = _text_prefix(code, capacity)
    end = len(prefix)
    # 单行超长时切在 OrderDTO 的中间，残缺的 Order 不能变成可引用的类名。
    if end < len(code) and (code[end].isalnum() or code[end] in "_$"):
        while end and (code[end - 1].isalnum() or code[end - 1] in "_$"):
            end -= 1
    return prefix[:end]


def render_method_body(data: MethodBody, max_chars: int | None = None) -> RenderedTool:
    """优先保留完整方法。只有第一个方法都放不下时才截到完整代码行。"""
    if max_chars is not None and max_chars < 1:
        raise ValueError("max_chars 必须为正数")
    if not data.methods:
        text = "（没有取到方法源码）" + (f"：{public_tool_note(data.note)}" if data.note else "")
        return RenderedTool(text if max_chars is None else bound_tool_content(text, max_chars))

    # 分开构造头部和源码，避免接口名、读取错误等文字参与源码引用校验。
    blocks: list[tuple[str, str]] = []
    for m in data.methods:
        if m.error:
            blocks.append((f"--- {m.uid}  读取失败：{public_tool_note(m.error)}", ""))
            continue
        header = f"--- {m.uid}  (第 {m.start_line}-{m.end_line} 行)\n"
        if m.resolved_from:
            header += f"    （接口 {m.resolved_from} 自动跳到了实现类）\n"
        blocks.append((header, m.code or ""))

    size = sum(len(h) + len(c) for h, c in blocks) + len(blocks) - 1
    suffix = ""
    if max_chars is not None and size > max_chars:
        suffix = _SUFFIX
        remaining = max_chars - len(_SUFFIX)
        if len(blocks[0][0]) > remaining:
            # 连方法签名都放不下，避免把半截 UID 当作下次可查询的锚点。
            return RenderedTool(_HINT[:max_chars])
        for i, (header, code) in enumerate(blocks):
            if len(header) + len(code) > remaining:
                blocks = blocks[:i] or [(header, _code_prefix(code, remaining - len(header)))]
                break
            remaining -= len(header) + len(code) + 1  # 方法之间有一个换行符

    content = "\n".join(header + code for header, code in blocks)
    source = "\n".join(code for _, code in blocks if code)
    return RenderedTool(content + suffix, source)
