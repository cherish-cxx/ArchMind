"""领域/能力契约：GET、camelCase query 参数、不透明能力 uid、显式 null 解析。"""

import httpx

from app.config import INTERNAL_TOKEN_HEADER
from app.tools.java_client import JavaClient


def _client(handler) -> JavaClient:
    c = JavaClient()
    c._client = httpx.AsyncClient(
        base_url="http://mock",
        transport=httpx.MockTransport(handler),
        headers={INTERNAL_TOKEN_HEADER: "t"},
        trust_env=False,
    )
    return c


async def test_list_domains_is_get_with_project_id():
    captured: dict = {}
    envelope = {
        "ok": True,
        "data": [
            {
                "areaUid": "order",
                "name": "订单",
                "kind": "business",
                "description": "订单域",
                "classCount": 12,
                "capabilityCount": 3,
            }
        ],
        "evidence": [],
        "truncated": False,
        "graphRev": 7,
    }

    def handler(req: httpx.Request) -> httpx.Response:
        captured["method"] = req.method
        captured["path"] = req.url.path
        captured["params"] = dict(req.url.params)
        return httpx.Response(200, json=envelope)

    env = await _client(handler).list_domains(7)

    assert captured["method"] == "GET"
    assert captured["path"] == "/internal/tools/domains"
    assert captured["params"] == {"projectId": "7"}
    assert env.ok is True
    assert env.graph_rev == 7
    assert env.data[0].capability_count == 3
    assert env.data[0].class_count == 12


async def test_get_domain_passes_area_uid_as_query_param():
    captured: dict = {}
    envelope = {
        "ok": True,
        "data": {
            "area": {
                "areaUid": "order",
                "name": "订单",
                "kind": "business",
                "description": "订单域",
                "classCount": 12,
                "capabilityCount": 1,
            },
            "capabilities": [],
            "areaCalls": [],
        },
        "evidence": [],
        "truncated": False,
        "graphRev": 7,
    }

    def handler(req: httpx.Request) -> httpx.Response:
        captured["method"] = req.method
        captured["path"] = req.url.path
        captured["params"] = dict(req.url.params)
        return httpx.Response(200, json=envelope)

    env = await _client(handler).get_domain(7, "order")

    assert captured["method"] == "GET"
    assert captured["path"] == "/internal/tools/domain"
    assert captured["params"] == {"projectId": "7", "areaUid": "order"}
    assert env.data.area.area_uid == "order"


async def test_list_capabilities_passes_optional_area_uid_and_limit():
    captured: dict = {"calls": []}
    envelope = {
        "ok": True,
        "data": [],
        "evidence": [],
        "truncated": False,
        "graphRev": 7,
    }

    def handler(req: httpx.Request) -> httpx.Response:
        captured["calls"].append(dict(req.url.params))
        return httpx.Response(200, json=envelope)

    c = _client(handler)
    # 不传 areaUid 时，params 里不应有该键
    await c.list_capabilities(7)
    assert captured["calls"][0] == {"projectId": "7", "limit": "40"}
    assert "areaUid" not in captured["calls"][0]

    # 显式 limit=3 时是字符串 "3"；带 areaUid 时原样出现
    await c.list_capabilities(7, area_uid="order", limit=3)
    assert captured["calls"][1] == {"projectId": "7", "limit": "3", "areaUid": "order"}


async def test_get_capability_keeps_opaque_capability_uid():
    """Review Focus #1：能力 uid 含空格、`#` 时原样出现在 query，不能被 path 截断。"""
    captured: dict = {}
    envelope = {
        "ok": True,
        "data": {
            "capability": {
                "capabilityUid": "SCHEDULED a.Job#run()",
                "name": "SCHEDULED a.Job#run()",
                "description": None,
                "areaUid": "order",
                "areaName": "订单",
                "entryUid": "a.Job#run()",
                "entryClassUid": "a.Job",
                "entryKind": "SCHEDULED",
                "memberCount": 0,
            },
            "members": [],
            "edges": [],
            "areaCalls": [],
        },
        "evidence": [],
        "truncated": False,
        "graphRev": 7,
    }

    def handler(req: httpx.Request) -> httpx.Response:
        captured["method"] = req.method
        captured["path"] = req.url.path
        captured["params"] = dict(req.url.params)
        return httpx.Response(200, json=envelope)

    env = await _client(handler).get_capability(7, "SCHEDULED a.Job#run()")

    assert captured["method"] == "GET"
    assert captured["path"] == "/internal/tools/capability"
    assert captured["params"]["capabilityUid"] == "SCHEDULED a.Job#run()"
    assert env.data.capability.capability_uid == "SCHEDULED a.Job#run()"


async def test_domain_detail_parses_explicit_nulls():
    """Java 显式发 null 的 description/entryKind 必须解析为 None，而不是报错。"""
    envelope = {
        "ok": True,
        "data": {
            "area": {
                "areaUid": "infrastructure",
                "name": "基础设施",
                "kind": "infrastructure",
                "description": None,
                "classCount": 40,
                "capabilityCount": 1,
            },
            "capabilities": [
                {
                    "capabilityUid": "GET /health",
                    "name": "GET /health",
                    "description": None,
                    "areaUid": "infrastructure",
                    "areaName": "基础设施",
                    "entryUid": None,
                    "entryClassUid": None,
                    "entryKind": None,
                    "memberCount": 0,
                }
            ],
            "areaCalls": [],
        },
        "evidence": [],
        "truncated": False,
        "graphRev": 7,
    }

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=envelope)

    env = await _client(handler).get_domain(7, "infrastructure")

    assert env.data.area.description is None
    cap = env.data.capabilities[0]
    assert cap.description is None
    assert cap.entry_kind is None
    assert cap.entry_uid is None
    assert cap.entry_class_uid is None
