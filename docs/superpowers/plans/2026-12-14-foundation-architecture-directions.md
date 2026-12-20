# ArchMind 地基完善：六维实现方向（对标 LangGraph / AutoGen / CrewAI / Anthropic / Temporal）

> **历史稿（2026-12-16 起归档）**　后续地基改造统一维护在 [agent-service 的地基改造指南](../../../agent-service/2026-12-14-foundation-architecture-directions.md)。持久化已落地，下一项见[第三节「异常处理与重复调用」](../../../agent-service/2026-12-14-foundation-architecture-directions.md#phase-3)。下文保留当时的方案与推演，原有排期和示例不作为当前执行依据。

> 更新时间：**2026-12-14**（2026-12-15 持久化最终定案已并入「二」「十一」）。这是**方向文档，不是执行计划**——定的是「每个维度借鉴谁、借鉴什么、落成本项目哪个代码位」，供逐维度再出实现计划。
> 用户指令：「不要闭门造车，去借鉴甚至直接套用 LangGraph / AutoGen / CrewAI 以及前沿公司的实现思路，返回对应内容的实现方向。这一阶段优先完善地基，后续再进 R10。」
>
> 现状列全部来自 2026-12-14 对 agent-service 源码的逐文件核实（详见 `project_foundation_limits.md`）。

---

## 一、总纲：地基的分层与对标结论

先给一个全局判断：**本项目的地基方向与业界主流完全同构**，缺的不是「换个框架」，而是**把现有机制补成完整形态**。证据如下：

| 业界概念 | 主流实现 | 本项目现状 |
| --- | --- | --- |
| 会话状态（短时记忆） | LangGraph checkpointer（每 super-step 存状态快照） | `Redis 快照 + MySQL agent_turn 流水`（方案 A 已同构） |
| 跨会话记忆（长时记忆） | LangGraph Store / CrewAI LTM / Anthropic sleep-time compute | `agent_memory 表 + 空闲蒸馏`（已同构雏形） |
| 人机交互 | LangGraph interrupt + time travel | `on_step` 观察者（只差控制点，R10-M2/M4 专线） |
| 可靠执行 | Temporal durable execution | `commit_turn` 方案 A（已同构，缺 retry） |
| 幻觉拦截 | 各家 prompt + 校验 | `citations 白名单`（比多数框架更严，保持） |

两个结论性判断：

1. **不用引框架**。LangGraph 的 checkpointer、Temporal 的思路、CrewAI 的内存分层，本项目已经用「自研但同构」的方式各覆盖了 60-80%。差的 20-40% 是**机制补全**（重试、checkpoint 链、分路召回、回滚），而这几块在现有架构上补比换框架便宜得多，也符合 AGENT.md 第 5 条决策「先不引 LangGraph 类框架」。唯一可以考虑引的**非框架依赖**是向量重排/分路检索工具（见 RAG 节），需单独报批。
2. **按「可靠执行 → 记忆 → 检索/上下文」的顺序补**。先让每个轮次**不丢、可重试、可回滚**（持久化+异常+中断恢复），再让记忆**提得出、召得准**（提取+检索），最后让上下文**能被看、被改**（那是 R10）。

下文每个维度：**现状 → 对标 → 借鉴点 → 实现方向（具体到代码位）**。

---

## 二、持久化（推荐最先做）

### 现状（已核实）

> 以下为 2026-12-14 改造**前**的现状；「实现方向」已按最终方案落地，现状中的三个局限里，快照链/任意轮回滚与 Redis 写失败读侧漂移已解决，其余两条见下方「仍属后续方向」。

- **双层写入**：Redis 热缓存（TTL 2h 滑动）+ MySQL 真相（`agent_turn`/`agent_context`）。`commit_turn` 刻意 MySQL 先、Redis 后 → 失败即回滚到本轮前（方案 A，很稳）。
- **三个局限**：
  - Redis best-effort 写失败 = MySQL 已提交但会话状态回退，**静默**（用户无感）。
  - 反序列化失败 = 静默重建新会话，focus/viewport 全丢（context_store.py:74）。
  - 单轮一旦提交不可回滚，没有「回到第 N 轮」。

### 对标

**LangGraph checkpointer**（[官方文档](https://docs.langchain.com/langgraph/persistence/)）：每个超步（super-step）结束后把**完整图状态** + **pending writes**（尚未合入状态的待定写入）落库，且每个 checkpoint 存 `parent_id` 指针连成**检查点链**。这才让「时间旅行」成为可能：`get_state_history()` 看历史 → `update_state()` 改某节点状态 → 从任意 checkpoint 分叉重跑。

**Temporal durable execution**：事件历史回放 + deterministic replay，活动至少一次执行、靠幂等键去重。**重试是服务端内建语义**，不是业务代码加个 try。

### 借鉴点

1. **checkpoint = 完整状态快照 + parent 指针**——回滚能力的第一性在「每份 checkpoint 本身存了完整图状态」，parent 指针把快照串成可走的链、让「回到任意轮再派生新分支」成为可能。本项目 `agent_context` 原先只有最新一份、`agent_turn` 只有增量流水 → 必须补「每轮一份快照 + parent 链」才能还原轮间完整状态（`focus`/`viewport`/`budget` 从增量推不回来），并支持任意轮时间旅行（最终落地方案见「十一」）。
2. **pending writes 思想**——Redis 写失败不该静默。借用的形态不是构件，而是**「提交只算一半」必须可见**：提交后 Redis 未写成功时，下次 `load` 应从 MySQL 恢复并把 `persist_warning` 带出来，而不是悄悄回到旧快照。
3. **checkpoint 最小单位**——LangGraph 是「每超步」，本项目天然的最小 checkpoint 是**每轮**（步骤边界已可重放，见中断恢复节）。轮内不再细拆。

### 实现方向（具体）

> **2026-12-15 最终定案（已落地）**：`agent_context` 改为**每轮一行 + parent 链**的链式快照表，支持任意轮回滚（LangGraph time travel fork 语义）。完整决策与理由见「十一」；此前讨论过的「`agent_turn` 加 4 列方案」「`agent_context` 不动」「只做前两轮回滚、标 SUPERSEDED」均已回撤。

- **`agent_context` = 链式快照表（每轮一行）**：复合主键 `(conversation_id, turn_no)`，列含 `parent_turn_no`（指向上一快照；`NULL` = 源头轮）、`snapshot_source`（`input` / `loop` / `fork`）、`snapshot_ts`（ISO8601），`state_json` 存**整份轮末 `AgentContext` 完整快照**（messages + focus + viewport + budget + last_outcome 一次全存；`focus`/`viewport`/`budget` 是覆盖式状态，从 transcript 增量**推不回来**，只能整份存）。`turn_no` 仍由唯一发号器 `agent_conversation.turn_count` 分配（fork 行也拿新 turn_no，禁止回跳）。
- **`agent_turn` 与 `agent_conversation` 职责不动**：`agent_turn` 仍是回合流水（问题/答案/引用/步骤/指标），`agent_conversation` 仍是发号器 + 索引 + 冷加载；快照与流水职责分离，对应 LangGraph `checkpoints` / `writes` 两张表同构。`user_id`/`project_id` 仍在快照列上冗余，不新增。
- **写入（`commit_turn`）**：每轮 `INSERT` 新快照行，`parent_turn_no` = 当前最新快照的 `turn_no`（无则 `NULL`），`snapshot_source` = 首轮 `"input"`、普通轮 `"loop"`。同轮重复 `INSERT` 由复合主键兜底拒绝（不静默覆盖）。
- **读取**：`load_context` 取 `ORDER BY turn_no DESC LIMIT 1`（最新 = head）；`load_snapshot(conversation_id, turn_no)` 读任意轮；`list_snapshots` 按 `turn_no DESC` 分页。
- **回滚/时间旅行（`rollback_to`，任意轮）**：读目标轮快照 → 反序列化并清空本轮产物 → 在**同一事务内**以 `snapshot_source="fork"`、`parent_turn_no=target_turn_no` 新插一行 fork 快照成为新 head（发新 `turn_no`，不插 `agent_turn` 流水）。**旧分支的快照与流水原样保留——不删改、不改 status、不标 SUPERSEDED**；旧分支任意一轮随时可按 `turn_no` 再次 rollback 继续。非法目标（`<=0` / 不存在 / 等于当前最新）在任何 INSERT 之前抛 `RollbackError`（`invalid_turn` / `unknown_turn` / `is_current`），不留半截 fork 行。
- **「活跃对话线」= head 的祖先链（派生，不落列）**：`load_turns` 只返回最新 head 沿 `parent_turn_no` 回溯到根收集的 `turn_no` 集合对应的流水（`_active_turn_nos`），因此对话面只显示当前线；旧分支轮仍在库、可按 `turn_no` 单独读/再 fork。无快照的旧会话退化为原全量查询。
- **API 与缓存**：`ConversationStore.rollback` = `repo.rollback_to` 成功后把 fork head 回填 Redis 热缓存；`POST /internal/agent/conversations/{id}/rollback`（body `{userId, projectId, targetTurnNo}`，零 LLM）返回 `{conversationId, turnCount, revertedTo, messages}`，错误 400 `ROLLBACK_INVALID_TURN` / `ROLLBACK_UNKNOWN_TURN` / `ROLLBACK_IS_CURRENT`。`load_or_none` 在 Redis hit 后比对 `budget.turns` 与 MySQL 最新快照 `turn_no`，**Redis 落后即用 MySQL 快照覆盖并回填**（兜住 commit/rollback 之后 Redis 没写成的读侧漂移；MySQL 无快照时不丢弃热缓存）。
- 资源选型：**MySQL 真相库内改造，不引 SQLite**。迁移 `0003` 直接删旧 `agent_context` 表并按新 schema 重建（旧数据不迁移、不备份）。
- 仍属后续方向、本次未做：`commit_turn` 的 Redis 写失败显式降级标记透出（`persistDegraded`）；反序列化失败重建时写入可视化 EVENT 消息；冷会话从最近快照恢复 `focus_stack`/`viewport`。

**验收闭环**：任意轮 rollback 后切到 fork 新 head、旧分支仍可按 `turn_no` 读取并再次作为回滚目标；`load_turns` 只返回当前 head 祖先链；rollback 后 Redis 同步刷新；Redis 落后于 MySQL 时下一次 `load_or_none` 自动对齐。

---

## 三、异常处理 + 重复调用（与持久化同批）

### 现状（已核实）

- 错误分类已分层：`ToolError`（模型可自改的参数错）→ 回喂；`ToolTransportError`/`LLMTransportError` → 回喂一条；`InternalAuthError`/`LLMNotConfiguredError` → 必须炸。方向对。
- **局限**：传输类错误**无重试**——一次超时/连接失败就回喂「工具不可用」，模型再调一次等于从零重打。幂等基础已具备（`_cache_key` 同工具同参数合并去重）。

### 对标

**Temporal retry policy**：[按 activity 配置重试](https://temporal.io/docs/retry-policies)，指数退避 + 最大尝试次数 + 抖动；**幂等是前提**——因为 retry 是「at-least-once」，重复执行必须无害。LangGraph 同样在 executor 层对工具调用做有限重试。

### 借鉴点

- **把「重试」从框架语义借成本地实现**：传输类失败（连不上/超时/非 200）是**唯一值得重试**的一类（参数错不该重试，那是模型自己改）；重试只应发生在**幂等工具**上（本项目 9 个数据工具全部只读 → 全部幂等 → **全部可重试**）。
- 指数退避 + 上限（1 次原地重试 + 1 次翻倍等待），**总成本可控**（单步预算里 step 只计一次）。

### 实现方向（具体）

- `agent_loop._run_call` 的 `ToolTransportError` 分支改为**重试一次**（同参数，`_cache_key` 已保证幂等，直接复用上一份结果即算作浪费一步）。用 `asyncio.wait_for` 再包一次，重试仍失败才回喂 transport 消息。
- 同步修 `/ask` 与 `/ask/stream` 对 `InternalAuthError` 的不一致：stream 的 `except Exception`（agent.py:263）把配置错误吞成 ERROR 帧，改为**先 catch InternalAuthError 再 catch Exception**，让配置错误也能在 stream 里以 ERROR 帧明确暴露（并保持 401 该炸的本意）。
- `_clip` 8k 硬截断改为**保界截断**：优先在换行处断，切不完整行时补 `…`（防止把 method-body 源码切到半截回喂，模型读到半个方法）。可借 `explain._truncate` 的句末截断思路，抽成共享纯函数。

**验收闭环**：契约测试注入「第一次 transport 失败、第二次成功」的 JavaClient 假对象 → 循环自动重试成功且 step 只记一次。

---

## 四、记忆提取（距离 Anthropic 最近的一格）

### 现状（已核实）

- 两条写路径：用户显式「记住X」（触发词 → `explicit_draft`）+ 空闲 30min 后台蒸馏（`distiller`：读 agent_turn 流水 → 独立 LLM → 1-3 条 FACT/OPEN_QUESTION）。
- **局限**：`mark_stale` 调用方未接（Java 重新分析后旧 rev 记忆仍 active）；蒸馏产物索引失败无后台重试；`should_recall` 的上轮澄清（after_clarify）该查没查（memory.py 注释自认）。

### 对标

**Anthropic「Agentic Memory」**（[官方博客 2025-01](https://www.anthropic.com/engineering/effective-context-engineering-for-ai-agents) / [memory](https://www.anthropic.com/engineering/contextual-memory-and-sleep-time-compute)）提出 **sleep-time compute**：**空闲时段把近期完整 transcript 处理成长期记忆**，未来交互只把**相关记忆**加载进上下文。核心动作就是「记录 → 提炼 → 关联」三段 —— **本项目 distiller 已经是它的本地实现**。

差异只在两点，恰好是本项目缺失的：
1. **提炼后要做「关联/合并」**——Anthropic 强调提炼出的记忆要能**关联到已有记忆**（去重、更新、废弃）。本项目 `agent_memory` 的 unique key 只能防「文本一字不差」，做不到「同一事实、不同措辞」的合并。
2. **失效要能自动发生**——本项目 `mark_stale` 有机制但没人调。

**CrewAI** 与 **LangMem**（LangChain 记忆 SDK）把记忆分层为 STM/LTM/**Entity Memory**（实体化的人/物/概念）。本项目 `subject_uids` 已经是实体记忆雏形，但没当成一等公民用（未用于检索过滤）。

### 借鉴点

- **比赛的正是两个钩子**：蒸馏出记忆后**同主体去重/合并**（按 `subject_uids`）+ **`mark_stale` 接到调用方**。这两点都改掉后，记忆层就从「能写」变成「能自我维护」，是最贴近 Anthropic sleep-time 的完整形态。
- **Entity Memory 意识**：`subject_uids` 已存在，检索方向（下一节）应该用它做精确路，而不是只靠向量。

### 实现方向（具体）

- **蒸馏合并**：`distiller._distill_session` 在 `remember` 前，先按 `(subject_uids, type)` 查已有 active 记忆（`memory_repo.list_by_subject` 已具备），文本相似度高（比如共享主语+重叠 token 超阈值）则**并入已有行**（`upsert` 的 update 分支）而不是新插一条。纯判定函数单独拆出来可脱库测。
- **`mark_stale` 接调用方**：Java 侧重新分析成功后的回调（`/index` 触发链路）里，调 Python 的 `mark_stale(project_id, current_rev)`。注意跨服务接线——在 Java 网关调 Python 的地方（现有 /internal/agent/* 或新加一条），或由 Python 在索引完成时自行触发（更内聚，见「记忆检索」节的接线讨论）。
- **after_clarify 真查**：`should_recall` 已有 `if last_outcome == "CLARIFY": return "after_clarify"` 分支，**把它从失效态激活**——上一轮澄清后这轮的首问先召回一次记忆（现注释已自认该做，只是没启用）。
- 附：`remember` 索引失败的后台重试：`agent_memory` 加一列 `needs_reindex`（或复用 `status`），蒸馏扫描顺带把「行写了但没建立 Qdrant 索引」的补齐。

**验收闭环**：两次会话中对同一实体说了不同措辞的同一结论 → 库里只有一条（更新过，trust 提升）；Java 重新分析后旧 rev 记忆 Query 召回不到、但 MySQL 行还在（stale 未删）。

---

## 五、记忆检索（CrewAI 分层 + 多路）

### 现状（已核实）

- 单路：一个 query 原文 → dense+sparse RRF topK → 注入 prompt（上限 5 条）。触发规则 `should_recall` 有锚点不查。
- **局限**：无分路（subject 精确 + 向量的混合）、无置信度门槛、prompt 渲染不带 score、`use_count` 只用于容量淘汰没用于注入调节。

### 对标

- LangGraph **Store 语义记忆**：namespace（代理/用户）存 KV + 可选向量语义检索。
- CrewAI：**LTM（向量）+ Entity Memory（结构化实体）两路并存**，检索时按需组合。
- 前沿（mem0 等）：**Query 改写 + 分路召回 + 得分排序 + 保留 topK**。

### 借鉴点

- **两条召回路的组合**：①向量路（现状，已好）②subject 精确路（`memory_repo.list_by_subject` 已存在，只差接线到检索流程）。一条 query 命中实体名时，精确路的 DAU 单位成本远低于向量路、且更准。
- **门槛 + 排序展示**：score 是已落库/已回传的字段（`MemoryHit.score`），只差「进 prompt/进前端展示」和「低于门槛不注入」。

### 实现方向（具体）

- `turn_support.recall_memories` 改为**双路并发**：向量路（现有）+ 精确路（从 message 里 `simple_name` 命中 `_window_uids` 的实体 → `list_by_subject`）；合并后按 score 排序取 topN。
- **置信度门槛**：`MemoryHit.score` 低于 `settings.memory_recall_threshold` 的记忆不注入（但可留在「未命中」的检索诊断里）。
- **渲染带分路信息**：`render_memories` 的行前缀加 `[向量]/[实体]`，前端能看出这条记忆从哪来的（喂料面板 R10-M1 正好吃它）。
- 附：注入条数按 `use_count` 调节（用得多的记忆给更高权重/更多席位），把 `mark_used` 的数据真正用起来。

**验收闭环**：会话 A 记住「OrderService 缓存要清」，会话 B 问「OrderService 缓存怎么处理」→ 精确路命中，且 prompt 里该条带 `[实体]` 标记、score 展示。

---

## 六、RAG 使用（用户问题检索，Anthropic 上下文工程）

### 现状（已核实）

- 无锚点才检索；dense+sparse RRF 混合，8s 超时，失败回空候选（绝不拖主链路）。候选 uid 既是起点又是检索消息。
- **局限**：`Candidate.score` 存在但渲染不带；`rewritten_query` 列存在但检索用原文；失败只回空、无重试；单一 query 无改写。

### 对标

前沿 RAG（Anthropic 上下文工程博客 + 各厂落地）的三板斧：**query 改写 → 分路检索 → 互为证据的引用校验**。前两板本项目有半截（有 RRF 混合、有 rewritten_query 列没用）；第三板本项目**已经做得比业界严**（citations 白名单），这是差异化，不能丢。

### 借鉴点

- **query 改写复用 `rewritten_query` 列**：检索前先用便宜的改写（或直接复用上一轮 `rewritten_query`，它是为这个活的）——把「OrderService 怎么工作的」规范成可检索的「OrderService 职责 + 调用链」。改写成本可控（一次 LLM 调用或规则化模板）。
- **得分进渲染**：`_candidates_block` 加 score 与来源（向量命中 vs 能力命中），前端可显示「检索置信度」。这不改变模型看到的语义，但让「为什么检到它」可见（R10-M1 的地基）。

### 实现方向（具体）

- `retriever.search` 前先跑一次 **query 规范**（复用 `rewritten_query`；无独立 LLM 时降级用原文），结果带进 `Retrieval`。
- `prompt._candidates_block` 与 `_capabilities_block` 的行尾加 `score=X.XX`；`render_candidates` 不改签名（参数已含 Candidate，直接读字段）。
- **检索失败加一次重试** 或至少把 `retrieve(failed:…)` 的 step 保留（现状已保留）——检索是附加路径，重试是低成本加健壮性（与异常处理节的传输重试同一机制，可复用）。
- **不做的事**：不引入独立 rerank 模型（成本/复杂度超本项目现阶段的收益，除非用户点名）。向量重排工具的引入需单独报批。

**验收闭环**：检索失败（人为关 Qdrant）时 `retrieve(failed:…)` 出现且轮次照常；有候选时前端/日志能看到各候选 score。

---

## 七、中断恢复（R10 的动作，但地基里打卡）

### 现状（已核实）

- `/ask/stream` 断连 = `CancelledError` → **整轮丢弃不落库**（agent.py:233）。这是最痛的一个洞，也是 R10-M4 的第一刀。
- `on_step` 是**观察者**不是控制点（agent_loop.py docstring 明说）——能看到步骤，不能暂停/转向。R10-M2「按停」需要它。
- **地基已具备**：数据工具全只读 + `navigate` 只改本地态 → **步骤边界天然干净、可重放**。这是 LangGraph 才靠 checkpointer 给的东西，本项目天然就有。

### 对标

**LangGraph interrupt + time travel**（[官方文档 human-in-the-loop](https://docs.langchain.com/langgraph/human-in-the-loop/)）：

- `interrupt()` 在 **checkpoint 处**暂停图，等人类输入，之后用 `Command(resume=...)` 从暂停点继续。
- **Time travel**：`get_state_history()` → `update_state()` → 从任意历史 checkpoint **分叉**重跑——「回到第 N 轮改一个节点再继续」。

对到本项目：`interrupt` = 步骤边界（已有）；`Command(resume)` = 「按停后从暂停的 step 续跑」（M4）；`update_state` = 「改某一轮产物再续」（时间旅行，吃持久化节的 `parent_turn_no`）。

### 借鉴点

- **M4 第一刀的精确定义**（已有路线文档）：断连后不丢轮 → 在步骤边界留一个**检查点**（就是 commit_turn 每轮落库的 turn 记录，加上持久化节的 checkpoint 链），重连后能识别「上一轮跑到第几步、取到什么」并**从那里继续**，而不是整轮重来。
- **`interrupt` 的控制点语义**：`on_step` 从纯观察者升级为「可请求暂停」——暂停点一定在步骤边界（Side-effect 安全），暂停时已收集材料完整可展示（R10-M2 截取）。

### 实现方向（具体）

- **断连不静默**：`/ask/stream` 在 `run()` 的 `CancelledError` 分支里，改为「**把已跑的步骤与证据作为检查点落一份**」（写入 `agent_turn` 的 `outcome='INTERRUPTED'` 一行 + Redis 快照里记录 `interrupted_step`），而不是完全丢弃。重连时 `store.load` 看到 INTERRUPTED 状态，可提示用户「续跑上一轮」。
- **`on_step` 加暂停通道**：给 `run_agent_turn` 增加 `step_signal`（可选控制），观察者能请求「在当前步骤边界停」。默认不停（与 R10-M2 已拍板的「默认不停+随时按停」一致）。
- **续跑原语**：从 checkpoint 恢复 = 用 `agent_turn` 该轮的 `tool_results`/`evidence` 重建在途状态，跳过已执行步骤，只发剩余 LLM 消息。这条与持久化节的 checkpoint 链配套。

**验收闭环**（与路线文档场景 E 相同）：工具循环中断开 SSE → 得到「已到第 N 步」的检查点 → 下次 `/ask` 从第 N+1 步续跑，无重复副作用、无静默丢弃。

---

## 八、综合对照表与建议执行序

| 维度 | 最强对标 | 本次借的具体机制 | 落到代码位 | 排期 |
| --- | --- | --- | --- | --- |
| 持久化 | LangGraph checkpointer | `agent_context` 每轮一行复合主键 `(conversation_id, turn_no)` + `parent_turn_no`/`snapshot_source`/`snapshot_ts`；任意轮 rollback = fork 新 head、旧分支保留；活跃线 = head 祖先链；Redis 落后即刷新兜底 | `orm.py`/`conversation_repo`/`conversation_store`/`agent.py` | **第 1 批（已落地）** |
| 异常/重试 | Temporal retry | 幂等工具重试 1 次、stream 配置错误不吞、clip 保界 | `agent_loop._run_call`/`agent.py`/`explain._truncate` | **第 1 批** |
| 记忆提取 | Anthropic sleep-time | 蒸馏去重/合并 + mark_stale 接调用方 + after_clarify 激活 | `distiller`/`memory_repo`/`memory.should_recall` | **第 2 批** |
| 记忆检索 | CrewAI / mem0 | 双路召回 + 门槛 + score 渲染 + use_count 调节 | `turn_support.recall_memories`/`render_memories` | **第 2 批** |
| RAG | Anthropic 上下文工程 | query 改写(rewritten_query) + score 进渲染 + 失败重试 | `retriever.search`/`prompt._candidates_block` | 第 2 批 |
| 中断恢复 | LangGraph interrupt/time travel | 断连落检查点 + on_step 暂停通道 + 续跑原语 | `agent.py`/`agent_loop`/`conversation_store` | 横跨，R10 承接 |
| 幻觉拦截 | （保持自研） | **不改**，防线不变 | —— | 始终 |

**建议对每批出一个独立实现计划**（本文件是方向；执行仍按「先设计文档、经用户批准后每批一个计划」走）。第 1 批（持久化+异常）改动集中在 store/loop，是后续所有维度的地基，建议最先。

## 九、补记：2026-12-15 用户四问答复（结论并入上文）

1. **回滚范围**：最终定案为**任意轮回滚**（不做「只回前两轮」的简化口径；早期简化方案与「每轮留 `snapshot_json` 滚动 3 份」已废弃），见第十一节。
2. **什么是「分叉」**：LangGraph checkpoint metadata 的 `source` 只取 `input / loop / update / fork` 四种，正常执行是 `loop`（每超步一个 checkpoint，`parent_config` 指向前一个 → 链表）；**分叉 = `get_state_history()` 回到历史某 checkpoint → `update_state()` 改该处状态 → 以 `fork` 源从那个历史点重跑**，新 checkpoint 的 parent 指向历史点而非链尾 → 一条线变成一棵树。对应本项目：正常轮 `parent_turn_no` 指上一轮；`rollback_to` 从任意已有快照按 `fork` 源新插一行成为新 head，旧分支原样保留、可再被指定继续；不标 `SUPERSEDED`，活跃对话线由 `load_turns` 沿 head 的 `parent_turn_no` 祖先链派生。
3. **中断书签**：`interrupt()` 在 checkpoint 处暂停，往 `pending_writes` 留一个 RESUME 槽（`WRITES_IDX_MAP: RESUME=-4`）；恢复 = `Command(resume=...)` 填槽，`_scratchpad` 把它作为中断点输入继续。ArchMind 对位：断连时落 `outcome='INTERRUPTED'` 轮 + `interrupted_step`（=书签，记住「跑到第几步、取到什么」），续跑从该步骤边界继续，不进整轮。
4. **LangGraph 是否「不每轮全量重喂」——以源码核实（langgraph-prebuilt 1.1.3 `chat_agent_executor.call_model`，671-679 行）**：`model_input = _get_model_input_state(state)` 取 state 里**整个** `messages` 通道后 `model.invoke(model_input)`——**每步仍把累积历史全量重发给 LLM**。LLM 是无状态 API，历史每轮必须重建，这点删不掉、所有框架一致。真实差异在**状态管理粒度**三点：
   - **写入是增量**：`messages: Annotated[..., add_messages]`（reducer 追加），节点返回 `{"messages": [一条]}` 只追加不覆盖 → 持久状态是「列表+增量」、可裁剪（`remove_messages`）、可审计；
   - **读取是分区**：`_proc_input` 只把节点**订阅的 channel** 的值传入，图的其他部分不随整个历史抖；
   - **触发是版本化**：`_triggers` 按 channel 版本号判哪些节点有新输入才重跑，而非全图重算。
   ArchMind 对位（agent_loop.py:274-277）：每轮也是整包重发消息（与 LangGraph 一致，无需改也不可能改）；真正的差别是 ArchMind 每轮把 focus/viewport/budget/记忆渲染成超长 system prompt **一起**进 LLM（=每轮全量重组），LangGraph 则是独立 channel 按需喂。持久化节「每轮快照+增量流水」正对应「增量写、按需读」这个心智；喂料如何组装/裁剪留给 R10 上下文工程。

## 十、附录：Checkpoint 结构解剖与实例（源码核实，供持久化设计对位）

上文多处把 LangGraph checkpoint 当作对标依据。为让设计有据可查，以下以 `langgraph-checkpoint 4.3.2` + `langgraph-checkpoint-sqlite 3.2.0` 源码为准，解剖 Checkpoint 这套结构的四个部分，并给出一个贯穿实例。

### 10.1 Checkpoint 本体：7 个字段（TypedDict，不是类）

`Checkpoint` 是一个 **TypedDict（7 字段）**，运行时不创建对象，只是普通 dict。字段即"图的一份完整状态快照"：

| 字段 | 类型 | 存什么 | 作用 |
| --- | --- | --- | --- |
| `v` | int | 格式版本（当前=1） | 序列化兼容判断 |
| `id` | str | checkpoint 唯一 id，单调递增 | 定位/排序 |
| `ts` | str | 创建时间 ISO8601 | 审计/展示 |
| `channel_values` | dict[channel→值] | 每个 channel 此刻的**完整快照值** | **核心事实：回滚/恢复的全部内容** |
| `channel_versions` | dict[channel→版本号] | 各 channel 的最新版本号，单调 | 判断"谁变了" |
| `versions_seen` | dict[节点→dict[channel→版本]] | 每个节点**上次见过**的各 channel 版本 | **决定下一步重跑谁**（`_triggers`：`versions.get > seen.get` 才重跑） |
| `updated_channels` | list | 本 checkpoint 相比上一个更新过的 channel 名 | 增量审计 |

> 延伸：`copy_checkpoint` 还会额外带出 `pending_sends`（运行时 dict 允许扩展字段），但七字段是本体。

### 10.2 CheckpointTuple：5 成员（NamedTuple）——存取的"一行"

库的读写接口不直接返回裸 checkpoint，而是返回 `CheckpointTuple`：

1. `config`（`RunnableConfig`）——含 `thread_id` / `checkpoint_ns` / `checkpoint_id`，主键三要素；
2. `checkpoint`——就是 10.1 那个 dict；
3. `metadata`——见 10.3；
4. `parent_config`——见 10.4；
5. `pending_writes`——见 10.5。

### 10.3 metadata：导航/审计索引进（TypedDict，total=False，5 字段）

不是"状态内容"，是**这行 checkpoint 的说明牌**：

| 字段 | 取值 | 含义 |
| --- | --- | --- |
| `source` | `"input" / "loop" / "update" / "fork"` | **-1 是首个 input，0 是首个 loop**；`fork` 来自时间旅行改状态 |
| `step` | int | 超步数 |
| `parents` | dict[命名空间→checkpoint_id] | 跨命名空间（多图/子图）的 parent 记录 |
| `run_id` | str | 关联写入它的 run |
| `counters_since_delta_snapshot` | dict (beta) | 增量快照计数器 |

### 10.4 parent_config：外键指针，不是被存的内容

`parent_config` 本身**不落库为快照数据**——它是"指向父 checkpoint 的链指针"。落库后就是 `checkpoints` 表的 `parent_checkpoint_id` 列；`get_tuple` 读取时用

```python
{"configurable": {"thread_id": ..., "checkpoint_ns": ..., "checkpoint_id": parent_checkpoint_id}}
```

这个 dict 结构临时重建（sqlite `__init__.py:297-307`）。**回滚能力 = `channel_values` 完整快照 + `parent` 链，两者缺一不可**：光有链没有快照聊胜于无，光有快照没有链无法连续走回历史。

### 10.5 pending_writes：动作日志（list[tuple]，不是 dict）

`PendingWrite = tuple[str, str, Any]` 即 `(task_id, channel, value)`，是**「动作日志」不是「时刻快照」**，落独立 `writes` 表。三个作用：

1. **super-step 原子性**：同一超步里各任务并发产出，先写进 `writes`，整步完成才把它们合入 `channel_values` 落新 checkpoint——崩溃只丢半截，不丢整步；
2. **interrupt 恢复**：`interrupt()` 在 checkpoint 处暂停，往槽位留一个 RESUME 槽（`WRITES_IDX_MAP: RESUME=-4`），恢复时 `Command(resume=...)` 填槽，`_scratchpad` 读它作为中断点输入继续；
3. **崩溃续跑**：跑一半被杀的 task 输出留在 `writes`，重启清 part 后能续。

**关键：正常跑完的 checkpoint，pending_writes 是 `[]`**——只有中断等待 / 跑一半被打断 / 并行解等待时非空。所以"pending_writes 里有东西"本身就是一个值得审计的信号。

### 10.6 SQLite 落库形态：两张表

```
checkpoints 表（核心，一行=一个 checkpoint）
  (thread_id TEXT, checkpoint_ns TEXT DEFAULT '', checkpoint_id TEXT,
   parent_checkpoint_id TEXT, type TEXT, checkpoint BLOB, metadata BLOB,
   PRIMARY KEY(thread_id, checkpoint_ns, checkpoint_id))

writes 表（动作日志，一次写入一行）
  (thread_id, checkpoint_ns, checkpoint_id, task_id, task_path DEFAULT '',
   idx INTEGER, channel TEXT, type, value BLOB,
   PRIMARY KEY(thread_id, checkpoint_ns, checkpoint_id, task_id, idx))
```

`checkpoint` / `metadata` / `value` 以 BLOB 存（jsonpickle 序列化）；读取时 `get_tuple` 把两表按（thread, ns, ckpt_id）拼回一个完整 `CheckpointTuple`。`load_pending_writes` 按 `writes_sort_key`（task_path, task_id, idx）排序取回。metadata 过滤用 `json_extract(CAST(metadata AS TEXT), '$.key')`。

### 10.7 贯穿实例：th-1 线程的一次带伞问答（4 个 checkpoint）

场景：用户问"今天会下雨吗？"→ LLM 调 `get_weather` 工具 → 工具返回"有雨" → LLM 答"带伞"。以 `thread_id=th-1` 为例，`/` 命名空间，逐超步落 checkpoint：

```
c0   step=-1, source="input"               channel_values={messages:[问:今天会下雨吗?]}
     versions_seen={"agent":{messages:0}}  metadata.parents={"": "c0"}（自指，链头）
     parent_checkpoint_id=NULL  ←────────── c0 没有父
c1   step=0,  source="loop"                channel_values={messages:[问, agent调get_weather]}
     c1.parent=c0
c2   step=1,  source="update"(工具写入)     channel_values={messages:[问, 调用, 返回:有雨]}
     c2.parent=c1                          write 表: (task=tooltask1, channel=messages, value=返回:有雨)
c3   step=2,  source="loop"                channel_values={messages:[问, 调用, 返回:有雨, 答:请带伞]}
     c3.parent=c2；（正常跑完）pending_writes=[]
```

四个部分对这段上下文的记录：

- **checkpoint（本体）**：`c` 系列 4 行，`channel_values` 从 1 条消息滚到 4 条，每份都是**完整 messages 快照** → 回滚到第 N 秒 = 取那份的 `channel_values`；
- **metadata**：`c0` 的 `source="input"`、`step=-1` 标记链头；`c1/c2/c3` 是 `loop/update/loop`；
- **parent_config**：`c0=NULL`、`c1→c0`、`c2→c1`、`c3→c2`，一条串起的链表；`get_state_history()` 沿 parent 回溯；
- **pending_writes**：`c2` 之前有 tooltask 的输出待合入（该超步的半截写），`c2` 合入后清空；正常走完 `c3.pending_writes=[]`；若 `c1` 处 `interrupt()`，则 `writes` 表有一行 `idx=-4` 的 `__resume__` 槽。

**对 ArchMind 持久化设计的对应关系**：`checkpoints` 4 行 ≈ 本项目 `agent_context` 每轮一行（复合主键 `(conversation_id, turn_no)`），`parent_checkpoint_id` ≈ `parent_turn_no`，`metadata.source` ≈ `snapshot_source`，`ts` ≈ `snapshot_ts`，`channel_values` ≈ `state_json` 整份快照；`agent_turn` 流水 ≈ `writes` 表的角色（动作/回合结果记录，与快照职责分离，不承载快照列）；`versions_seen` / `updated_channels` 不建列（单 agent 串行轮，无多节点重跑判定）；`pending_writes` 的「动作日志先于快照」思路对应后续的中断轮半截写设计，`writes` 表在 R10 前**无需模仿**。

## 十一、持久化方案定案：`agent_context` 每轮一行 + parent 链（2026-12-15）

> 本节点是「二、持久化」实现方向的**最终裁定与落地形态**，直接基于附录 10 的源码解剖。此前讨论过的「`agent_turn` 加 4 列承载 CheckpointTuple（`checkpoint_json` / `metadata_json` / `parent_turn_no` / `pending_writes_json`）」「只做前两轮回滚 + 标 SUPERSEDED」「`agent_context` 不动」均已回撤。

### 11.1 定案

| 决策点 | 定案 | 理由 |
| --- | --- | --- |
| 快照存哪 | **`agent_context` 改为链式快照表（每轮一行）**，MySQL 8 内改造，不引 SQLite | 快照是「状态」、`agent_turn` 是「流水」，职责分离；MySQL 已是真相库，不新增运维依赖，符合 AGENT.md「先不引框架类依赖」 |
| 主键与发号 | **复合主键 `(conversation_id, turn_no)`**；`turn_no` 由唯一发号器 `agent_conversation.turn_count` 分配，**fork 行也拿新 `turn_no`**（只增不回跳、不用负数） | 同一会话多轮/多分支行并存且主键不冲突；同轮重复 `INSERT` 由数据库主键兜底拒绝，不静默覆盖 |
| 快照粒度 | **整份轮末 `AgentContext` 快照**，一次全存进 `state_json` | `focus`/`viewport`/`budget` 是覆盖式状态，从 transcript 增量推不回来 → 只能整份存；单 agent 串行、无多节点并发消费方，不拆 channel |
| 回滚模型 | **LangGraph time travel / fork 语义**：`rollback_to` 读任意已有轮快照 → 复制为**新 fork 行**成为新 head（`snapshot_source="fork"`，`parent_turn_no=目标轮`）；**旧分支快照与 `agent_turn` 流水永久保留**，不改 status、不标 SUPERSEDED、不删改，随时可按 `turn_no` 再次被指定继续 | 与 LangGraph 一致：时间旅行不是「回退覆盖」，而是「从旧点长出新分支」，历史永不丢弃（`pregel/_loop.py` 先写 `source="fork"` 新 checkpoint）；且无破坏性写，回滚可逆 |
| 活跃对话线 | **最新 head 沿 `parent_turn_no` 回溯到根的祖先链（派生，不落库）**；`load_turns` 只返回该链上的 `agent_turn` 流水 | 不引入 `SUPERSEDED` / 作废标记——「当前对话」由拓扑结构决定；旧分支轮仍可按 `turn_no` 单独读或再 fork |
| 旧 `agent_context` 数据 | **不迁移直接删**，迁移 `0003` drop 后按新 schema 重建 | 用户已拍板；旧表只有每会话一行最新态，无历史可迁 |

### 11.2 表结构与 LangGraph 字段映射

`agent_context` 最终列：`conversation_id` + `turn_no`（复合主键 `pk_agent_context_conv_turn`）、`user_id`、`project_id`、`parent_turn_no`（可空，`NULL` = 源头轮）、`snapshot_source`（`input` / `loop` / `fork`）、`snapshot_ts`（ISO8601）、`state_json`（整份 AgentContext）、`model_version`；去掉旧 `updated_at`（每轮一行，时刻由 `snapshot_ts` 记录）。`agent_turn`、`agent_conversation` 表结构不动。

| LangGraph CheckpointTuple | 语义 | ArchMind 落点 |
| --- | --- | --- |
| `v` | 格式版本 | `AgentContext.version`（列 `model_version`） |
| `id` | checkpoint id（单调） | `turn_no`（发号器保证连续递增） |
| `ts` | ISO8601 | `snapshot_ts`（回合时刻仍由 `agent_turn.created_at` 记录） |
| `channel_values` | 每 channel 完整快照 | `state_json`：整份轮末 ctx |
| `channel_versions` | 各 channel 版本号 | 不新增（单 agent 串行 → 退化为 `turn_no`） |
| `versions_seen` | 谁该重跑 | 不新增（单 agent 只有一个执行者） |
| `updated_channels` | 本轮更新的 channel | 不新增（天然 = 本轮 delta，在 `agent_turn`/快照 diff 中） |
| `metadata.source` | `input/loop/update/fork` | `snapshot_source`：首轮 `input`、普通轮 `loop`、回滚 fork `fork` |
| `metadata.step` | 超步数 | `turn_no` |
| `parent_config` | 指向前一份 | `parent_turn_no`（`NULL` = 源头轮） |
| `pending_writes` | 未合入写入 | 不落快照表（中断/半截写另议，见 11.5） |

### 11.3 写入 / 读取 / 回滚 / 切面流程

```
写入 commit_turn（正常一问一轮）
  锁 agent_conversation 行 → turn_count+1 发 turn_no → INSERT agent_turn 流水
  → parent_turn_no = max(agent_context.turn_no)（无则 NULL）
  → snapshot_source = "input"（首轮）/ "loop"（其余）
  → 先回填 ctx.user_id / ctx.budget.turns 再序列化整份 ctx → INSERT agent_context 新行
  → 成功后 ConversationStore 才写 Redis（方案 A：MySQL 先、Redis 后）

读取
  load_context = WHERE conversation_id/user/project ORDER BY turn_no DESC LIMIT 1（最新 = head）
  load_snapshot(cid, turn_no) = 读任意轮（时间旅行的读侧）
  list_snapshots = ORDER BY turn_no DESC 分页

回滚 rollback_to(user, project, cid, target_turn_no)（任意已有轮，单事务）
  校验（全部在任何 INSERT 之前）：
    target <= 0            → RollbackError("invalid_turn")
    target == 当前最新 turn → RollbackError("is_current")     # 幂等防重
    load_snapshot 为 None  → RollbackError("unknown_turn")
  → 反序列化目标轮快照为 ctx（messages/focus/viewport/budget 一次还原）
  → 清空 ctx.turn 产物、ctx.turn_start = len(ctx.messages)
  → 发新 turn_no，INSERT agent_context 新行：snapshot_source="fork"、parent_turn_no=target
    （不插 agent_turn 流水行——fork 代表「回到历史状态」，不是新一问）
  → 旧分支的快照与流水原样保留，不 UPDATE 任何 status
  → ConversationStore.rollback 成功后把 fork head 写进 Redis

活跃对话线（派生，不落列）
  _active_turn_nos(cid) = 从最新 head 沿 parent_turn_no 回溯到根收集的 turn_no 集合
  load_turns = 只返回该集合上的流水（升序）；无快照的旧会话退化为原全量查询
```

例：1→2→3 后 `rollback_to(1)` 得新 head turn 4（parent=1）；在 4 上继续问得 turn 5（parent=4，活跃线 1-4-5）；再从旧分支 3 `rollback_to(3)` 得 turn 6（parent=3，活跃线 1-2-3-6）——turn 2/3/4/5 全在库，随时可再被指定，**没有 SUPERSEDED 状态**。

### 11.4 为什么不再用「`agent_turn` 加 4 列」方案

- **快照与流水职责分离**：`agent_turn` 是回合业务流水（问题/答案/引用/步骤/指标/蒸馏标记），天然与一次问答一一对应；checkpoint 是状态快照，fork 行不对应任何新问答。塞进一张表会出现「没有问题的流水行」或用 status 打补丁，污染流水语义与查询。LangGraph 自身也是 `checkpoints`（快照）+ `writes`（动作/结果）两表同构。
- **链式表只追加、可逆**：旧方案回滚要覆盖当前 ctx + 把其后各轮标 `SUPERSEDED` + 只保留最近 3 份快照，破坏旧分支、截断可回滚范围；新方案每次 fork 只 INSERT 一行新快照，旧分支原样保留可再选，任意历史深度都可时间旅行。
- **字段不必混装 JSON**：旧方案的 `metadata_json`（source/step/outcome/...）与 `pending_writes_json` 在新方案中不需要：`source` 独立成 `snapshot_source` 列、`step` 就是 `turn_no`、整份状态就是 `state_json`，没有为「像 CheckpointTuple」而多造两层 JSON。

### 11.5 为什么 `versions_seen` / `updated_channels` / `pending_writes` 不建列

LangGraph 的版本号字段服务于**多节点并发图**：靠 channel 版本判定「哪个节点有新输入要重跑」+「增量写只刷改了的部分」。本项目是**单 agent 串行轮**（一问一轮、一轮一个执行者），潜在并发消费者不存在——「谁该重跑」永远只有自己，「改了哪些 channel」就是本轮 delta，故不建列。`pending_writes` 承载「未合入半截写入」（中断/降级），与链式快照是另一条轴（动作日志先于快照），留待中断恢复/异常节处理，不混进 `agent_context`。

### 11.6 落库/读回路径改动点（已落地）

- `app/store/orm.py`：`ContextSnapshot` 改链式表（`turn_no`/`parent_turn_no`/`snapshot_source`/`snapshot_ts` + 复合主键 `(conversation_id, turn_no)` + owner 索引）；`agent_turn`/`agent_conversation` 不动；
- `alembic/versions/0003_context_checkpoint_chain.py`：drop 旧 `agent_context` 后按新 schema 重建（旧数据不迁移）；
- `app/store/conversation_repo.py`：`commit_turn` 改为每轮 INSERT 快照（`_persist_round` 共用发号/落库）；`load_context` 取最新一行；新增 `load_snapshot` / `list_snapshots` / `rollback_to`（`RollbackError` 带 `invalid_turn`/`unknown_turn`/`is_current`）；`load_turns` 按 `_active_turn_nos` 只返回 head 祖先链；
- `app/store/conversation_store.py`：新增 `rollback()`（repo 成功后刷新 Redis 热缓存到 fork head）；`load_or_none` 在 Redis hit 后比对 `budget.turns` 与 MySQL 最新快照 `turn_no`，**Redis 落后即用 MySQL 快照覆盖并回填**（MySQL 无快照时保留热缓存）；
- `app/models/protocol.py` + `app/api/agent.py`：`RollbackRequest` + `POST /internal/agent/conversations/{conversation_id}/rollback`（零 LLM；200 返回 `{conversationId, turnCount, revertedTo, messages}`；400 `ROLLBACK_INVALID_TURN` / `ROLLBACK_UNKNOWN_TURN` / `ROLLBACK_IS_CURRENT`）。

**来源**：[LangGraph persistence](https://docs.langchain.com/langgraph/persistence/)、[LangGraph human-in-the-loop & time travel](https://docs.langchain.com/langgraph/human-in-the-loop/)、[Anthropic: contextual memory & sleep-time compute](https://www.anthropic.com/engineering/effective-context-engineering-for-ai-agents)、[CrewAI memory](https://docs.crewai.com/concepts/memory)、[Temporal retry policies](https://temporal.io/docs/retry-policies)（AutoGen 搜索引擎未返回稳定结果，本文未编造其细节）。