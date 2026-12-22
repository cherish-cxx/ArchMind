# 领域地图页与回答页融合实现计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 让领域地图页直接消费 Agent 的回答：引用点击、`uiCommands` 和「问这个领域/能力」都在领域页内完成定位与下钻，不再强制跳回记忆地图。

**Architecture:** 保留常驻的 Agent 面板，不复制回答 UI。后端新增一个轻量的「类 → 领域/能力」映射接口；前端把它建成内存索引，用纯函数把引用和 `uiCommands` 解析成「领域 + 能力」目标，再由领域页打开对应层级并高亮被引用的成员类。无法解析的目标仍回退到记忆地图，保证原有能力不丢。

**Tech Stack:** Java 21 + Spring Boot + Neo4j Driver；React 18 + Vite；Node `node:test`（前端纯函数测试）；JUnit 5 + Mockito。

**Spec:** `记录每日工作/复杂到可探索/开发路线图.md` R9「领域地图页与问答页融合」；2026-12-01 已确认的口径：领域页要能承接回答里的定位，而不是只把 Agent 面板浮在页面上。

## Global Constraints

- 两个仓库：后端 `D:\ArchMind\ArchMind`（git 仓库根），前端 `D:\ArchMind\ArchMind-react`（独立 git 仓库）。提交时分别在后端/前端仓库执行，不要混在一起。
- 不引入新依赖；前端纯函数测试继续用 `node:test`，不引入 React Testing Library。
- 不改变记忆地图页既有行为：没有领域页处理器时，回答与引用仍按原来的路径落到记忆地图。
- 后端新接口必须 `checkProjectUtil.checkProject(projectId)`，只读 Cypher，不接受任何 Cypher 字符串。
- 领域 uid / 能力 uid 仍不是引用目标；引用只认类/方法 uid。
- 单实例 `agentBridge` 改为工厂 + 默认实例，保持现有命名导出不变，避免调用方大改。
- 前端所有新增可见文案用中文；不新增图标依赖，按钮沿用现有 `btn-ghost` 风格。
- 提交信息末尾带 `Co-Authored-By: Claude Haiku 4.5 (1M context) <noreply@anthropic.com>`。

## Review Focus

1. **一个类属于多个能力**：引用解析必须确定性选择（`depth` 最小，其次 `capabilityUid` 字典序），否则同一引用在两次点击间会跳不同能力。
2. **数据未加载完就点引用**：不能静默丢失；领域页处理器返回 `false`，由 App 回退到记忆地图并保留 pending 焦点。
3. **命令指向能力之外的类**（外部依赖、断链、工具返回的辅助类）：领域页不切换层级，响应交给记忆地图延后处理。
4. **页面来回切换**：领域页挂载/卸载时处理器必须成对注册/注销；离开领域页后回答只能由记忆地图消费一次，不能重复或丢失。
5. **旧 rev 的命令**：`cmd.rev < localRev` 必须丢弃，否则旧回答会把用户刚看的领域拉回旧位置。
6. **后端新接口的租户边界**：`projectId` 不属于当前用户时必须拒绝，不能返回任何类/能力映射。
7. **Agent 正在回答时点「问这个领域/能力」**：按钮应禁用或请求直接返回 busy，不能并发两轮覆盖会话。

---

### Task 1: 后端「类 → 能力」映射接口

**为什么：** 引用点击要同步判断「这个类属于哪个能力」，前端不能为每个类去拉一次能力详情；一次轻量映射请求比 N 次详情请求稳定，也能覆盖成员类而不只是入口类。

**解决的问题：** 前端目前只有领域 → 能力摘要，拿不到成员类到能力的反查；点击 `PayOrderServiceImpl` 这类成员引用只能跳回记忆地图。

**实现方案：** 新增只读 Cypher 与 `CapabilityMemberLinkDto`，在 `DomainMapController` 暴露 `GET /api/project/{projectId}/capability-members`，返回全部类-能力链接；前端按 `classUid` 建索引并自行决定多归属时的优先级。

**Files:**
- Create: `ArchMind/src/main/java/com/example/archmind/dto/response/CapabilityMemberLinkDto.java`
- Modify: `ArchMind/src/main/java/com/example/archmind/service/domain/DomainQueryService.java`
- Modify: `ArchMind/src/main/java/com/example/archmind/service/impl/DomainQueryServiceImpl.java`
- Modify: `ArchMind/src/main/java/com/example/archmind/controller/DomainMapController.java`
- Test: `ArchMind/src/test/java/com/example/archmind/service/impl/DomainQueryServiceImplTest.java`
- Test: `ArchMind/src/test/java/com/example/archmind/controller/DomainMapControllerTest.java`

**Interfaces:**
- Produces:
  - `CapabilityMemberLinkDto(String classUid, String areaUid, String areaName, String capabilityUid, String capabilityName, int depth)`
  - `List<CapabilityMemberLinkDto> DomainQueryService.listCapabilityMemberLinks(Long projectId)`
  - `GET /api/project/{projectId}/capability-members` → `Result<List<CapabilityMemberLinkDto>>`

- [ ] **Step 1: 创建 DTO 与方法桩**

DTO 用 record；`DomainQueryService` 增加方法签名；实现类先返回 `throw new UnsupportedOperationException()`，让测试能编译。

- [ ] **Step 2: 写失败的装配测试**

在 `DomainQueryServiceImplTest` 增加：

```java
@Test
void assembleCapabilityMemberLinksSortsByClassDepthAndCapability() {
    List<Map<String, Object>> rows = List.of(
        Map.of("classUid", "a.S", "areaUid", "order", "areaName", "订单",
               "capabilityUid", "POST /orders", "capabilityName", "POST /orders", "depth", 2L),
        Map.of("classUid", "a.S", "areaUid", "pay", "areaName", "支付",
               "capabilityUid", "POST /pay", "capabilityName", "POST /pay", "depth", 1L),
        Map.of("classUid", "a.C", "areaUid", "order", "areaName", "订单",
               "capabilityUid", "POST /orders", "capabilityName", "POST /orders", "depth", 0L));
    var links = DomainQueryServiceImpl.assembleCapabilityMemberLinks(rows);
    assertEquals(List.of("a.C", "a.S", "a.S"),
                 links.stream().map(CapabilityMemberLinkDto::classUid).toList());
    assertEquals("POST /pay", links.get(1).capabilityUid());
    assertEquals(1, links.get(1).depth());
}
```

- [ ] **Step 3: 写失败的控制器测试**

`DomainMapControllerTest` 用 Mockito 构造 controller，覆盖：
- 正常返回 `Result.success`，data 是 service 返回的列表；
- `checkProjectUtil.checkProject(99L)` 抛 `BusinessException` 时异常向上抛（与现有两个端点一致），service 不被调用。

```java
@Test
void capabilityMembersDelegatesAfterProjectCheck() {
    when(domainQueryService.listCapabilityMemberLinks(1L)).thenReturn(List.of());
    var result = controller.capabilityMembers(1L);
    assertEquals(ResultCode.SUCCESS.getCode(), result.getCode());
    verify(checkProjectUtil).checkProject(1L);
}
```

- [ ] **Step 4: 跑测试确认失败**

Run: `cd D:\ArchMind\ArchMind\ArchMind && mvn -o -q -Dtest=DomainQueryServiceImplTest,DomainMapControllerTest test`
Expected: FAIL（方法不存在 / 返回桩异常）。

- [ ] **Step 5: 实现 Cypher、装配与端点**

Cypher：

```cypher
MATCH (c:Class {projectId:$pid})-[p:PART_OF_CAPABILITY]->(cap:Capability {projectId:$pid})-[:IN_AREA]->(a:BusinessArea {projectId:$pid})
RETURN c.uid AS classUid, a.uid AS areaUid, a.name AS areaName,
       cap.uid AS capabilityUid, cap.name AS capabilityName, p.depth AS depth
ORDER BY classUid, depth, capabilityUid
```

装配规则：`depth` 用 `asInt`；排序用 `classUid`、`depth`、`capabilityUid` 三段比较（Cypher 已排序，Java 侧再排一次防驱动返回顺序变化）。
控制器：

```java
@GetMapping("/{projectId}/capability-members")
public Result<List<CapabilityMemberLinkDto>> capabilityMembers(@PathVariable Long projectId) {
    checkProjectUtil.checkProject(projectId);
    return Result.success(domainQueryService.listCapabilityMemberLinks(projectId));
}
```

- [ ] **Step 6: 跑测试确认通过**

Run: `cd D:\ArchMind\ArchMind\ArchMind && mvn -o -q -Dtest=DomainQueryServiceImplTest,DomainMapControllerTest test`
Expected: PASS。

- [ ] **Step 7: 提交（后端仓库）**

```bash
cd D:/ArchMind/ArchMind
git add ArchMind/src/main/java/com/example/archmind/dto/response/CapabilityMemberLinkDto.java \
        ArchMind/src/main/java/com/example/archmind/service/domain/DomainQueryService.java \
        ArchMind/src/main/java/com/example/archmind/service/impl/DomainQueryServiceImpl.java \
        ArchMind/src/main/java/com/example/archmind/controller/DomainMapController.java \
        ArchMind/src/test/java/com/example/archmind/service/impl/DomainQueryServiceImplTest.java \
        ArchMind/src/test/java/com/example/archmind/controller/DomainMapControllerTest.java
git commit -m "feat(domain): expose class to capability membership" \
  -m "Co-Authored-By: Claude Haiku 4.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 2: 前端 API 与领域导航纯函数

**为什么：** 引用解析、命令解析和提问文案都是纯逻辑；把它们放在 `utils` 里可以用 `node:test` 钉死「多归属怎么选、旧 rev 怎么丢、找不到怎么办」，避免这些规则散落在组件里。

**解决的问题：** 领域页目前没有任何「类 → 能力」解析能力，也没有统一的提问文案。

**实现方案：** `api/domain.js` 增加映射请求；新建 `utils/domainNav.js`，提供索引构建、目标解析、命令计划和提问文案五个纯函数。

**Files:**
- Modify: `D:\ArchMind\ArchMind-react\src\api\domain.js`
- Create: `D:\ArchMind\ArchMind-react\src\utils\domainNav.js`
- Test: `D:\ArchMind\ArchMind-react\src\utils\domainNav.test.js`

**Interfaces:**
- Consumes: Task 1 的 `GET /api/project/{projectId}/capability-members`。
- Produces:
  - `capabilityMembers(projectId)`（API 函数）
  - `buildCapabilityIndex(links) -> Map<string, ClassLink>`
  - `resolveClassTarget(index, areas, classUid) -> { area, cap } | null`
  - `planDomainCommands(commands, index, areas, localRev = 0) -> { clear: boolean, targets: Array<{area, cap, classUid}> }`（内部用 `ownerUid` 收敛方法 uid）
  - `domainQuestion(area) -> string`
  - `capabilityQuestion(cap) -> string`

- [ ] **Step 1: 写失败的纯函数测试**

```js
import test from 'node:test'
import assert from 'node:assert/strict'
import {
  buildCapabilityIndex, resolveClassTarget, planDomainCommands,
  domainQuestion, capabilityQuestion
} from './domainNav.js'

const areas = [{
  uid: 'order', name: '订单', capabilities: [
    { uid: 'POST /orders', name: 'POST /orders', entryUid: 'o.C#create()' }
  ]
}]
const links = [
  { classUid: 'o.S', areaUid: 'order', areaName: '订单', capabilityUid: 'POST /orders', capabilityName: 'POST /orders', depth: 2 },
  { classUid: 'o.S', areaUid: 'pay', areaName: '支付', capabilityUid: 'POST /pay', capabilityName: 'POST /pay', depth: 1 },
  { classUid: 'o.C', areaUid: 'order', areaName: '订单', capabilityUid: 'POST /orders', capabilityName: 'POST /orders', depth: 0 }
]

test('多归属时选 depth 最小，再按 capabilityUid', () => {
  const index = buildCapabilityIndex(links)
  assert.equal(index.get('o.S').capabilityUid, 'POST /pay')
  assert.equal(index.get('o.C').depth, 0)
})

test('已知类解析到领域与能力对象', () => {
  const index = buildCapabilityIndex(links)
  const target = resolveClassTarget(index, areas, 'o.C')
  assert.equal(target.area.uid, 'order')
  assert.equal(target.cap.uid, 'POST /orders')
})

test('未知类或缺失领域返回 null', () => {
  const index = buildCapabilityIndex(links)
  assert.equal(resolveClassTarget(index, areas, 'x.Nope'), null)
  assert.equal(resolveClassTarget(index, [], 'o.C'), null)
  assert.equal(resolveClassTarget(null, areas, 'o.C'), null)
})

test('命令计划忽略旧 rev、未知类，识别 CLEAR_VIEW', () => {
  const index = buildCapabilityIndex(links)
  const plan = planDomainCommands([
    { op: 'FOCUS_NODE', rev: 1, target: { uid: 'o.C' } },
    { op: 'FOCUS_NODE', rev: 9, target: { uid: 'o.C#create()' } },
    { op: 'FOCUS_NODE', rev: 9, target: { uid: 'x.Nope' } },
    { op: 'CLEAR_VIEW', rev: 9 }
  ], index, areas, 5)
  assert.equal(plan.clear, true)
  assert.equal(plan.targets.length, 1)
  assert.equal(plan.targets[0].classUid, 'o.C')
})

test('同一能力的多个命令只保留最后一个目标', () => {
  const index = buildCapabilityIndex(links)
  const plan = planDomainCommands([
    { op: 'FOCUS_NODE', rev: 9, target: { uid: 'o.C' } },
    { op: 'SHOW_PATH', rev: 9, target: { uid: 'o.C#create()' } }
  ], index, areas, 0)
  assert.equal(plan.targets.length, 1)
  assert.equal(plan.targets[0].classUid, 'o.C')
})

test('提问文案包含领域/能力名称', () => {
  assert.match(domainQuestion({ name: '订单' }), /订单/)
  assert.match(capabilityQuestion({ uid: 'POST /orders', name: 'POST /orders' }), /POST \/orders/)
})
```

- [ ] **Step 2: 跑测试确认失败**

Run: `cd D:\ArchMind\ArchMind-react && node --test src/utils/domainNav.test.js`
Expected: FAIL（模块或导出不存在）。

- [ ] **Step 3: 实现 API 与纯函数**

API：

```js
export const capabilityMembers = (projectId) =>
  request(`/api/project/${projectId}/capability-members`)
```

规则：
- `buildCapabilityIndex`：同一 `classUid` 多次出现时，先比 `depth`，再比 `capabilityUid` 字典序；返回值是 `Map`。
- `resolveClassTarget`：`index`/`areas` 为空或找不到 area/cap 时返回 `null`。
- `planDomainCommands`：先用 `ownerUid`（从 `../graph/model` 导入）把 `cmd.target.uid` 的方法 uid 收敛成类 uid；`Number.isFinite(rev) && rev < localRev` 丢弃；`CLEAR_VIEW` 置 `clear=true` 并继续处理其余命令；同一能力只保留一个 target（后出现的 classUid 覆盖为高亮目标）。
- `domainQuestion`：`\`${area.name}这个领域负责什么？有哪些能力？\``
- `capabilityQuestion`：`\`${cap.uid} 这个能力是怎么实现的？入口、成员和下游分别是什么？\``

- [ ] **Step 4: 跑测试确认通过**

Run: `cd D:\ArchMind\ArchMind-react && node --test src/utils/domainNav.test.js`
Expected: PASS（6 个测试）。

- [ ] **Step 5: 提交（前端仓库）**

```bash
cd D:/ArchMind/ArchMind-react
git add src/api/domain.js src/utils/domainNav.js src/utils/domainNav.test.js
git commit -m "feat(domain): add class to capability navigation helpers" \
  -m "Co-Authored-By: Claude Haiku 4.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 3: Agent 桥接工厂与返回语义

**为什么：** 领域页和记忆地图都需要接管回答；现在 `agentBridge` 只有一个处理槽，且没有「处理不了就留给下一个页面」的语义。没有这个语义，领域页要么吞掉回答，要么和记忆地图重复处理。

**解决的问题：** 领域页无法判断「这条回答我处理了没有」；引用处理也无法告诉 App「别跳页」。

**实现方案：** 把单例改成 `createAgentBridge()` 工厂 + 默认实例，保持现有命名导出；处理函数可以返回 `false` 表示未处理，桥接层据此延后或回退。补纯逻辑测试。

**Files:**
- Modify: `D:\ArchMind\ArchMind-react\src\state\agentBridge.js`
- Test: `D:\ArchMind\ArchMind-react\src\state\agentBridge.test.js`

**Interfaces:**
- Produces: `createAgentBridge() -> { registerGraphHandler, applyGraphResponse, registerFocusHandler, requestFocus, registerViewportFlush, flushViewport }`
- 语义：
  - `requestFocus(uid)`：有处理器且返回 `true` → 返回 `true`；处理器返回 `false` 或无处理器 → 把 `uid` 存为 pending 并返回 `false`。
  - `applyGraphResponse(response)`：处理器返回 `false` → 放入延后队列；无处理器 → 放入队列。队列最多 6 条，超出丢最旧。

- [ ] **Step 1: 写失败的桥接测试**

```js
import test from 'node:test'
import assert from 'node:assert/strict'
import { createAgentBridge } from './agentBridge.js'

test('无处理器时引用进入 pending，注册后消费', () => {
  const b = createAgentBridge()
  assert.equal(b.requestFocus('a.C'), false)
  let got = null
  b.registerFocusHandler((uid) => { got = uid; return true })
  assert.equal(got, 'a.C')
})

test('处理器返回 false 时引用重新排队', () => {
  const b = createAgentBridge()
  b.registerFocusHandler(() => false)
  assert.equal(b.requestFocus('a.C'), false)
  let got = null
  b.registerFocusHandler((uid) => { got = uid; return true })
  assert.equal(got, 'a.C')
})

test('处理不了的回答延后，换处理器后重放', async () => {
  const b = createAgentBridge()
  await b.applyGraphResponse({ uiCommands: [{ op: 'FOCUS_NODE' }] })
  let seen = 0
  b.registerGraphHandler((response) => { seen += response.uiCommands.length; return true })
  assert.equal(seen, 1)
})

test('处理器返回 false 时回答重新入队', async () => {
  const b = createAgentBridge()
  b.registerGraphHandler(() => false)
  await b.applyGraphResponse({ uiCommands: [{ op: 'CLEAR_VIEW' }] })
  let seen = 0
  b.registerGraphHandler(() => { seen += 1; return true })
  assert.equal(seen, 1)
})
```

- [ ] **Step 2: 跑测试确认失败**

Run: `cd D:\ArchMind\ArchMind-react && node --test src/state/agentBridge.test.js`
Expected: FAIL（`createAgentBridge` 不存在）。

- [ ] **Step 3: 实现工厂与默认实例**

保留现有导出的名字与签名；新增 `createAgentBridge`。`registerGraphHandler` 消费队列时，如果处理器返回 `false`，把该条重新放回队列（不做无限重试；本次注册只尝试一轮）。
`registerFocusHandler` 消费 pending 时，如果处理器返回 `false`，把 uid 放回 pending，等下一个页面接手。

- [ ] **Step 4: 跑测试确认通过**

Run: `cd D:\ArchMind\ArchMind-react && node --test src/state/agentBridge.test.js`
Expected: PASS（4 个测试）。

- [ ] **Step 5: 提交（前端仓库）**

```bash
cd D:/ArchMind/ArchMind-react
git add src/state/agentBridge.js src/state/agentBridge.test.js
git commit -m "refactor(agent): allow page handlers to decline responses" \
  -m "Co-Authored-By: Claude Haiku 4.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 4: 领域页消费回答与引用

**为什么：** 这是融合的主体：领域页必须能在自己内部打开能力、定位被引用的成员类，并允许用户从领域/能力卡片直接提问。

**解决的问题：** 当前领域页没有注册处理器，回答被延后到记忆地图；引用点击直接跳走；领域页也没有提问入口。

**实现方案：** 领域页加载 Task 1 的映射并建索引；注册图处理器和焦点处理器；用 Task 2 的计划函数把命令转成能力目标；新增 `focusMemberUid` 与「问这个领域/能力」按钮；App 尊重处理器返回值并提供 `onAsk`。

**Files:**
- Modify: `D:\ArchMind\ArchMind-react\src\pages\DomainMapPage.jsx`
- Modify: `D:\ArchMind\ArchMind-react\src\App.jsx`
- Modify: `D:\ArchMind\ArchMind-react\src\pages\MemoryPage.jsx`
- Test: 依赖 Task 2/3 的纯函数测试；本任务用 `vite build` 与手工验证

**Interfaces:**
- Consumes: `capabilityMembers`、`buildCapabilityIndex`、`resolveClassTarget`、`planDomainCommands`、`domainQuestion`、`capabilityQuestion`、`registerGraphHandler`、`registerFocusHandler`、`getConversationState`。
- Produces:
  - `DomainMapPage` 新 props：`onAsk(message: string)`、`asking: boolean`
  - `App` 新回调：`askFromDomain(text)`
  - `DomainMapPage` 内部状态：`focusMemberUid: string | null`

- [ ] **Step 1: 接入映射数据**

在 `DomainMapPage`：
- 新增 `memberSeq`、`classIndexRef`、`focusMemberUid` 状态。
- `loadMembers(pid)`：调用 `capabilityMembers(pid)`，成功后 `classIndexRef.current = buildCapabilityIndex(data || [])`；失败时置空索引并记录日志，不影响领域地图主流程。
- 在项目/登录变化、分析结束的两个现有 effect 中调用 `loadMembers(pid)`；切项目时清空索引与 `focusMemberUid`。

- [ ] **Step 2: 注册领域图处理器与焦点处理器**

```js
const openCapabilityAt = useCallback((target, classUid) => {
  setStack([BASE_CRUMB,
    { type: 'caps', area: target.area, label: target.area.name },
    { type: 'chain', area: target.area, cap: target.cap, label: capabilityLabel(target.cap) }])
  loadDetail(target.cap)
  setFocusMemberUid(classUid)
  setViewMode('map')
}, [loadDetail])

const applyDomainResponse = useCallback((response) => {
  const plan = planDomainCommands(
    response?.uiCommands || [], classIndexRef.current, areasRef.current,
    getConversationState().localRev
  )
  if (plan.clear) {
    setStack([BASE_CRUMB])
    setFocusMemberUid(null)
  }
  const last = plan.targets[plan.targets.length - 1]
  if (last) openCapabilityAt(last, last.classUid)
  return plan.clear || plan.targets.length > 0
}, [openCapabilityAt])

const handleDomainFocus = useCallback((uid) => {
  const target = resolveClassTarget(classIndexRef.current, areasRef.current, uid)
  if (!target) return false
  openCapabilityAt(target, uid)
  return true
}, [openCapabilityAt])

useEffect(() => {
  registerGraphHandler(applyDomainResponse)
  return () => registerGraphHandler(null)
}, [applyDomainResponse])

useEffect(() => {
  registerFocusHandler(handleDomainFocus)
  return () => registerFocusHandler(null)
}, [handleDomainFocus])
```

要求：
- `areasRef` 在 `areas` 变化时同步更新；索引未加载时处理器返回 `false`，让 App 回退到记忆地图。
- `openArea`、`openCapability`、`back` 手动导航时清空 `focusMemberUid`。

- [ ] **Step 3: 增加提问按钮**

`renderCaps` 头部增加：

```jsx
<button type="button" className="btn-ghost dmap-ask"
        disabled={asking} onClick={() => onAsk?.(domainQuestion(area))}>
  问这个领域
</button>
```

`renderChain` 头部增加：

```jsx
<button type="button" className="btn-ghost dmap-ask"
        disabled={asking} onClick={() => onAsk?.(capabilityQuestion(cap))}>
  问这个能力
</button>
```

`DomainMapPage` 参数增加 `onAsk`、`asking = false`。

- [ ] **Step 4: App 尊重处理器结果并提供 onAsk**

`handleCitation` 改为：

```js
const handleCitation = useCallback((uid) => {
  const handled = requestFocus(ownerUid(uid))
  if (handled !== true) setPage((cur) => (cur === 'memory' ? cur : 'memory'))
}, [])
```

新增：

```js
const askFromDomain = useCallback((text) => {
  if (!text) return
  setPanelCollapsed(false)
  agent.send(text)
}, [agent.send])
```

`DomainMapPage` 传 `onAsk={askFromDomain}`、`asking={agent.conversation.pending}`。

`MemoryPage.jsx` 的 `handleCitation` 在所有返回路径 `return true`，表示「记忆地图已处理」。

- [ ] **Step 5: 构建与纯函数测试**

Run:
- `cd D:\ArchMind\ArchMind-react && node --test src/utils/domainNav.test.js src/state/agentBridge.test.js`
- `cd D:\ArchMind\ArchMind-react && npm run build`

Expected: 测试全绿；`vite build` 成功。

- [ ] **Step 6: 提交（前端仓库）**

```bash
cd D:/ArchMind/ArchMind-react
git add src/pages/DomainMapPage.jsx src/App.jsx src/pages/MemoryPage.jsx
git commit -m "feat(domain): let agent answers drive the domain map" \
  -m "Co-Authored-By: Claude Haiku 4.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 5: 能力链路高亮被引用的类

**为什么：** 只在层级上「打开能力」还不够，用户需要一眼看到回答引用的是链路里的哪个类，否则还要自己找。

**解决的问题：** `ChainGraph` 目前没有焦点状态；引用落到成员类后无法视觉定位。

**实现方案：** `ChainGraph` 接收 `focusUid`，命中节点加 `is-focus` 类与 `aria-current`；CSS 用现有变量做描边与阴影。

**Files:**
- Modify: `D:\ArchMind\ArchMind-react\src\components\domain\ChainGraph.jsx`
- Modify: `D:\ArchMind\ArchMind-react\src\components\domain\domain.css`
- Test: 无纯逻辑；用 `vite build` 与手工验证

**Interfaces:**
- Consumes: `DomainMapPage.focusMemberUid`。
- Produces: `ChainGraph` 新 prop `focusUid: string | null`。

- [ ] **Step 1: 传入并标记焦点节点**

`DomainMapPage` 的 `<ChainGraph ... focusUid={focusMemberUid} />`。
`ChainGraph` 参数增加 `focusUid = null`；成员节点：

```jsx
className={`dmap-node${normalizeRole(node.role) === 'entry' ? ' is-entry' : ''}${node.uid === focusUid ? ' is-focus' : ''}`}
aria-current={node.uid === focusUid ? 'true' : undefined}
```

- [ ] **Step 2: 增加样式**

在 `domain.css` 的 `.dmap-node` 附近增加：

```css
.dmap-node.is-focus {
  border-color: var(--accent, #c8552c);
  box-shadow: 0 0 0 2px rgba(200, 85, 44, 0.25);
}
```

若项目已有强调色变量，优先使用已有变量；没有则用上面的兜底值。

- [ ] **Step 3: 构建**

Run: `cd D:\ArchMind\ArchMind-react && npm run build`
Expected: 成功，无未使用变量/语法错误。

- [ ] **Step 4: 提交（前端仓库）**

```bash
cd D:/ArchMind/ArchMind-react
git add src/components/domain/ChainGraph.jsx src/components/domain/domain.css
git commit -m "feat(domain): highlight cited class in capability chain" \
  -m "Co-Authored-By: Claude Haiku 4.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 6: 端到端验证

**为什么：** 这也是一个「只有真实页面才能确认」的功能：处理器的注册时序、页面切换、引用跳转和视觉高亮都无法靠单测证明。

**解决的问题：** 需要一份可重复的验证清单，确认领域页真的接住了回答，而不是只在代码上注册了处理器。

**实现方案：** 起后端 + agent-service + 前端，用真实项目完成四条路径：领域提问、能力提问、引用点击、无能力类回退。

**Files:** 无代码改动；验证记录写进 PR/提交说明。

- [ ] **Step 1: 起服务**

- 后端：`cd D:\ArchMind\ArchMind\ArchMind && ./mvnw.cmd -DskipTests spring-boot:run`
- Agent：`cd D:\ArchMind\ArchMind\agent-service && .venv\Scripts\uvicorn.exe app.main:app --host 127.0.0.1 --port 8000`
- 前端：`cd D:\ArchMind\ArchMind-react && npm run dev`
- 使用一个重新分析过、有领域数据的项目（如 hmall）。

- [ ] **Step 2: 领域级提问**

在领域地图页点「问这个领域」（例如订单），确认：
- Agent 面板展开并发出问题；
- 回答的步骤里出现 `get-domain` 或相关能力工具；
- 回答中的引用可点击。

- [ ] **Step 3: 引用落到能力**

点一条属于该领域能力的类引用，确认：
- **不跳走**，仍在领域页；
- 打开对应能力链路，面包屑为「领域地图 / 领域 / 能力」；
- 被引用的类节点有高亮。

- [ ] **Step 4: 无能力类回退**

点一条不属于任何能力的类引用（如 `BeanUtils`、外部客户端），确认：
- 回退到记忆地图并定位该类；
- 不出现空白页或错误提示。

- [ ] **Step 5: 页面切换不重复**

在领域页提问后立刻切到记忆地图，确认回答只被消费一次；再切回领域页，确认没有重复打开旧能力。

- [ ] **Step 6: 记录结果**

把四条路径的实际结果（通过/失败、截图或步骤文本）写进提交说明或当日记录；失败项按实际现象开修复任务，不修改本计划的验收标准。

---

## Self-Review

**Spec coverage:**
- 「引用点击不跳走，在领域页定位」→ Task 1 映射 + Task 2 解析 + Task 4 `handleDomainFocus`。
- 「回答驱动领域图」→ Task 3 桥接返回语义 + Task 4 `applyDomainResponse`。
- 「从领域/能力直接提问」→ Task 4 按钮 + App `askFromDomain`。
- 「高亮被引用类」→ Task 5。
- 「无法定位时回退」→ Task 3 pending 语义 + Task 4 返回 `false` + Task 6 验证。
- 「不破坏记忆地图」→ 全局约束 + Task 3 测试 + Task 6 页面切换验证。

**Out of scope（不在本计划内）：**
- 在领域页内嵌完整回答正文（保留常驻 Agent 面板，不复制回答 UI）。
- 跨领域用户旅程自动串讲。
- MCP 领域视图。
- 方法级注解落图、外部依赖补齐。
- token 配额/BYOK/LLM 能力收拢。

**Type consistency:** 后端 `CapabilityMemberLinkDto` 的 `classUid/areaUid/areaName/capabilityUid/capabilityName/depth` 与前端 `buildCapabilityIndex` 读取的字段一致；`focusMemberUid` 在 DomainMapPage 与 ChainGraph 两处同名；`requestFocus` 的布尔语义在 bridge 测试与 App 调用处一致。
