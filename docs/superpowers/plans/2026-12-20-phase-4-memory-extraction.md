# ArchMind 阶段四 · 记忆提取

2026-12-21 更新 · 4A、4B 已实现并通过隔离 MySQL 验证。4C、4D 保留为计划。对应[地基改造指南第四节](../../../agent-service/2026-12-14-foundation-architecture-directions.md#memory-write)。下文的代码链接直接指向仓库文件。

**用户已确认的回滚规则**　显式保存和后台提取的记忆，只要在回滚前已经写入，都继续保留，仍可供同一用户在同一项目中跨会话使用。回滚只改变后续提取可以读取的轮次。切换分支不删记忆、不隐藏记忆、不重置已消费标记。图版本变化、到期、容量淘汰仍独立生效。

**本次交付**　让后台和历史页看到同一条对话分支，然后只从其中未处理的问答提取。4A 负责选轮，4B 在模型返回后复核并原子提交。

| 顺序 | 要回答的工程问题 | 完成标志 |
| --- | --- | --- |
| [4A 选轮](#a) | 现在可以读哪些轮？ | 先沿快照父链选轮，再分页。旧分支既不占名额，也不丢资格 |
| [4B 提取与整合](#b) | 什么值得记？依据是什么？ | 两类语义记忆有来源，提交前复核，记忆与消费标记一起提交 |
| [4C 显式记忆](#c) | 什么时候能告诉用户“已记住”？ | 真实轮号、记忆行、回答和历史相符。提交失败没有成功确认 |
| [4D 召回校验](#d) | 向量命中仍然有效吗？ | MySQL 查不到或已失效的候选不会进入提示词 |

[4A 架构](../../../agent-service/2026-12-14-foundation-architecture-directions.md#phase-4a) 与 [4B 设计范围](../../../agent-service/2026-12-14-foundation-architecture-directions.md#phase-4b) 已确认。并发与一致性仅做五项 P0。本次完成前三项，显式保存和召回校验留待后续。沿用现有 Python、SQLAlchemy、MySQL、Redis、Qdrant 和独立蒸馏调用。保留 `MEMORY_ENABLED` 总开关、无锚点召回规则和现有引用白名单。第五阶段再优化主体检索与排序。第三阶段的真实模型对照可独立进行。

## 从一次回滚看清三个状态

假设 1、2、3、5 是正常问答，均在可处理的时间窗内。4 和 6 是复制快照产生的 fork，没有对应问答。表中每次扫描都假设会话已重新满足空闲条件。

| 动作 | 从最新快照回溯 | 历史页的问答 | 本次允许送给蒸馏模型的轮次 |
| --- | --- | --- | --- |
| 问三轮，尚未蒸馏 | 3 → 2 → 1 | 1、2、3 | 1、2、3 |
| 回到 1 生成 4，再问 5 | 5 → 4 → 1 | 1、5 | 1、5 |
| 1、5 已成功处理，仍在 5 | 5 → 4 → 1 | 1、5 | 空，不应占用扫描名额 |
| 回到 3 生成 6 | 6 → 3 → 2 → 1 | 1、2、3 | 2、3。1 已处理，5 已离开当前线 |

把条件换一个。若第 3 轮的“库存由 StockService 扣减”和自动结论在回滚前都已经提交，切到 5 后两条仍有召回资格。**能召回旧结论，不代表能再用旧流水生成新结论。** 测试时固定向量候选，分别断言两条记忆的可见性与蒸馏输入，避免把相似度排名误当成分支过滤。

## 改造前的证据

2026-12-20 在本地做以下隔离实验。查询用内存 SQLite 表执行现有仓库的读取语句，其余使用脚本化模型、仓库或客户端替身。没有连接生产库，也没有调用真实模型。

| 实验条件 | 观察到的现象 | 目标 |
| --- | --- | --- |
| head=5，所有轮次仍为 `ACTIVE` | `load_turns` 得到 1、5，`load_undistilled_turns` 得到 1、2、3、5。设 `limit=2` 后得到 1、2 | 上限为 2 时仍取 1、5 |
| 轮 1 只有 Pay、rev=3，轮 5 只有 Stock、rev=8 | 模型声明来自 1 的 Pay 被记为 5、rev=8。声明来自 5 的 Pay+Stock 也被接受 | 第一条的来源仍为 1、rev=3。第二条整条拒绝。能否作为当前事实生效另看版本 |
| 第二条记忆写入抛错 | `distill_once` 仍计成功 1 个会话，1、5 都被标记已消费 | 整批回滚，允许重试 |
| 普通和流式入口的 `commit_turn` 均返回失败 | 两个入口各调用一次记忆写入，同时返回 `persistFailed=true` 和“已记住” | 保留回答，撤掉成功确认，不留下孤立记忆 |
| 同文的旧版自动草稿撞上新版显式记忆 | 合并函数保留了显式标签和原来源，却把主体换掉、版本从 8 降到 3 | 来源、信任、主体和版本取自同一条有效记录 |
| 模拟 MySQL 已标旧，Qdrant 删点超时 | 原 ID 仍被召回，使用次数也被更新 | 失效 ID 不注入、不计使用，后台继续补删 |

<a id="a"></a>

## 4A · 先选当前分支，再取上限

**方案三已实现。** 同一会话内分叉，沿快照父链动态计算资格。回滚不新建会话，不维护 `memory_eligible`。候选分页与实际蒸馏名额分开控制。

从 [ConversationRepo](../../../agent-service/app/store/conversation_repo.py) 读 `_active_turn_nos → load_turns → idle_conversations_for_distill → load_undistilled_turns`。回滚没有修改旧流水的 `status`。因此 `ACTIVE` 只能说明流水状态，判断分支要沿 `parent_turn_no` 回溯。

**第一条失败测试**　[test_persistence.py](../../../agent-service/tests/test_persistence.py) 的 `test_load_turns_follows_head_lineage` 已经构造了这两次 fork。复用它的准备步骤，在第 5 轮已提交、第二次回滚之前加以下断言即可定位问题。回归断言如下。

```python
batch = await repo.load_undistilled_turns(_USER_ID, _PROJECT_ID, cid, limit=2)
assert [t.turn_no for t in batch] == [1, 5]
await repo.mark_turns_distilled([t.id for t in batch])
assert await repo.load_undistilled_turns(_USER_ID, _PROJECT_ID, cid) == []
```

- [x] 第二次回滚生成 6 后断言只读 2、3。再查询原始流水，确认两次 fork 都没有插入问答，切换分支没有修改 2、3 的消费标记。
- [x] 提取可共享的祖先回溯逻辑，传入现有数据库会话，按用户、项目、会话限定快照和流水。无快照的迁移前会话保留历史兼容路径。有快照但父链断裂或成环时，后台跳过并计数，禁止扩大至全量历史。
- [x] 取材顺序为当前链 → 有问答流水 → `ACTIVE` 且 `memory_distilled_at IS NULL` → 排除纯导航 `NAVIGATE` → 轮号升序 → 上限。保留澄清和降级上下文，是否能产出事实由 4B 决定。检查 `load_recent_messages` 的坏快照回退也按当前链取最近窗口，防止通过历史重建绕过筛选。
- [x] 后台先按数据库时间筛空闲候选，按稳定顺序分批检查祖先链，合格后才计入会话上限。按 `(updated_at, id)` 翻页，批量读取父指针，满额或候选耗尽时停止。保留 30 分钟空闲、7 天扫描保护、最多 10 个会话和每批 30 轮的默认值。最后活动时间使用会话更新时间，覆盖 fork。取批次时再次检查空闲时间，避免排队期间用户恢复活动。7 天保护仍检查当前线最新待处理问答，避免刚回滚就批量处理很久以前的内容。
- [x] 保留默认不足 2 轮时不调用模型的行为。要标记“已跳过”也须通过 4B 的复核。旧分支、非 ACTIVE 流水和纯导航均不计入阈值。会话只剩旧分支待处理时，第二次扫描应没有该会话。同步更新 `test_idle_scan_query_works_on_real_mysql`，模拟空闲时同时调整会话和流水的时间。

**容易漏的测试**　让前 10 个空闲会话都只剩旧分支未处理，第 11 个有两轮合格问答。需要在本次扫描选到第 11 个。只在 `_distill_session` 里过滤一次，虽然能让错误输入消失，却会使后面的会话一直排不上。

<a id="b"></a>

## 4B · 先提取候选，再校验来源与整合

### 1. 只提取用户偏好和高价值技术结论

- [x] [蒸馏器](../../../agent-service/app/core/distiller.py) 调用独立的[提示词与解析器](../../../agent-service/app/core/memory_extraction.py)。对 4A 选出的用户问题与助手回答保留真实轮号。任务状态、工具正文、画布、焦点不作为独立提取对象。保留每批最多 3 条、每条最多 120 字，允许没有值得保存的内容。
- [x] 复用 [MemoryType](../../../agent-service/app/models/memory.py) 的 `PREFERENCE` 与 `FACT`。暂停自动生成 `OPEN_QUESTION`，保留历史行。同步检查渲染标签，避免把偏好显示为“未决”。不增加独立任务、情景、经验归纳、程序性记忆或会话摘要模块。
- [x] 自动提取保留 4A 的最小轮数规则。显式保存沿用已有入口，共用校验留到 4C。

以下示例要求能在对应轮找到完整原句。用户、项目、会话、图版本与信任级别由后端绑定。

```json
{"memories":[
  {"type":"PREFERENCE","text":"以后讲解代码时先展示调用链","sourceTurnNo":1,"subjectUids":[]},
  {"type":"FACT","text":"库存异常被捕获后未向事务代理抛出，导致本地事务未按预期回滚。","sourceTurnNo":5,"subjectUids":["com.x.OrderService"]}
]}
```

### 2. 保留来源索引，不复制证据正文

- [x] 两类均校验来源在当前批次内且属于同一用户、项目和会话。拒绝缺失、布尔、fork、批外轮号。复用 `source_conversation_id` 和 `source_turn_no`。多轮讨论可帮助理解，首版要求能定位一轮独立支持该结论的记录。多轮联合来源的存储方式待评估，不能用批次最大轮号或最大版本代替。
- [x] 偏好依据用户明确的持续性表达。仅助手承诺、一次性指令均跳过。无需图版本和实体证据。测试“以后先给调用链”可保存、“这次只看源码”不覆盖。
- [x] 技术结论须有复用价值且已核实。保留来源轮的有效 `graph_rev`，要求至少一个可见实体，逐个核验 `subject_uids ⊆ 该轮 evidence_json`。不取多轮并集。UID 合法仅说明实体出现过，无法证明因果关系或修复已验证。缺少支持时放弃该断言。长期记忆不保存完整工具结果或源码，不授予引用资格。

### 3. 先用确定性规则整合

| 关系 | 用户偏好 | 技术结论 |
| --- | --- | --- |
| 新增 | 记录明确的长期偏好和适用范围 | 记录已确认的根因及有依据的解决办法 |
| 重复 | 相同内容复用，保留可信来源 | 先核对版本和主体，再决定复用 |
| 补充 | 兼容要求可独立保留 | 保留可独立追溯的补充结论 |
| 冲突 | 同一作用域和类别下按用户实际表达顺序判断，明确替代时旧项标 `superseded` | 旧版本不覆盖新版本。同版矛盾不能靠相似度或写入时间裁决，已识别的冲突暂停采用并重新查证 |

- [x] 沿用 [记忆仓库](../../../agent-service/app/store/memory_repo.py) 的文本哈希唯一键。接受替换时，主体、来源、版本、信任、置信度一起更新，避免沿用旧的显式确认。类别字段形态和自动识别近义冲突的方式不在本次定案范围。不新增 LLM 合并调用。
- [x] 对照 [AWS 偏好提取与整合](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/user-preference-memory-strategy.html) 和 [Codex 提取规则](https://github.com/openai/codex/blob/main/codex-rs/memories/write/templates/memories/stage_one_system.md)，在 [提取测试](../../../agent-service/tests/test_memory_extraction.py)、[整合测试](../../../agent-service/tests/test_memory_merge.py) 和[蒸馏测试](../../../agent-service/tests/test_distiller.py) 固定新旧偏好、同文异主体、错误归轮和合法空数组等案例。

### 4. P0 提交复核与原子写入

[DistillationRepo](../../../agent-service/app/store/distillation_repo.py) 将读取和提交分开。`read_batch` 返回 head 和流水，`commit_batch` 重读并比较有序流水 ID。提交后仅同步仍有效的行，并尝试删除已失效的向量。

- [x] 模型调用前读取 head 和本批流水 ID，模型执行期间不持有数据库事务。返回后开启短事务，按 `_persist_round` 的顺序锁会话行，复核归属、head、来源集合和未消费状态。任何变化都放弃本批。即使 head 不变，已被其他任务消费的流水也不能重复提交。
- [x] 复核、全部有效记忆写入和标记本批消费共用同一 SQLAlchemy session 和事务。核对标记行数，任一写失败或行数不符则全部回滚。不能循环调用各自提交的 `MemoryService.remember`。合法空数组与不足轮数的跳过也要复核。模型异常、坏 JSON 和非空但全部无效的输出不标消费。
- [x] 提交后沿用现有向量化、写点和容量清理。向量失败不撤销数据库提交。本期不新增同步任务表或补偿流程。

<a id="c"></a>

## 4C · “已记住”以问答提交成功为准

当前 [agent_loop.py](../../../agent-service/app/core/agent_loop.py) 的正常回答和模板回答都会先调用 [remember_explicit](../../../agent-service/app/core/turn_support.py)，再由 [两个问答入口](../../../agent-service/app/api/agent.py) 调 `commit_turn`。两个请求从第 3 轮同时开始，都能猜出 4，数据库实际可能发出 4 和 5。应把来源绑定放在发号之后。

**建议选择同一 MySQL 事务内保存。** 先提交问答、再单独写记忆改动较小，但中间崩溃会丢失请求，并且历史里没有最终确认。现有 [app/main.py](../../../agent-service/app/main.py) 已让两个仓库共用 Database，可以复用 4B 的事务内 upsert。两个仓库仍须显式传递同一个 session。

1. [ ] `explicit_draft` 继续负责触发词、正文和主体选择。正常及模板路径只生成待保存草稿，暂存于 [TurnArtifacts](../../../agent-service/app/models/context.py)，不猜轮号、不执行外部写入、不追加确认。偏好依据用户原话，技术结论按 4B 校验来源。模板降级时只接受用户明确给出的正文，不从降级模板自动生成事实。
2. [ ] `_persist_round` 锁会话并发号后，以真实轮号和本轮实际落库的证据、版本验证草稿。建议用数据库保存点隔离可恢复的记忆写入错误。记忆行写入成功后，在准备持久化的副本上追加确认，**再构建** `answer_message`、`transcript_json` 和快照。现有 `build_turn_payload` 在发号前执行，需调整顺序。文案由 core 生成，store 只处理模型和事务。
3. [ ] 外层提交成功后才把最终文本同步给返回体和 Redis。普通与 SSE 共用一次结算，SSE 只发一帧最终回答。保存点内可恢复的错误只取消记忆，正常保存问答。连接失效、死锁导致整个事务失败时，保留无确认的原回答并置 `persistFailed`。提交结果未知时不宣称成功，不自动重放整轮。
4. [ ] “已记住”表示 MySQL 已保存。索引稍后可用，延迟不撤销确认。Redis 回填失败也不撤销提交。提交前取消不留半轮，提交后断连不补写第二份。记忆关闭、无触发或写入动作被忽略时不显示成功。

**验收位置**　将 [test_agent_loop.py](../../../agent-service/tests/test_agent_loop.py) 中 `test_explicit_remember_is_written_before_answer` 改为断言只产生草稿。把成功确认移到 [test_turn_endpoints.py](../../../agent-service/tests/test_turn_endpoints.py)、[test_ask_stream.py](../../../agent-service/tests/test_ask_stream.py) 和真实仓库测试。对照响应、流水、重载快照与记忆来源。再让两个请求共用旧上下文，分别检查实际轮号。并发提问时是否拒绝基于旧上下文生成的回答属于会话并发策略，本阶段只保证记忆归属。

<a id="d"></a>

## 4D · P0 召回时批量核验 MySQL

- [ ] [MemoryService.recall](../../../agent-service/app/core/memory.py) 只把向量返回的 ID 和排名作为候选。一次批量查询 MySQL，限定用户、项目、有效状态和到期时间。已知当前图版本时过滤版本不符的 FACT，偏好不受图版本影响。
- [ ] 按原排名用数据库正文组装命中。缺失、失效或越权行不注入、不计使用次数。查库失败退回空记忆。记忆关闭或无命中时保持原提示词。
- [ ] 模拟删点失败后向量仍为 active、MySQL 已 stale。验证提示词与 `mark_used` 都没有该 ID。另测跨租户、过期、文本更新、查库失败及偏好无版本。

**范围限制。** 沿用现有 Redis 锁、数据库唯一键和向量写入方式。暂缓锁持有者校验、唯一键冲突专项重试、Outbox、后台补偿与对账。本期不建设独立的版本同步服务。MySQL 校验不能自动补齐缺失向量或发现尚未确认的图版本变化。

## 如何验收

**改造前基线**　2026-12-20，Python 3.12.5。现有八个测试文件共 69 项通过，22 项 MySQL 用例跳过，2 条测试客户端弃用警告。只证明现有受控路径通过。当时未验证新增场景。

**2026-12-21 复验。** 在隔离 MySQL 8.0.43 执行 Alembic 迁移至 head 后，服务全套测试 607 项通过，7 项 Java 契约测试跳过，2 条测试客户端依赖弃用警告。随后补充等待期间恢复活动、同批偏好替代与来源归属用例，最终以下七个文件共 104 项通过。两次结果有重叠。模型、Redis 与向量服务使用替身，未做真实模型或 Qdrant 联调。

PowerShell 离线复验如下。验证 InnoDB 时，先将 `AGENT_MYSQL_*` 指向已迁移的独立测试库，再将下方 `AGENT_TEST_MYSQL` 设为 `1`。

```powershell
Push-Location 'D:\ArchMind\ArchMind\agent-service'
$oldMemory = $env:MEMORY_ENABLED
$oldMysql = $env:AGENT_TEST_MYSQL
try {
    $env:MEMORY_ENABLED = 'false'
    $env:AGENT_TEST_MYSQL = '0'
    $cases = @(
        'tests/test_distiller.py', 'tests/test_memory.py', 'tests/test_memory_repo.py',
        'tests/test_persistence.py', 'tests/test_distill_selection.py',
        'tests/test_memory_extraction.py', 'tests/test_memory_merge.py'
    )
    .venv/Scripts/python.exe -B -m pytest -q -p no:cacheprovider @cases --tb=short -rs
} finally {
    $env:MEMORY_ENABLED = $oldMemory
    $env:AGENT_TEST_MYSQL = $oldMysql
    Pop-Location
}
```

**实施后的检查点**

1. 4A、4B 在隔离 MySQL 运行分叉、限额、事务失败和重复提交用例。用 `asyncio.Event` 控制模型停在返回前，先完成回滚再放行。检查新写记忆数和旧分支新增消费标记都为 0。另测 head 不变但流水已消费时拒绝重复提交。反转顺序，让蒸馏先提交，回滚后显式与自动记忆都仍有效。
2. 4C 在同一数据集分别走普通、SSE、正常和模板路径。写入成功的每条记忆都能按用户、项目、会话、轮号找到唯一问答，技术主体属于来源轮证据，偏好可以在无工具调用时保存。提交失败时成功确认数为 0。
3. 4D 用受控候选和隔离 Qdrant 分别验证失效残留与跨租户隔离。核对最终提示词和使用计数。已有 [记忆评测脚本](../../../agent-service/scripts/eval/run_memory_eval.py) 用于检查召回回归，不能替代提取验收。
4. 启用前另取带人工标注的多轮样本，核对事实文本、来源轮、漏提与冲突。统计每批模型调用数、写入成功数和失败原因。真实质量和成本以样本结果为准。回退时先关闭记忆开关，保留已写数据，不回滚已提交问答。
