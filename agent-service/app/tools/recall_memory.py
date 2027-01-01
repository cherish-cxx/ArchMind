"""本地只读记忆工具。查询由循环调度，跨请求的结果按模型调用顺序交付。"""
import json

from app.config import settings
from app.models.memory import MemoryHit

RECALL = "recall_memory"
MAX_TOOL_MESSAGE_CHARS = 8000
RECALL_DEF = {
    "type": "function",
    "function": {
        "name": RECALL,
        "description": "查找当前用户在本项目中已保存的历史事实。仅返回本轮新命中的正文。",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "minLength": 1,
                    "description": "要回忆的具体对象与问题，例如「订单超时为何选用延迟消息」。",
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
}


def parse_query(arguments: str) -> str | None:
    """无效调用交给循环统一返回 invalid_arguments，不参与查询和计费。"""
    try:
        args = json.loads(arguments)
    except (ValueError, RecursionError):
        return None
    if not isinstance(args, dict) or args.keys() != {"query"}:
        return None
    query = args["query"]
    if not isinstance(query, str):
        return None
    return query.strip() or None


class RecallDelivery:
    """每轮创建一次。只为完整装入工具消息的条目记账。"""

    def __init__(self) -> None:
        self._seen: set[int] = set()
        self._chars = 0

    @property
    def full(self) -> bool:
        return (len(self._seen) >= settings.memory_recall_max_items
                or self._chars >= settings.memory_recall_max_chars)

    def deliver(self, status: str, hits: list[MemoryHit], reason: str | None = None) -> dict:
        memories = []
        payload = {"status": status, "memories": memories}
        if reason:
            payload["reason"] = reason
        if status not in ("ok", "duplicate"):
            return payload

        # 先收齐已见 ID，确保计算 JSON 长度时已包含这部分元数据。
        seen = list(dict.fromkeys(h.id for h in hits if h.id in self._seen))
        if seen:
            payload["alreadySeen"] = seen
        if status == "duplicate":
            return payload

        for hit in hits:
            if hit.id in self._seen:
                continue
            if len(memories) >= settings.memory_top_k:
                break
            if self.full or self._chars + len(hit.text) > settings.memory_recall_max_chars:
                break
            memories.append({
                "id": hit.id, "type": hit.type.value.lower(),
                "text": hit.text, "subjects": list(hit.subject_uids),
            })
            if len(json.dumps(payload, ensure_ascii=False)) > MAX_TOOL_MESSAGE_CHARS:
                memories.pop()
                break
            self._seen.add(hit.id)
            self._chars += len(hit.text)

        if not memories:
            if not hits:
                payload["status"] = "empty"
            elif all(hit.id in self._seen for hit in hits):
                payload["status"] = "duplicate"
            else:
                payload["status"] = "budget_exceeded"
        return payload
