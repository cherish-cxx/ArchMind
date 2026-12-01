# R9 领域/能力问答实现计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 让 Agent 能按用户问题在全部业务领域中定位相关领域，再在该领域内定位能力，并对领域或具体能力做有证据的进一步讲解。

**Architecture:** 采用「工具化两级下钻 + 复用现有能力向量」：Java 新增四个只读内部查询（领域列表、领域详情、能力列表、能力详情），Python 把它们注册成四个 function calling 工具；轮首能力向量仍做快速锚点，模型在循环内按需下钻。领域/能力 uid 只用于导航，引用仍只认 Java 返回 evidence 里的类/方法 uid。

**Tech Stack:** Java 21 + Spring Boot + Neo4j Driver；Python 3.12 + Pydantic + FastAPI + httpx；pytest；JUnit 5 + Mockito。

**Spec:** `记录每日工作/复杂到可探索/开发路线图.md` R9 节，以及 2026-12-01 对话决策：用户要的是「从所有领域定位相关领域 / 在领域内定位能力 / 对领域或能力进一步讲解」，不是一次性跨领域用户旅程。

## Global Constraints

- 只读：本计划不新增任何写 Neo4j 的语句，不修改 R8 分析管线。
- Python 不直连 Neo4j / MySQL；所有领域与能力数据走 Java `/internal/tools/*`。
- 内部接口只接收 `projectId + args`，不接收 JWT / userId；租户边界由 Java 的 `CheckProjectUtil` 守。
- 参数 key 必须是 camelCase（Java 用 `strArg`/`intArg` 取值，找不到会静默吃默认值）。
- Java「工具答不了」必须返回 HTTP 200 + `ok:false`，不能抛 500；只有意外异常才走 500。
- 能力 uid 是不透明字符串，可能含空格、`/`、`#`：只能放 query 参数或 Cypher 参数，不能拼进 URL path。
- 领域 uid（`areaUid`）与能力 uid（`capabilityUid`）不是类 uid，不能进 `citedUids`，也不能作为 `call-chain`/`method-body` 的起点；可引用的只有 evidence 里的类/方法 uid。
- 工具名用连字符（与 `class-relations`/`call-chain` 一致）；每个 `ToolSpec` 必须有 `description` 与 `input_schema`。
- 不修改前端；不改 R7 MCP 工具（MCP 领域视图按路线图与 R7.2 一起做）。
- 提交信息约定：每个提交末尾带 `Co-Authored-By: Claude Haiku 4.5 (1M context) <noreply@anthropic.com>`。

## Review Focus

以下是本计划测试必须钉住、否则最容易在真实使用中咬人的输入/条件：

1. **能力 uid 含空格与 `#`** —— 例如 `SCHEDULED a.Job#run()`，必须原样到达 Java，不能被 URL path 截断或二次编码。
2. **未知 `areaUid` / `capabilityUid`** —— 必须得到 `ok:false` + 可读 note，不能 500，也不能返回空数据让模型误以为「这个领域没有能力」。
3. **能力列表超过 `limit`** —— 必须 `truncated=true`，模型回答要说明「以上不是全部」。
4. **基础设施领域没有能力** —— `get-domain` 返回空 `capabilities` 且保留领域描述，模型不能编造能力。
5. **模型把领域/能力 uid 写进 `citedUids`** —— guard 必须丢掉，引用只能落在类/方法 uid 上。
6. **跨租户或未分析项目** —— Java 拒绝，工具返回 `ok:false`，不能泄露任何图数据。

## File Structure

| 文件 | 责任 |
| --- | --- |
| `ArchMind/.../dto/response/DomainSummaryDto.java` | 领域摘要：uid/名称/类型/描述/类数/能力数 |
| `ArchMind/.../dto/response/CapabilitySummaryDto.java` | 能力摘要：能力 uid、入口方法 uid、入口类 uid、入口类型、成员数 |
| `ArchMind/.../dto/response/DomainDetailDto.java` | 领域详情：摘要 + 能力摘要列表 + 跨领域调用 |
| `ArchMind/.../dto/response/CapabilityDetailDto.java` | 能力详情：摘要 + 成员类 + 成员边 + 跨领域调用 |
| `ArchMind/.../service/domain/DomainQueryService.java` | 新增四个只读查询方法 |
| `ArchMind/.../service/impl/DomainQueryServiceImpl.java` | 四个 Cypher + 可脱库测试的纯函数装配 |
| `ArchMind/.../service/domain/DomainEvidenceBuilder.java` | 领域/能力结果 → evidence（纯函数） |
| `ArchMind/.../controller/InternalToolController.java` | 四个内部 GET 端点，薄适配 + 参数校验 |
| `agent-service/app/models/domain.py` | Python 侧契约模型（领域/能力/边/跨领域调用） |
| `agent-service/app/tools/java_client.py` | 四个 Java 客户端方法（GET + query 参数） |
| `agent-service/app/tools/schemas.py` | 四个工具的 input_schema |
| `agent-service/app/tools/registry.py` | 四个 ToolSpec + 执行体 |
| `agent-service/app/core/prompt.py` | 领域/能力结果的专用渲染 + 工具使用指引 |
| `agent-service/app/core/agent_loop.py` | 已知实体补充入口类；`_UID_FIELDS` 增加 `entryClassUid` |
| `agent-service/tests/*` | 契约、执行、渲染、真实 Java 集成测试 |

---

### Task 1: Java 领域/能力查询核心

**为什么：** Agent 现在只有能力卡片分页接口，拿不到「全部领域一句话」「某领域的能力清单」「某能力的成员与跨领域调用」。没有这层数据，模型无法完成两级定位。

**解决的问题：** 现有 `/api/project/{id}/domain-map` 是前端形状（嵌套、字段叫 `uid`），且没有领域详情/能力平铺清单；直接复用会把前端契约和 Agent 契约绑死。

**实现方案：** 在 `DomainQueryService` 增加四个只读方法，Cypher 只读 `BusinessArea`/`Capability`/`Class`/`Method`/`Endpoint`；行到 DTO 的映射保持纯函数，便于脱库单测。Agent 专用 DTO 用 `areaUid`/`capabilityUid` 命名，避免与类 uid 混淆。

**Files:**
- Create: `ArchMind/src/main/java/com/example/archmind/dto/response/DomainSummaryDto.java`
- Create: `ArchMind/src/main/java/com/example/archmind/dto/response/CapabilitySummaryDto.java`
- Create: `ArchMind/src/main/java/com/example/archmind/dto/response/DomainDetailDto.java`
- Create: `ArchMind/src/main/java/com/example/archmind/dto/response/CapabilityDetailDto.java`
- Modify: `ArchMind/src/main/java/com/example/archmind/service/domain/DomainQueryService.java`
- Modify: `ArchMind/src/main/java/com/example/archmind/service/impl/DomainQueryServiceImpl.java`
- Test: `ArchMind/src/test/java/com/example/archmind/service/impl/DomainQueryServiceImplTest.java`

**Interfaces:**
- Produces:
  - `List<DomainSummaryDto> listDomains(Long projectId)`
  - `DomainDetailDto domainDetail(Long projectId, String areaUid)`
  - `List<CapabilitySummaryDto> listCapabilities(Long projectId, String areaUid, int limit)`
  - `CapabilityDetailDto capabilityDetail(Long projectId, String capabilityUid)`
- `DomainSummaryDto(String areaUid, String name, String kind, String description, int classCount, int capabilityCount)`
- `CapabilitySummaryDto(String capabilityUid, String name, String description, String areaUid, String areaName, String entryUid, String entryClassUid, String entryKind, int memberCount)`
- `DomainDetailDto(DomainSummaryDto area, List<CapabilitySummaryDto> capabilities, List<AreaCallDto> areaCalls)`
- `CapabilityDetailDto(CapabilitySummaryDto capability, List<MemberDto> members, List<EdgeDto> edges, List<AreaCallDto> areaCalls)`

- [ ] **Step 1: 创建四个 DTO（record）**

每个 record 带一行 Javadoc，说明「领域/能力 uid 不是类 uid」。

- [ ] **Step 2: 在 `DomainQueryService` 加四个方法签名，在 `DomainQueryServiceImpl` 加抛 `UnsupportedOperationException` 的桩**

目的：让测试先能编译，随后用失败测试钉住行为。

- [ ] **Step 3: 写失败测试**

在 `DomainQueryServiceImplTest` 增加：

```java
@Test
void assembleDomainSummariesCountsCapabilitiesAndClasses() {
    var rows = List.of(
        Map.of("areaUid", "order", "areaName", "订单", "kind", "business",
               "description", "订单域", "classCount", 12L, "capabilityCount", 3L),
        Map.of("areaUid", "infrastructure", "areaName", "基础设施", "kind", "infrastructure",
               "description", "基础设施", "classCount", 40L, "capabilityCount", 0L));
    var summaries = DomainQueryServiceImpl.assembleDomainSummaries(rows);
    assertEquals(List.of("infrastructure", "order"),
                 summaries.stream().map(DomainSummaryDto::areaUid).toList());
    assertEquals(3, summaries.get(1).capabilityCount());
}

@Test
void assembleDomainDetailKeepsCapabilitylessArea() {
    var rows = List.of(Map.of(
        "areaUid", "infrastructure", "areaName", "基础设施", "kind", "infrastructure",
        "description", "公共设施", "classCount", 40L));
    var detail = DomainQueryServiceImpl.assembleDomainDetail(rows, List.of());
    assertEquals("infrastructure", detail.area().areaUid());
    assertTrue(detail.capabilities().isEmpty());
}

@Test
void assembleCapabilityListSortsByAreaThenCapability() {
    var rows = List.of(
        Map.of("capUid", "POST /pay", "capName", "POST /pay", "areaUid", "pay",
               "areaName", "支付", "entryUid", "p.PayController#pay()",
               "entryKind", "HTTP", "memberCount", 2L),
        Map.of("capUid", "GET /items", "capName", "GET /items", "areaUid", "item",
               "areaName", "商品", "entryUid", "i.ItemController#list()",
               "entryKind", "HTTP", "memberCount", 1L));
    var caps = DomainQueryServiceImpl.assembleCapabilitySummaries(rows);
    assertEquals("i.ItemController", caps.get(0).entryClassUid());
    assertEquals("POST /pay", caps.get(1).capabilityUid());
}

@Test
void assembleCapabilityDetailDerivesEntryClassUidAndSortsMembers() {
    var cap = Map.of("capUid", "SCHEDULED a.Job#run()", "capName", "SCHEDULED a.Job#run()",
                     "areaUid", "order", "areaName", "订单", "entryUid", "a.Job#run()",
                     "entryKind", "SCHEDULED");
    var members = List.of(
        Map.of("uid", "a.Service", "name", "Service", "depth", 1L, "role", "business"),
        Map.of("uid", "a.Job", "name", "Job", "depth", 0L, "role", "entry"));
    var edges = List.of(Map.of("fromUid", "a.Job", "toUid", "a.Service"));
    var areaCalls = List.of(Map.of("toAreaUid", "pay", "toAreaName", "支付",
                                   "count", 2L, "fromClassUids", List.of("a.Service")));
    var detail = DomainQueryServiceImpl.assembleCapabilityDetail(cap, members, edges, areaCalls);
    assertEquals("a.Job", detail.capability().entryClassUid());
    assertEquals(List.of("a.Job", "a.Service"),
                 detail.members().stream().map(MemberDto::uid).toList());
    assertEquals("pay", detail.areaCalls().get(0).toAreaUid());
}
```

- [ ] **Step 4: 跑测试确认失败**

Run: `cd ArchMind && mvn -q -Dtest=DomainQueryServiceImplTest test`
Expected: FAIL，静态装配方法不存在或抛 `UnsupportedOperationException`。

- [ ] **Step 5: 实现四个查询与装配函数**

Cypher 要点：

```cypher
// DOMAIN_SUMMARY
MATCH (a:BusinessArea {projectId:$pid})
OPTIONAL MATCH (ac:Class {projectId:$pid})-[:BELONGS_TO]->(a)
WITH a, count(DISTINCT ac) AS classCount
OPTIONAL MATCH (cap:Capability {projectId:$pid})-[:IN_AREA]->(a)
RETURN a.uid AS areaUid, a.name AS areaName, a.kind AS kind, a.description AS description,
       classCount, count(DISTINCT cap) AS capabilityCount
ORDER BY areaUid
```

```cypher
// DOMAIN_DETAIL（能力为可空行；count(DISTINCT c) 防 e 的笛卡尔放大）
MATCH (a:BusinessArea {projectId:$pid, uid:$areaUid})
OPTIONAL MATCH (ac:Class {projectId:$pid})-[:BELONGS_TO]->(a)
WITH a, count(DISTINCT ac) AS classCount
OPTIONAL MATCH (cap:Capability {projectId:$pid})-[:IN_AREA]->(a)
OPTIONAL MATCH (c:Class {projectId:$pid})-[:PART_OF_CAPABILITY]->(cap)
OPTIONAL MATCH (e:Endpoint {projectId:$pid}) WHERE e.uid = cap.uid
RETURN a.uid AS areaUid, a.name AS areaName, a.kind AS kind, a.description AS description,
       classCount, cap.uid AS capUid, cap.name AS capName, cap.description AS capDescription,
       cap.entryUid AS entryUid, head(collect(DISTINCT e.kind)) AS entryKind,
       count(DISTINCT c) AS memberCount
ORDER BY capUid
```

```cypher
// CAPABILITY_LIST（areaUid 为 null 表示全项目；LIMIT 由调用方多取一条判断截断）
MATCH (cap:Capability {projectId:$pid})-[:IN_AREA]->(a:BusinessArea {projectId:$pid})
WHERE $areaUid IS NULL OR a.uid = $areaUid
OPTIONAL MATCH (c:Class {projectId:$pid})-[:PART_OF_CAPABILITY]->(cap)
OPTIONAL MATCH (e:Endpoint {projectId:$pid}) WHERE e.uid = cap.uid
RETURN cap.uid AS capUid, cap.name AS capName, cap.description AS capDescription,
       a.uid AS areaUid, a.name AS areaName, cap.entryUid AS entryUid,
       head(collect(DISTINCT e.kind)) AS entryKind, count(DISTINCT c) AS memberCount
ORDER BY areaUid, capUid
LIMIT $limit
```

```cypher
// CAPABILITY_DETAIL 摘要（成员/边/跨领域调用复用已有的 CAPABILITY_MEMBERS / CAPABILITY_EDGES / AREA_CALLS）
MATCH (cap:Capability {projectId:$pid, uid:$capUid})-[:IN_AREA]->(a:BusinessArea {projectId:$pid})
OPTIONAL MATCH (e:Endpoint {projectId:$pid}) WHERE e.uid = cap.uid
RETURN cap.uid AS capUid, cap.name AS capName, cap.description AS capDescription,
       a.uid AS areaUid, a.name AS areaName, cap.entryUid AS entryUid,
       head(collect(DISTINCT e.kind)) AS entryKind
```

装配规则：
- `entryClassUid` = `entryUid` 第一个 `#` 左边；`entryUid` 为空则为 null。
- 领域摘要按 `areaUid` 升序；能力列表按 `areaUid`、`capabilityUid` 升序。
- 领域详情保留「没有能力的领域」一行；能力详情成员按 `depth`、再按 `uid` 排序。
- 能力不存在时抛 `BusinessException("能力不存在: " + uid)`；领域不存在时抛 `BusinessException("领域不存在: " + areaUid)`。
- `listCapabilities` 的 `limit` 在 service 内夹到 1..201（控制器会传 `limit+1` 用于判断截断）。
- `listCapabilities` 在 `areaUid` 非空时先校验领域存在；不存在必须抛 `BusinessException`，不能返回空列表冒充「该领域没有能力」。

- [ ] **Step 6: 跑测试确认通过**

Run: `cd ArchMind && mvn -q -Dtest=DomainQueryServiceImplTest test`
Expected: PASS（4 个测试全绿）。

- [ ] **Step 7: 提交**

```bash
git add ArchMind/src/main/java/com/example/archmind/dto/response/DomainSummaryDto.java \
        ArchMind/src/main/java/com/example/archmind/dto/response/CapabilitySummaryDto.java \
        ArchMind/src/main/java/com/example/archmind/dto/response/DomainDetailDto.java \
        ArchMind/src/main/java/com/example/archmind/dto/response/CapabilityDetailDto.java \
        ArchMind/src/main/java/com/example/archmind/service/domain/DomainQueryService.java \
        ArchMind/src/main/java/com/example/archmind/service/impl/DomainQueryServiceImpl.java \
        ArchMind/src/test/java/com/example/archmind/service/impl/DomainQueryServiceImplTest.java
git commit -m "feat(domain): add agent domain and capability queries" \
  -m "Co-Authored-By: Claude Haiku 4.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 2: 内部工具端点与 evidence

**为什么：** Python 不能直连 Neo4j；领域/能力数据必须经 Java 内部接口下传。没有 evidence，模型引用的类会被 guard 全部丢掉，讲解就退化成无出处的概述。

**解决的问题：** 现有 `/internal/tools/*` 只有 `capabilities/cards`，且没有领域详情；新增端点要同时解决「业务失败不 500」和「类级 evidence 可引用」。

**实现方案：** 在 `InternalToolController` 增加四个 GET 端点；evidence 构造抽成纯函数 `DomainEvidenceBuilder`，便于单测。领域摘要不含类 uid，所以 `list-domains` 返回空 evidence；`get-domain`/`list-capabilities` 为每个入口类发 CLASS evidence；`get-capability` 为成员类发 CLASS、成员边发 EDGE。

**Files:**
- Create: `ArchMind/src/main/java/com/example/archmind/service/domain/DomainEvidenceBuilder.java`
- Modify: `ArchMind/src/main/java/com/example/archmind/controller/InternalToolController.java`
- Test: `ArchMind/src/test/java/com/example/archmind/service/domain/DomainEvidenceBuilderTest.java`
- Test: `ArchMind/src/test/java/com/example/archmind/controller/InternalToolControllerDomainTest.java`

**Interfaces:**
- Consumes: Task 1 的四个 service 方法。
- Produces:
  - `GET /internal/tools/domains?projectId=`
  - `GET /internal/tools/domain?projectId=&areaUid=`
  - `GET /internal/tools/capabilities?projectId=&areaUid=&limit=`
  - `GET /internal/tools/capability?projectId=&capabilityUid=`
  - `DomainEvidenceBuilder.forCapabilities(List<CapabilitySummaryDto>)`
  - `DomainEvidenceBuilder.forCapabilityDetail(CapabilityDetailDto)`

- [ ] **Step 1: 写 evidence 纯函数失败测试**

```java
class DomainEvidenceBuilderTest {
    @Test
    void forCapabilitiesEmitsClassEvidenceForEntryClasses() {
        var caps = List.of(new CapabilitySummaryDto("POST /orders", "POST /orders", "d",
                "order", "订单", "o.OrderController#create()", "o.OrderController", "HTTP", 2));
        var evidence = DomainEvidenceBuilder.forCapabilities(caps);
        assertEquals(1, evidence.size());
        assertEquals("CLASS", evidence.get(0).getKind());
        assertEquals("o.OrderController", evidence.get(0).getFrom());
    }

    @Test
    void forCapabilityDetailEmitsMembersAndEdges() {
        var cap = new CapabilitySummaryDto("POST /orders", "POST /orders", "d",
                "order", "订单", "o.C#create()", "o.C", "HTTP", 2);
        var detail = new CapabilityDetailDto(cap,
                List.of(new MemberDto("o.C", "C", 0, "entry"),
                        new MemberDto("o.S", "S", 1, "business")),
                List.of(new EdgeDto("o.C", "o.S")), List.of());
        var evidence = DomainEvidenceBuilder.forCapabilityDetail(detail);
        assertEquals(3, evidence.size()); // 2 CLASS + 1 EDGE
        assertTrue(evidence.stream().anyMatch(e -> "EDGE".equals(e.getKind())));
    }

    @Test
    void evidenceNeverContainsAreaOrCapabilityUids() {
        var cap = new CapabilitySummaryDto("POST /orders", "POST /orders", "d",
                "order", "订单", "o.C#create()", "o.C", "HTTP", 2);
        var detail = new CapabilityDetailDto(cap, List.of(), List.of(), List.of());
        var all = new ArrayList<>(DomainEvidenceBuilder.forCapabilities(List.of(cap)));
        all.addAll(DomainEvidenceBuilder.forCapabilityDetail(detail));
        assertTrue(all.stream().noneMatch(e ->
                "order".equals(e.getFrom()) || "POST /orders".equals(e.getFrom())));
    }
}
```

- [ ] **Step 2: 写控制器失败测试（Mockito 直接构造）**

`InternalToolControllerDomainTest` 用 `Mockito.mock(...)` 构造控制器，覆盖：
- `domains` 返回 `ok:true` 且 `graphRev=7`；
- `domain` 的 `areaUid` 为空 → `ok:false`，service 不被调用；
- `capability` 的 `capabilityUid` 为空 → `ok:false`；
- `capabilities` 传 `limit=2`、service 返回 3 条 → 返回 2 条且 `truncated=true`；
- `checkProjectExists` 抛 `BusinessException`（未知/跨租户项目）→ `ok:false`，不返回任何数据；
- `list-capabilities` 传不存在的 `areaUid` → `ok:false`（服务层领域存在性校验抛出），不能返回空列表；
- service 抛 `BusinessException` → `ok:false`，`note` 保留原因。

```java
@Test
void capabilitiesCapsLimitAndMarksTruncated() {
    var svc = mock(DomainQueryService.class);
    when(svc.listCapabilities(1L, null, 3)).thenReturn(List.of(cap("a"), cap("b"), cap("c")));
    var controller = controller(svc);
    var env = controller.capabilities(1L, null, 2);
    assertTrue(env.isTruncated());
    assertEquals(2, env.getData().size());
}
```

- [ ] **Step 3: 跑测试确认失败**

Run: `cd ArchMind && mvn -q -Dtest=DomainEvidenceBuilderTest,InternalToolControllerDomainTest test`
Expected: FAIL（类/方法不存在，编译失败）。

- [ ] **Step 4: 实现 evidence builder 与四个端点**

端点规则：
- 参数空白：直接 `ToolEnvelope.failure("缺少参数 areaUid")` / `"缺少参数 capabilityUid"`。
- `limit` 默认 40，夹在 1..200；`listCapabilities(projectId, areaUid, limit + 1)` 后切片并设置 `truncated`。
- 所有成功/失败信封都 `stamp(..., projectId)` 盖 `graphRev`。
- `BusinessException` 捕获后返回 `ToolEnvelope.failure(e.getMessage())`，记录 `log.warn`。

Evidence 规则：
- `forCapabilities`：每个非空 `entryClassUid` 一条 `CLASS`，去重。
- `forCapabilityDetail`：每个成员 uid 一条 `CLASS`；每条边一条 `EDGE`（`rel="CALLS"`，count 留空），去重。
- `list-domains` 不产生 evidence（领域 uid 不可引用）。

- [ ] **Step 5: 跑测试确认通过**

Run: `cd ArchMind && mvn -q -Dtest=DomainEvidenceBuilderTest,InternalToolControllerDomainTest test`
Expected: PASS。

- [ ] **Step 6: 提交**

```bash
git add ArchMind/src/main/java/com/example/archmind/service/domain/DomainEvidenceBuilder.java \
        ArchMind/src/main/java/com/example/archmind/controller/InternalToolController.java \
        ArchMind/src/test/java/com/example/archmind/service/domain/DomainEvidenceBuilderTest.java \
        ArchMind/src/test/java/com/example/archmind/controller/InternalToolControllerDomainTest.java
git commit -m "feat(api): expose internal domain and capability tools" \
  -m "Co-Authored-By: Claude Haiku 4.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 3: Python 契约模型与 Java 客户端

**为什么：** Python 是 Agent 的编排层，必须有与 Java 响应逐字段对齐的模型；否则 `null` 字段、能力 uid 里的特殊字符会在边界处静默丢数据。

**解决的问题：** 现有 `models/tool.py` 没有领域/能力形状；`JavaClient` 没有这四个读接口。契约测试要先钉住「GET、query 参数、camelCase、null 兼容」。

**实现方案：** 新建 `app/models/domain.py`，全部继承 `CamelModel`（蛇形字段 ↔ 驼峰 JSON），可为空字段一律 `| None`。`JavaClient` 复用 `_send("GET", ...)`，能力 uid 通过 `params` 交给 httpx 编码。

**Files:**
- Create: `agent-service/app/models/domain.py`
- Modify: `agent-service/app/tools/java_client.py`
- Test: `agent-service/tests/test_domain_contract.py`

**Interfaces:**
- Consumes: Task 2 的四个内部端点。
- Produces:
  - `DomainSummary(area_uid, name, kind, description, class_count, capability_count)`
  - `CapabilitySummary(capability_uid, name, description, area_uid, area_name, entry_uid, entry_class_uid, entry_kind, member_count)`
  - `DomainDetail(area, capabilities, area_calls)`
  - `CapabilityDetail(capability, members, edges, area_calls)`
  - `CapabilityEdge(from_uid, to_uid)`（Java `EdgeDto` 就叫 `fromUid`/`toUid`）
  - `AreaCall(to_area_uid, to_area_name, count, from_class_uids)`
  - `JavaClient.list_domains(project_id) -> ToolEnvelope[list[DomainSummary]]`
  - `JavaClient.get_domain(project_id, area_uid) -> ToolEnvelope[DomainDetail]`
  - `JavaClient.list_capabilities(project_id, area_uid=None, limit=40) -> ToolEnvelope[list[CapabilitySummary]]`
  - `JavaClient.get_capability(project_id, capability_uid) -> ToolEnvelope[CapabilityDetail]`

- [ ] **Step 1: 写失败契约测试**

`tests/test_domain_contract.py` 用 `httpx.MockTransport`，至少覆盖：

```python
async def test_list_domains_is_get_with_project_id():
    # GET /internal/tools/domains?projectId=7；data 解析出 capabilityCount
async def test_get_domain_passes_area_uid_as_query_param():
    # params == {"projectId": "7", "areaUid": "order"}
async def test_list_capabilities_passes_optional_area_uid_and_limit():
    # 不传 areaUid 时 params 里没有 areaUid；传了 limit=3 时是字符串 "3"
async def test_get_capability_keeps_opaque_capability_uid():
    # capabilityUid = "SCHEDULED a.Job#run()" 原样出现在 query 参数里
async def test_domain_detail_parses_explicit_nulls():
    # description/entryKind 为 null 时模型字段仍是 None，不报错
```

- [ ] **Step 2: 跑测试确认失败**

Run: `cd agent-service && python -m pytest tests/test_domain_contract.py -q`
Expected: FAIL（`list_domains` 等方法不存在）。

- [ ] **Step 3: 创建模型**

`CapabilityEdge` 的字段是 `from_uid` / `to_uid`（与 Java `EdgeDto.fromUid/toUid` 对齐）；其余可为空字段用 `| None` 承接 Java 显式 null。

- [ ] **Step 4: 实现四个客户端方法**

路径常量放在现有 `_PATH_*` 区域：

```python
_PATH_DOMAINS = f"{_PREFIX}/domains"
_PATH_DOMAIN = f"{_PREFIX}/domain"
_PATH_CAPABILITIES = f"{_PREFIX}/capabilities"
_PATH_CAPABILITY = f"{_PREFIX}/capability"
```

`get_capability` 必须把 `capabilityUid` 放 `params`，**不能**拼进 path，也不能 trim/quote。

- [ ] **Step 5: 跑测试确认通过**

Run: `cd agent-service && python -m pytest tests/test_domain_contract.py -q`
Expected: PASS（5 个测试全绿）。

- [ ] **Step 6: 提交**

```bash
git add agent-service/app/models/domain.py agent-service/app/tools/java_client.py \
        agent-service/tests/test_domain_contract.py
git commit -m "feat(agent): add domain contract models and java client" \
  -m "Co-Authored-By: Claude Haiku 4.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 4: 工具注册与执行

**为什么：** 只有注册进 `ToolSpec` 的工具，模型才能在 `tools` 参数里看到并调用；否则领域查询能力对 Agent 不存在。

**解决的问题：** 现有 `TOOLS` 只有 5 个数据工具，且 `test_tool_specs.py` 把工具集合写死。新增工具必须同步 schema、执行体、描述和测试期望，否则模型会拿到过期契约。

**实现方案：** 四个工具全部 `needs_anchor=False`（起点不是类 uid），参数用 `areaUid`/`capabilityUid` 命名，避免与类级锚点校验冲突；执行体直接转调 `JavaClient`。

**Files:**
- Modify: `agent-service/app/tools/schemas.py`
- Modify: `agent-service/app/tools/registry.py`
- Test: `agent-service/tests/test_tool_specs.py`
- Test: `agent-service/tests/test_executor.py`
- Test: `agent-service/tests/test_agent_loop.py`（更新 `test_definitions_cover_data_tools_and_answer` 的期望工具集合）
- Test: `agent-service/tests/fakes.py`

**Interfaces:**
- Consumes: Task 3 的四个客户端方法。
- Produces: `TOOLS["list-domains" | "get-domain" | "list-capabilities" | "get-capability"]`

- [ ] **Step 1: 更新失败测试**

`test_tool_specs.py`：

```python
EXPECTED_TOOLS = {
    "overview", "classes", "class-relations", "call-chain", "method-body",
    "list-domains", "get-domain", "list-capabilities", "get-capability",
}

def test_domain_tools_have_no_anchor_and_required_args():
    assert "required" not in TOOLS["list-domains"].input_schema
    assert TOOLS["get-domain"].input_schema["required"] == ["areaUid"]
    assert TOOLS["get-capability"].input_schema["required"] == ["capabilityUid"]
    assert TOOLS["list-capabilities"].input_schema["properties"]["limit"]["default"] == 40
```

`test_executor.py` 增加：
- `test_list_domains_executes_without_anchor`
- `test_get_domain_passes_area_uid`
- `test_get_capability_passes_capability_uid_untouched`
- `test_get_domain_missing_area_uid_fails_before_java`
- `test_list_capabilities_defaults_limit`

`fakes.py` 的 `FakeJava` 增加四个方法与 `ok_domains()` / `ok_domain_detail()` / `ok_capabilities()` / `ok_capability_detail()` 信封构造。

`test_agent_loop.py::test_definitions_cover_data_tools_and_answer` 里写死了旧工具集合，必须同步加入四个新工具，否则全量测试会红。

- [ ] **Step 2: 跑测试确认失败**

Run: `cd agent-service && python -m pytest tests/test_tool_specs.py tests/test_executor.py -q`
Expected: FAIL（工具不存在）。

- [ ] **Step 3: 实现 schemas**

```python
"list-domains": {"type": "object", "properties": {}, "additionalProperties": False},
"get-domain": {
    "type": "object",
    "properties": {"areaUid": {"type": "string", "description": "领域 uid，从 list-domains 或检索候选获得。"}},
    "required": ["areaUid"], "additionalProperties": False,
},
"list-capabilities": {
    "type": "object",
    "properties": {
        "areaUid": {"type": "string", "description": "可选。只列该领域的能力；不传则列全项目。"},
        "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 40,
                  "description": "返回能力数量上限，超出用 truncated 标记。"},
    },
    "additionalProperties": False,
},
"get-capability": {
    "type": "object",
    "properties": {"capabilityUid": {"type": "string", "description": "能力 uid（不是类 uid），从 get-domain / list-capabilities / 检索候选获得。"}},
    "required": ["capabilityUid"], "additionalProperties": False,
},
```

- [ ] **Step 4: 实现执行体与 ToolSpec**

描述必须写明「什么时候用、和相邻工具怎么区分」：
- `list-domains`：用户问「这个项目有哪些业务 / 某业务在哪」且没有明确领域时先用。
- `get-domain`：已知领域 uid，要看该领域的能力清单与跨领域调用。
- `list-capabilities`：语义检索不可用或要穷举能力时用；可按领域过滤。
- `get-capability`：已知能力 uid，要看入口、成员、成员间调用与跨领域调用；要源码再调 `method-body`。

- [ ] **Step 5: 跑测试确认通过**

Run: `cd agent-service && python -m pytest tests/test_tool_specs.py tests/test_executor.py -q`
Expected: PASS。

- [ ] **Step 6: 提交**

```bash
git add agent-service/app/tools/schemas.py agent-service/app/tools/registry.py \
        agent-service/tests/test_tool_specs.py agent-service/tests/test_executor.py \
        agent-service/tests/fakes.py
git commit -m "feat(agent): register domain and capability tools" \
  -m "Co-Authored-By: Claude Haiku 4.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 5: 提示词与结果渲染

**为什么：** 工具能被调用还不够；模型需要知道「先领域再能力」的顺序，也需要能读懂的领域/能力结果。否则它会把 `areaUid` 当类 uid 去调 `call-chain`，或者把能力 uid 写进引用。

**解决的问题：** 现有系统提示只讲类级工具；`render_tool_result` 对领域/能力只能走 JSON 兜底，token 高且层次不清。`_seed_known` 只加入能力入口方法 uid，没有加入入口类 uid。

**实现方案：** 在 `prompt.py` 增加三个专用渲染函数；在 `agent_system` 增加两条规则（领域工具的使用顺序、哪些 uid 不能引用）；在 `agent_loop._seed_known` 加入入口类 owner；`_UID_FIELDS` 增加 `entryClassUid`。

**Files:**
- Modify: `agent-service/app/core/prompt.py`
- Modify: `agent-service/app/core/agent_loop.py`
- Test: `agent-service/tests/test_domain_prompt.py`

**Interfaces:**
- Consumes: Task 3 的 `DomainSummary` / `CapabilitySummary` / `DomainDetail` / `CapabilityDetail`。
- Produces: `_render_domains`、`_render_domain_detail`、`_render_capability_detail`（模块内私有）。

- [ ] **Step 1: 写失败测试**

```python
def test_render_domains_lists_capability_counts():
    text = _render_domains([DomainSummary(area_uid="order", name="订单",
        description="订单域", class_count=12, capability_count=3)])
    assert "订单" in text and "3 个能力" in text and "order" in text

def test_render_domain_detail_includes_capabilities_and_area_calls():
    text = _render_domain_detail(detail_with_one_capability_and_area_call())
    assert "POST /orders" in text and "跨领域调用" in text

def test_render_capability_detail_includes_members_and_edges():
    text = _render_capability_detail(detail_with_two_members_and_edge())
    assert "o.C" in text and "o.S" in text and "o.C → o.S" in text

def test_system_prompt_points_to_domain_tools():
    prompt = agent_system(AgentContext(conversation_id="c", project_id=1))
    assert "list-domains" in prompt and "capabilityUid" in prompt

def test_seed_known_includes_capability_entry_class():
    retrieval = Retrieval(capabilities=[CapabilityCandidate(
        uid="POST /orders", name="POST /orders", description=None,
        area_uid="order", area_name="订单", entry_uid="o.C#create()",
        entry_kind="HTTP", member_count=1, rev=1, score=0.1)])
    known = _seed_known(ctx, retrieval)
    assert "o.C" in known
```

- [ ] **Step 2: 跑测试确认失败**

Run: `cd agent-service && python -m pytest tests/test_domain_prompt.py -q`
Expected: FAIL（渲染函数不存在 / 提示词缺关键词 / known 缺入口类）。

- [ ] **Step 3: 实现渲染与提示词**

渲染格式要求：
- `_render_envelope` 的派发顺序：`DomainDetail` / `CapabilityDetail` → `list[DomainSummary]` / `list[CapabilitySummary]` → 现有四种专用渲染 → JSON 兜底。
- 领域列表：`- 订单（order）| 12 个类 | 3 个能力 | 订单域`
- 领域详情：先领域职责，再能力清单（名称、能力 uid、入口类、成员数），再「跨领域调用」。
- 能力详情：先能力摘要与入口，再成员（depth + role），再成员间调用边，最后跨领域调用。
- 所有 uid 都用反引号包起来，便于模型复制。

系统提示新增两条：
1. 「用户问『这个项目怎么用 / 有哪些业务 / 某业务在哪』时，先 `list-domains`，再 `get-domain`，需要细节再 `get-capability`；不要直接猜类名。」
2. 「`areaUid` 与 `capabilityUid` 不是类 uid，不能写进 citedUids，也不能传给需要类 uid 的工具。可引用的是能力入口类 `entryClassUid` 与成员类 uid。」

- [ ] **Step 4: 跑测试确认通过**

Run: `cd agent-service && python -m pytest tests/test_domain_prompt.py -q`
Expected: PASS。

- [ ] **Step 5: 跑全量 Python 测试**

Run: `cd agent-service && python -m pytest -q`
Expected: 全绿；真实 Java 契约测试在 Java 未起时 skip，不算失败。

- [ ] **Step 6: 提交**

```bash
git add agent-service/app/core/prompt.py agent-service/app/core/agent_loop.py \
        agent-service/tests/test_domain_prompt.py
git commit -m "feat(agent): guide domain and capability explanations" \
  -m "Co-Authored-By: Claude Haiku 4.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 6: 真实 Java 契约与端到端验收

**为什么：** MockTransport 只能证明「请求长什么样」，证明不了 Java 的 Cypher 真能返回领域/能力。R8 的教训是：真实图上的字段形状与单测假设经常不同。

**解决的问题：** 需要一个可重复的判定：四个端点在有图项目上返回 `ok:true`，领域 → 能力 → 能力详情的链路能走通。

**实现方案：** 在 `tests/test_contract.py` 增加使用现有 `client` fixture 的集成测试（Java 不可达自动 skip）；再补一份手工 E2E 清单，用真实 DeepSeek 跑一轮问答。

**Files:**
- Modify: `agent-service/tests/test_contract.py`
- Test: `agent-service/tests/test_contract.py`

**Interfaces:**
- Consumes: Task 3 的客户端方法；现有 `client` / `project_id` fixtures。

- [ ] **Step 1: 写真实 Java 集成测试**

```python
async def test_11_domains_envelope(client, project_id):
    env = await client.list_domains(project_id)
    assert env.ok and env.data is not None
    assert env.graph_rev >= 0
    assert all(d.area_uid for d in env.data)

async def test_12_domain_capability_roundtrip(client, project_id):
    domains = (await client.list_domains(project_id)).data or []
    business = next((d for d in domains if d.capability_count > 0), None)
    if business is None:
        pytest.skip("该项目没有带能力的业务领域")
    detail = await client.get_domain(project_id, business.area_uid)
    assert detail.ok and detail.data is not None
    cap = detail.data.capabilities[0]
    cap_detail = await client.get_capability(project_id, cap.capability_uid)
    assert cap_detail.ok and cap_detail.data is not None
    assert cap_detail.data.members
    assert cap_detail.evidence  # 至少入口类/成员类 evidence
```

- [ ] **Step 2: 跑测试**

Run: `cd agent-service && python -m pytest tests/test_contract.py -q`
Expected: Java 未起时相关测试 skip；Java 已起且有图项目时 PASS。

- [ ] **Step 3: 手工 E2E（真实 3 端）**

启动 Java（8080）、agent-service（8000）、前端（5173），用真实账号分析一个含业务领域的项目（可用 `demo-layered-service.zip` 或 hmall），验证：

1. 问「这个项目有哪些业务领域？」——步骤里出现 `list-domains`，回答按领域列出，不编造能力。
2. 问「订单是怎么走的？」——出现 `get-domain` 或 `get-capability`，再出现 `call-chain`/`method-body`；回答先结论、再路径、再证据。
3. 检查回答引用：只有类/方法 uid，没有 `areaUid` 或 `capabilityUid`。
4. 问一个不存在的领域（可临时改参数直调 `/ask`）——工具返回 `ok:false`，Agent 能换 `list-domains` 重试，不把「查不到」讲成「没有」。
5. 对基础设施领域调用 `get-domain`——返回空能力清单，Agent 如实说明「该领域没有独立能力」。

- [ ] **Step 4: 提交**

```bash
git add agent-service/tests/test_contract.py
git commit -m "test(agent): cover domain tools against real java" \
  -m "Co-Authored-By: Claude Haiku 4.5 (1M context) <noreply@anthropic.com>"
```

---

## Self-Review

**Spec coverage:**
- 「从所有领域中找到相关领域」→ Task 1 `listDomains` + Task 2 `/domains` + Task 4 `list-domains`。
- 「某个领域中对应的能力」→ Task 1 `domainDetail` + Task 2 `/domain` + Task 4 `get-domain`。
- 「对特定能力进一步讲解」→ Task 1 `capabilityDetail` + Task 2 `/capability` + Task 4 `get-capability`，源码深度继续复用 `method-body`。
- 「领域讲解」→ Task 1 `domainDetail` + Task 5 领域详情渲染与提示词。
- 证据与引用安全 → Task 2 evidence builder + Task 5 提示词 + Review Focus 5。
- 语义入口 → 复用现有能力向量；`list-capabilities` 作为穷举兜底。

**Out of scope（不在本计划内）：**
- 方法级注解落图、pom/import 外部依赖补齐（R8 剩余）。
- MCP 领域工具（按路线图与 R7.2 一起做）。
- 跨领域用户旅程推断。
- token 配额、BYOK、LLM 能力收拢（R9 成本策略）。
- 前端领域页与问答联动（本轮只交付工具层，前端已有地图用于展示）。

**Type consistency:** Java DTO 的 `areaUid`/`capabilityUid`/`entryClassUid` 与 Python 模型的 `area_uid`/`capability_uid`/`entry_class_uid` 一一对应；工具参数 `areaUid`/`capabilityUid` 在 schema、执行体、客户端三处同名。
