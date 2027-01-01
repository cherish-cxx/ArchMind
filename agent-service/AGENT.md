# ArchMind Agent Service

## 定位与阶段

- **一句话定位**：Java→Python 中间的 Agent 服务。Python 独占 LLM / Embed / 向量检索 / 记忆，只通过 `internal_token` 调 Java 的 `/internal/tools/*` 查图，不直接对前端开放。
- **当前阶段（2027-01-01）**　R9 已交付，现优先完善 Agent 地基。第五阶段自主记忆召回已实现，真实模型三组对照与线上图版本验证待完成。
- **地基改造的核心文件**为 [Agent 地基改造指南](2026-12-14-foundation-architecture-directions.md)。先读[第三节](2026-12-14-foundation-architecture-directions.md#phase-3)，后续在指南中维护方案、状态和验收结果。
- **R10 上下文工程后置**。地基完善后再推进[上下文工程开发路线](../记录每日工作/复杂到可探索/上下文工程开发路线.md)，每个里程碑动手前仍须单独确认设计。

## 技术栈与版本约束

- Python 3.12，FastAPI + Uvicorn，SQLAlchemy 2.0 asyncio + aiomysql，Alembic 迁移。
- httpx 直连 DeepSeek（OpenAI 兼容 `/chat/completions`），目前未引 openai SDK。**基调已放宽（2026-12-12 用户拍板）**：后续为借前沿思想（agent 循环 / computer-use / 框架）可引用框架，不再强制完全自研；**引入任何框架或新依赖前，必须先报用户确认再动手**。
- Qdrant（dense+sparse 混合向量），免费 embed 服务（`app/tools/embed_client.py`）。
- `.venv/` 在 agent-service 内联，用 `.venv/Scripts/python.exe` 跑。

## 目录地图

- `app/api/`：对外 HTTP（只被 Java 调）。`agent.py`=对话主入口，`index.py`=索引触发。
- `app/core/`：编排与业务，**唯一有 `if` 的地方**。`agent_loop.py`=多步循环，`memory.py`+`distiller.py`=记忆，`prompt.py`=字符串拼接（无 IO），`retriever.py`=语义检索，`llm.py`=DeepSeek 客户端，`guard.py`=幻觉拦截纯函数，`explain.py`=answer 解析/grounding/降级模板。
- `app/tools/`：**工具契约**。`registry.py`=9 个数据工具的表，`schemas.py`=参数 schema，`args.py`=参数校验纯函数，`executor.py`=统一执行入口，`java_client.py`=唯一会调 HTTP 的地方，`errors.py`=失败统一形状，`embed_client.py`/`qdrant_store.py`/`memory_store.py`=向量侧。
- `app/store/`：持久化。`context_store.py`=Redis 快照，`conversation_repo.py`/`conversation_store.py`=MySQL+Redis 门面，`memory_repo.py`，`orm.py`=4 张表。
- `app/mcp/`：MCP 只读工具面（5 个工具，对外给 Claude/agents 用），与主 agent 循环无关。
- `app/models/`：纯 Pydantic DTO。`tool.py`=Java 契约真相，`context.py`=会话状态，`memory.py`=跨会话派生事实。
- `alembic/` 包含 0001 Agent 表、0002 记忆表、0003 会话快照链迁移。
- `scripts/eval/`：离线评测（检索/记忆/AB）。`tests/`：契约+单元测试。

**依赖方向**：`api → core → tools → models`；`store` 只依赖 config+models，绝不反向 import tools/core（context_store.py 顶部注释是铁律）。

## 核心领域模型

- `AgentContext`（`models/context.py`）：一个会话的全部状态。`messages`=工作窗口（有上限），`turn`=本轮产物（`exclude=True` 不进快照），`focus`+`focus_stack`=画布锚点（栈支持"退回"），`budget`=三层预算，`viewport`=前端屏幕快照镜像，`last_outcome`=记忆触发用。
- `ToolEnvelope`（`models/tool.py`）：工具统一返回信封。**`data` 可空、`ok`/`truncated` 不给默认值**——Java 一定发；`evidence` 是"什么能引用"的唯一真相。
- `MemoryDraft`/`MemoryHit`（`models/memory.py`）：写入/召回入参。`subject_uids` 必须 ⊆ 当轮 `evidence_json`（B5 硬约束）。
- **Context 第一原则**：只存状态与对话记录，不存知识；实体一律 uid 字符串，不存类对象/代码片段。

## 数据层约定

- `agent_conversation` 负责索引与发号，`agent_turn` 记录问答流水，`agent_context` 按轮追加快照，`agent_memory` 保存记忆。回滚生成新的 fork 快照，保留旧分支，不增加问答流水。
- **Redis db1 是热缓存，MySQL 是真相**。`commit_turn` 先提交 MySQL，再写 Redis。MySQL 写失败时不更新缓存，缓存回写失败不会撤销数据库提交。`load_or_none` 发现热缓存轮号落后时以最新 MySQL 快照回填。上下文 key=`agent:ctx:{userId}:{projectId}:{cid}`，TTL 2h（最后一次活动起算）。
- 完整转录在 `agent_turn.transcript_json`；`prune_window` 只收缩喂模型的窗口，不丢审计。
- `agent_memory` 不物理删：失效只改 `status`（stale/expired/superseded/rejected），Qdrant 点由仓库调用方删。
- 改字段必须同步改 `orm.py` + Alembic 迁移。

## 架构约束与决策记录（可推翻，改动需确认）

> **2026-12-12 用户拍板**：以下所有约束与决策**都可能被推翻**，不代表不可变。
> 但任何推翻改动的架构约束 / 决策，**动手前必须先经用户本人确认**。演化路线同理（见下）。

1. **只给模型看证据的事实**：`citedUids` 白名单 = 本轮 `evidence` ∪ 源码读到的类（`agent_loop._source_uids`）。citation 越界被剔除并记 error——这是幻觉拦截的主要机制，prompt 只是辅助。
2. **工具失败不终止轮**：`ToolError`(参数/锚点错)→ 回喂成 tool 消息让模型自己改；`ToolTransportError`(Java 挂了)→ 一条 tool 消息；只有 `InternalAuthError` / `LLMNotConfiguredError` 必须炸（配置错不能静默降级）。
3. **记忆是附加路径**。总开关开启后每轮加载一次画像。项目事实默认由模型通过 `recall_memory` 按需查询，有锚点也允许召回。只有 `rule_based` 对照模式使用 `should_recall`。依赖失败与正常空结果分开处理，记忆不扩大代码证据范围。详见[第五节](2026-12-14-foundation-architecture-directions.md#memory-read)。
4. **检索是有锚点就不做**、失败回空候选，绝不拖主链路（8s 超时）。
5. **`navigate` 是唯一会改用户画布的工具**，且不扣工具预算、不进去重缓存。出图 UICommand 一律从信封**确定性推导**，不由模型生成（先造幻觉再拦截 vs 根本不产生幻觉）。
6. **强制收尾只递 `answer` 一个工具 + `tool_choice=required`**：DeepSeek 无视对象形式 tool_choice，会当成 auto，必须物理上没别的工具可选（2026-11 实测坑）。
7. **蒸馏用独立 LLM 调用**，不走回答模型自省——措辞习惯会一起固化。
8. **关 `trust_env=False`**（JavaClient 与 LLMClient 都要）：Windows 系统代理(7897)会劫持 localhost 与外网，表现为诡异超时。
9. **三层降级**（设计 §8-C2）：LLM 不可用→循环接住→`template_answer` 模板讲话（句句有出处，明说降级）；预算耗尽→先逼一次 `answer` →再不行也模板。整轮不会 500。

## 编码规范

- 注释用中文，解释"为什么"（含踩坑日期），不解释"是什么"。
- 工具名、枚举、JSON 字段用 **camelCase**（Java 契约）；Python 内部 snake_case。`args.py` key 必须 camelCase 否则 Java 静默吃默认值。
- 失败用异常类型分层，错误信息要能让**模型自己改对**（如 `ToolError.render()`）。
- 评论里出现决策时带日期与实测结论（格式参考 `agent_loop.py` 的 `2026-11 实测`）。
- 纯函数（无 IO）单独拆、可脱离网络测（`args.py`/`guard.py`/`llm.completion_payload`/`explain.parse_answer` 都是这么做的）。

## 命令（在 agent-service/ 下）

```powershell
.venv/Scripts/python.exe -m pytest -q                # 全量测试
.venv/Scripts/python.exe scripts/eval/run_memory_eval.py --project-id <pid> --out out.json
.venv/Scripts/alembic.exe upgrade head                # 迁移，需配 .env 的 AGENT_MYSQL_*
.venv/Scripts/python.exe -m uvicorn app.main:app --port 8000   # 本机起服务
```

真实 Java/embed/Qdrant 都在（契约测试会真打 Java），先把 `.env` 配好再跑。`/health` 能看实际生效的配置（排查"连错库"用）。

## 验收标准

- `tests/` 全绿（契约测试打真 Java；纯单测不联网）。
- 回答的 citations 必须全部有出处——新增说话路径（新工具 / 新渲染）之前先想"它产出的文本能不能 grounding"。
- 优先参考成熟框架和官方实践。实际引入框架或新依赖前仍须先经用户确认。
- 地基改造每轮完成后更新[改造指南](2026-12-14-foundation-architecture-directions.md)的进度与验收记录。其他里程碑按对应路线更新。

## 禁止事项

- **不碰** `../ArchMind/`（Java 侧）与 `../ArchMind-react/`（前端）——跨服务契约走 HTTP，不直接改。
- 不往 prompt 里写工具用途的副本（那是 `registry.py` 的 description，两处定义必漂移）。
- 不在 store 层 import tools/core（分层倒挂）。
- `.env` 不提交；密钥只写位置不写值。
- 不引入新的同步 Redis/MySQL 客户端（全项目 asyncio）。

## 当前能力盘点与完善方向（不是执行计划）

> **2026-12-12 用户拍板**：本节是**能力/方向清单**，描述"什么可以做"，
> **不代表按此顺序或描述规划执行**；具体要改哪一块，以用户当时的实际需求为准。

现状能力与可完善的方向（每条都带现状 → 可能的方向/代码位，供取舍）：

> 当前先完善地基。下面保留 R10 的原定方向和里程碑，暂不实施。

## R10 上下文工程：可视、可审、可改的喂料（2026-12-13 定方向）

> **这是什么**：把上一节第 3、5、6、7 条（上下文组成 / 上下文不足 / 上下文压缩 / 多轮状态）在**一个方向**上做深——
> 上下文不再拼成一个字符串，而是**一列带来源的命名块**，用户在喂给模型**之前**就能看、能审、能改。
> 详细设计每一里程碑单独出文档，**先批后做**。
>
> **为什么这个方向**（用户原话 2026-12-12）：「上下文已经不只是用户提示词和 LLM 的输出结果，
> 已经包含记忆、工具执行结果、用户偏好、RAG、数据库检索内容、历史信息、当前问题、agent 工作规范 AGENT.md 等等。
> 那么是否所有内容都应该进入上下文？人能不能把 review 提前到这里——在 LLM 做决策前，它的上下文能被审查并被选择和改动？」
> 一句话落点：**人机协作（human-in-the-loop），干预点在 LLM 之前**。
>
> **现状（2026-12-13 核实）**：
> - 喂给模型的是 `agent_system` 那一个拼接字符串（规则 + 锚点行 + 屏幕行 + 记忆块）+ `messages` 窗口（用户/助手/工具/检索/事件），**没有任何块结构**。
> - 「能动上下文」只有 `prune_window`（只删不缩、无结构整体淘汰）和 `on_step`（模型答**之后**的观察器，阻止不了走向）——**没有任何环节能在喂给模型之前让人逐块审、逐块改**。
> - 「用户偏好」在代码里**根本没有字段**；AGENT.md 躺在仓库里、LLM 一个字都看不到（工作规范只有 `agent_system` 里写死的几条静态规则）。
> - 业界参照都是零件、没有一家集成了「可视+可编辑喂料」整件：LangGraph 的 interrupt/HITL、Temporal/DBOS 的 durable execution、Langfuse 的可观测回放、Dify 的审批节点。
> - 主路线图 R9.1 占位「checkpoint 随时暂停随时回滚」与本节是同一个落点，详见路线文档的衔接说明。

**里程碑（粗线，每条精确到可验收的最小闭环，先批后做）**：

- [ ] **M0 上下文不再是字符串**：新建「上下文数据模型」——一列**带来源的命名块**（规则 / 偏好 / 记忆 / 检索 / 锚点 / 工具 / 历史），`AgentContext` 持有块列表，`to_llm_messages` 由「透传 messages」改为「从块渲染」。现有行为必须不回归（无记忆命中、无检索候选时逐字不变）。
  - 现状 `ctx.messages` 已经是比较接近的载体，注意不要推翻它：区块化是「加一层可视化摘要 + per-block 操作」的地基，完整转录仍走 `agent_turn.transcript_json`。
- [ ] **M1 上下文可视（只读）**：新增读接口，把**即将喂给模型的内容**逐块暴露给前端（每块：类型 / 来源 / 预览 / 字符数），让前端能渲染成一个「喂料面板」。
- [ ] **M2 上下文中断与截取**：用户能**在循环里按停**，停在干净步骤边界（步骤边界天然可重放）；截取=暂停点展示本轮已收集的全部材料。默认口径已定（2026-12-13 用户拍板）：**默认不停 + 随时按停 + 可选自动审查模式**——剩余唯一决策点是审查模式的触发方式（路线文档决策点 #2），其余都是纯后端。
- [ ] **M3 上下文干预（改 / 删）**：三个安全层按序做——删/隐藏一块（安全，白名单不受影响）→ 改正文（危险，必须打「人工覆盖」标记，防止白名单被绕过）→ 改偏好/规则（安全且最高收益，顺手补上「用户偏好」缺失那一格）。带 `mark_stale` 复活与召回门槛调优。
- [ ] **M4 检查点与可恢复**：跨轮断点续跑。步骤边界可重放是地基；用 `/ask/stream` 断连不落库这个真实缺口做第一刀。此里程碑的所有动作在动手前仍需单独确认。

> **落地务必保持的基线**（从现有实现继承）：纯函数留在核心外、可脱库测试；新行为不改变「无记忆/无检索时逐字不变」；
> citations 白名单仍是幻觉拦截主机制，任何「改上下文」动作都要论证它对白名单的影响。
0. **上下文可视化 + human-in-the-loop** 后置到 R10。下列第 3、5、6、7 条归入 M0–M4，流式断连后的轮内恢复归入 M4。

> 下列能力按需评估。地基工作的顺序和边界以[改造指南](2026-12-14-foundation-architecture-directions.md)为准。

1. **异常降级恢复**。当前传输失败直接回填，尚无自动重试。`_cache_key` 仅用于轮内复用。工具能否安全重发取决于其副作用和调用契约。
2. **记忆提取方式**。显式触发词与空闲 30 分钟蒸馏已存在。无锚点的上轮澄清召回已启用。后续关注分支与证据来源、图版本变化触发 `mark_stale` 以及索引补偿。
3. **上下文组成（不只提示词）**：`agent_system` 全是规则文案，`to_llm_messages` 原样透传窗口。完善：构造"当前任务焦点 + 已查实体摘要"的紧凑状态块，替代纯 prompt。
4. **记忆检索方式**：现状＝一条 query→top3 向量召回。完善：分路召回（subject 过滤+向量混合）、命中置信度门槛、按 `score` 排序展示。
5. **上下文不足**：`Budget` 硬顶 + `MAX_TOOL_MESSAGE_CHARS=8000` 截断。完善：预检"这轮还够不够"，不足时先压缩再继续。
6. **上下文压缩/总结**：`prune_window` 只删不缩。完善：窗口超限时让 LLM 生成旧轮摘要（蒸馏基础设施已存在，可复用）。
7. **多轮执行状态维护**：`focus`/`focus_stack`/`method_uid` 已有；`viewport` 只存不参与推理。完善：多轮目标跟踪（本轮在答什么问题），`turn_start` 已提供切 delta 的锚点。
8. **Tool 进一步开发（重点，不要停在这 9+3 个）**：
   - 现有 9 个全是**图查询**。缺口方向：跨维度聚合（"哪些模块耦合最高"）、搜索/过滤（按包名、注解找类）、资源/配置读取（`.yml`/SQL）、diff/对比（两版本行为差异）、执行类工具（跑测试/命令——需安全边界）。
   - 本地会话工具进阶：`remember` 语义化（不只是"记住X"）、`suggest` 下一步。
   - 新增工具的规范：加到 `TOOLS` 表 + `schemas.py` + `args.py` 归一化 + `executor` 锚点判断——四件套缺一不可，测试对齐 `tests/test_tool_specs.py`。
9. **平台界面操作（2026-12-12 用户新想法，参考 OpenCLI/computer-use 思路）**：
   - 目标：Agent **直接操作 ArchMind 前端平台本身**——点击当前页面里的内容，帮用户定位"正在问的问题"所在的画布节点或领域（如从一句话直接聚焦到对应类/路径），而不只停留在命令行发查图指令。
   - 现有雏形：`navigate` 工具（focus/back/clear）+ `UICmd`(FOCUS_NODE/SHOW_PATH/CLEAR_VIEW) 已能驱动画布、`main_navigation` 路由 `/navigate` 已零 LLM；`viewport` 反向上报屏幕节点。这是"操作界面"的第一条通道，新能力可在此之上扩展。
   - 待定边界（需用户确认的决策点）：谁授权（Java 网关是否放行 UI 写指令）、操作粒度（整节点聚焦 vs 像素级点击）、是否需要用 computer-use 类框架（Playwright/浏览器自动化）还是仅复用现有 `navigate`+`UICmd` 通道、权限与安全（Agent 驱动的 UI 操作不能绕过项目归属校验）。
   - **OpenCLI 已确认指 `jackwener/OpenCLI`**（2026-12-12 用户确认；GitHub 另有 PHP 同名描述，仓库 `opencli/opencli` 实测 404 不存在）：前端自动化项目，把已登录的 Chrome 变 CLI、供 AI agent 直接操作 DOM。因 ArchMind-react 图是 **SVG 渲染**（节点是 DOM 可寻址元素），走 OpenCLI 的 `click`/`find`/`state` 原语可直接点真实节点，比 canvas 的截图像素方案干净。选型本身是「待定边界」之一，未引入任何依赖。

## 外部依赖与密钥

- `.env`（不进 git）持 `DEEPSEEK_API_KEY`、`INTERNAL_TOKEN`（与 Java 侧对齐）、MySQL/Redis/Qdrant 地址。`.env.example` 是空壳模板。
- 外部服务：DeepSeek、免费 embed、Qdrant、MySQL、Redis、Java `localhost:8080`。密钥一律只从 `settings` 读，`/health` 不外泄。
