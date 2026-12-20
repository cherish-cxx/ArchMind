# ArchMind 阶段四 · 记忆提取

2026-12-20 · 设计与验收计划，尚未实施。对应[地基改造指南第四节](../../../agent-service/2026-12-14-foundation-architecture-directions.md#memory-write)。下文的代码链接直接指向仓库文件。

**用户已确认的回滚规则**　显式保存和后台提取的记忆，只要在回滚前已经写入，都继续保留，仍可供同一用户在同一项目中跨会话使用。回滚只改变后续提取可以读取的轮次。切换分支不删记忆、不隐藏记忆、不重置已消费标记。图版本变化、到期、容量淘汰仍独立生效。

**首个交付目标**　让后台和历史页看到同一条对话分支，然后只从其中未处理的问答提取。先交付 4A 的查询与测试，再接 4B 的事务校验。两批一起验收，才能证明提取过程中发生回滚也安全。

| 顺序 | 要回答的工程问题 | 完成标志 |
| --- | --- | --- |
| [4A 选轮](#a) | 现在可以读哪些轮？ | 先沿快照父链选轮，再分页。旧分支既不占名额，也不丢资格 |
| [4B 来源与提交](#b) | 结论由哪一轮支持？写到一半失败怎么办？ | 逐条绑定轮次、版本、证据。记忆与消费标记一起提交 |
| [4C 显式记忆](#c) | 什么时候能告诉用户“已记住”？ | 真实轮号、记忆行、回答和历史相符。提交失败没有成功确认 |
| [4D 版本与索引](#d) | 图变了、向量库挂了，旧结论还能进提示词吗？ | 旧事实被拦截，写点和删点可补偿，重复或乱序执行不破坏新数据 |

除回滚规则外，以下为建议方案。沿用现有 Python、SQLAlchemy、MySQL、Redis、Qdrant 和独立蒸馏调用。保留 `MEMORY_ENABLED` 总开关、无锚点召回规则和现有引用白名单。第五阶段再优化主体检索与排序。第三阶段的真实模型对照可独立进行。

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

从 [ConversationRepo](../../../agent-service/app/store/conversation_repo.py) 读 `_active_turn_nos → load_turns → idle_conversations_for_distill → load_undistilled_turns`。回滚没有修改旧流水的 `status`。因此 `ACTIVE` 只能说明流水状态，判断分支要沿 `parent_turn_no` 回溯。

**第一条失败测试**　[test_persistence.py](../../../agent-service/tests/test_persistence.py) 的 `test_load_turns_follows_head_lineage` 已经构造了这两次 fork。复用它的准备步骤，在第 5 轮已提交、第二次回滚之前加以下断言即可定位问题。这里给出拟加的测试片段，尚未修改测试文件。

```python
batch = await repo.load_undistilled_turns(_USER_ID, _PROJECT_ID, cid, limit=2)
assert [t.turn_no for t in batch] == [1, 5]
await repo.mark_turns_distilled([t.id for t in batch])
assert await repo.load_undistilled_turns(_USER_ID, _PROJECT_ID, cid) == []
```

- [ ] 第二次回滚生成 6 后断言只读 2、3。再查询原始流水，确认两次 fork 都没有插入问答，切换分支没有修改 2、3 的消费标记。
- [ ] 提取可共享的祖先回溯逻辑，传入现有数据库会话，按用户、项目、会话限定快照和流水。无快照的迁移前会话保留历史兼容路径。有快照但父链断裂或成环时，后台跳过并计数，禁止扩大至全量历史。
- [ ] 取材顺序为当前链 → 有问答流水 → `ACTIVE` 且 `memory_distilled_at IS NULL` → 排除纯导航 `NAVIGATE` → 轮号升序 → 上限。保留澄清和降级上下文，是否能产出事实由 4B 决定。检查 `load_recent_messages` 的坏快照回退也按当前链取最近窗口，防止通过历史重建绕过筛选。
- [ ] 后台先按数据库时间筛空闲候选，按稳定顺序分批检查祖先链，合格后才计入会话上限。可按 `(updated_at, id)` 翻页，批量读取父指针，满额或候选耗尽时停止。保留 30 分钟空闲、7 天扫描保护、最多 10 个会话和每批 30 轮的默认值。建议把最后活动时间改用会话更新时间，覆盖 fork。7 天保护仍检查当前线最新待处理问答，避免刚回滚就批量处理很久以前的内容。
- [ ] 保留默认不足 2 轮时不调用模型的行为。要标记“已跳过”也须通过 4B 的复核。旧分支、非 ACTIVE 流水和纯导航均不计入阈值。会话只剩旧分支待处理时，第二次扫描应没有该会话。同步更新 `test_idle_scan_query_works_on_real_mysql`，模拟空闲时同时调整会话和流水的时间。

**容易漏的测试**　让前 10 个空闲会话都只剩旧分支未处理，第 11 个有两轮合格问答。需要在本次扫描选到第 11 个。只在 `_distill_session` 里过滤一次，虽然能让错误输入消失，却会使后面的会话一直排不上。

<a id="b"></a>

## 4B · 每条草稿绑定一轮，整批短事务提交

修改 [distiller.py](../../../agent-service/app/core/distiller.py) 的提示词、解析器与 `_distill_session`，配合 [memory_repo.py](../../../agent-service/app/store/memory_repo.py) 和会话仓库。继续一次给模型多轮上下文，要求它给每条草稿选一轮能独立支持结论的问答。首版不做多轮证据拼接。

```json
{"memories":[{"type":"FACT","text":"回调入口是 PayNotifyController","sourceTurnNo":1,"subjectUids":["com.x.PayNotifyController"],"confidence":0.9}]}
```

- [ ] 构造 `turn_no → (本轮展示的证据, graph_rev, outcome)` 映射。轮号必须是本批真实整数，排除布尔、缺失、fork 和批外轮号。用户、项目、会话、版本均由后端填写。每轮最多展示 30 个 UID，只允许从本轮实际展示且存在于 `evidence_json` 的 UID 取材。混入一个外轮 UID 就拒绝整条，禁止过滤后把原句照写。
- [ ] 建议把 `FACT` 收紧为有主体、有正版本、来源结果为 `OK`。未决问题 `OPEN_QUESTION` 可以没有主体，仍须给来源轮。有主体时同样校验。保留每批最多 3 条、每条最多 120 字。同步调整 [test_distiller.py](../../../agent-service/tests/test_distiller.py) 里允许空主体 FACT 的样例。主体校验只能证明实体出现过，文本是否符合源码仍需抽样复核。
- [ ] 合法空数组可结算。模型异常、坏 JSON 或非空但全部违规不标消费，记录原因并限制连续失败的重试频率。部分草稿违规时单独记拒绝原因，合法部分按一批提交。拒绝和数据库写失败要分开计数。
- [ ] 模型调用前读出 `head_turn_no` 和本批流水 ID，调用期间释放数据库事务。返回后在一个新事务里锁住对应会话行，与 `_persist_round` 共用锁顺序。复核归属、head、来源集合及未消费标记。head 变化即放弃本批，下次按新分支重选。这样多一次普通追问也可能浪费一次推理，换来简单清晰的并发规则。
- [ ] 抽出接收同一个 SQLAlchemy session 的记忆 upsert 和按 ID 标记方法。复核、写全部有效记忆、登记索引待办、标记本批消费必须一起提交。校验标记行数，任一写失败则全部回滚。不能循环调用各自开事务的 `MemoryService.remember`。用两条均能通过新校验的草稿做第二条写失败测试，避免在解析时就丢了第二条。
- [ ] 事务提交后沿用现有向量化、写点和容量清理。让索引操作返回明确的成功或失败，成功才确认对应待办，失败保留待办。4B 同步加待办表，4D 补上后台重试和对账。
- [ ] Redis 锁继续减少重复调用，释放时使用持有者令牌比较并删除。锁过期后第二个 worker 同时返回，数据库复核仍只允许一个提交。测试模型等待期间发生 rollback、第二条写失败、批次重复提交和空列表。

**同文合并规则**　沿用 `(user_id, project_id, scope, type, text_hash)` 唯一键。旧版本不能覆盖新版本。同版优先显式来源，受保护的行冲突时保持原样并记录原因。接受替换时把主体、来源会话与轮号、版本、信任和置信度一起更新。新版自动结论不得沿用旧版的显式确认。相同主体的“会扣库存”和“不会扣库存”保留两条，不引入自动语义合并。

<a id="c"></a>

## 4C · “已记住”以问答提交成功为准

当前 [agent_loop.py](../../../agent-service/app/core/agent_loop.py) 的正常回答和模板回答都会先调用 [remember_explicit](../../../agent-service/app/core/turn_support.py)，再由 [两个问答入口](../../../agent-service/app/api/agent.py) 调 `commit_turn`。两个请求从第 3 轮同时开始，都能猜出 4，数据库实际可能发出 4 和 5。应把来源绑定放在发号之后。

**建议选择同一 MySQL 事务内保存。** 先提交问答、再单独写记忆改动较小，但中间崩溃会丢失请求，并且历史里没有最终确认。现有 [app/main.py](../../../agent-service/app/main.py) 已让两个仓库共用 Database，可以复用 4B 的事务内 upsert。两个仓库仍须显式传递同一个 session。

1. [ ] `explicit_draft` 继续负责触发词、正文和主体选择。正常及模板路径只生成待保存草稿，暂存于 [TurnArtifacts](../../../agent-service/app/models/context.py)，不猜轮号、不执行外部写入、不追加确认。没有证据或匹配主体时不写。模板降级时只接受用户明确给出的正文，不从降级模板自动生成事实。
2. [ ] `_persist_round` 锁会话并发号后，以真实轮号和本轮实际落库的证据、版本验证草稿。建议用数据库保存点隔离可恢复的记忆写入错误。记忆与索引待办成功后，在准备持久化的副本上追加确认，**再构建** `answer_message`、`transcript_json` 和快照。现有 `build_turn_payload` 在发号前执行，需调整顺序。文案由 core 生成，store 只处理模型和事务。
3. [ ] 外层提交成功后才把最终文本同步给返回体和 Redis。普通与 SSE 共用一次结算，SSE 只发一帧最终回答。保存点内可恢复的错误只取消记忆，正常保存问答。连接失效、死锁导致整个事务失败时，保留无确认的原回答并置 `persistFailed`。提交结果未知时不宣称成功，不自动重放整轮。
4. [ ] “已记住”表示 MySQL 已保存。索引稍后可用，延迟不撤销确认。Redis 回填失败也不撤销提交。提交前取消不留半轮，提交后断连不补写第二份。记忆关闭、无触发或写入动作被忽略时不显示成功。

**验收位置**　将 [test_agent_loop.py](../../../agent-service/tests/test_agent_loop.py) 中 `test_explicit_remember_is_written_before_answer` 改为断言只产生草稿。把成功确认移到 [test_turn_endpoints.py](../../../agent-service/tests/test_turn_endpoints.py)、[test_ask_stream.py](../../../agent-service/tests/test_ask_stream.py) 和真实仓库测试。对照响应、流水、重载快照与记忆来源。再让两个请求共用旧上下文，分别检查实际轮号。并发提问时是否拒绝基于旧上下文生成的回答属于会话并发策略，本阶段只保证记忆归属。

<a id="d"></a>

## 4D · 版本失效与索引补偿

**先拦截错误召回，再开启自动失效。** [MemoryService.recall](../../../agent-service/app/core/memory.py) 目前从向量 payload 直接构造命中。只要删点失败，就可能继续使用旧信息。

| 工作 | 建议做法 | 故障验收 |
| --- | --- | --- |
| 召回校验 | 按候选 ID 一次批量查 MySQL，验证用户、项目、状态、有效期和 FACT 版本。按原顺序用数据库正文组装命中，仅对保留项 `mark_used`。查库失败退回空记忆 | 向量仍标 active，但数据库已 stale、expired、缺行或归属不同。提示词和使用次数均不变 |
| 确认版本 | 用现有 [JavaClient.describe_status](../../../agent-service/app/tools/java_client.py) 读取项目状态。以索引触发作为检查时机，并在后台按有活跃记忆的项目限量补扫。核对项目一致、分析完成、版本为正。不要直接采用 `POST /internal/index` 的请求值或两个索引任务的完成顺序 | 分析未完成、版本为 0、重复触发、事件丢失或逆序到达。不能错误失效新版 |
| 更新版本 | 建议按项目持久化已确认版本，单调推进。写入与失效共享版本判断。只将低于确认版本的 active FACT 置 stale 并登记删点。更新带上项目、状态和版本条件。未决问题不跟随图版本失效 | 先确认 8，再收到 7。旧 rev=3 积压草稿不能插入或复活，8 仍可用。9 的新事实不被 8 的任务删除 |
| 索引补偿 | 复用 [point_id](../../../agent-service/app/tools/memory_store.py) 和同一个后台扫描循环。按记忆 ID 读取最新状态，active 写点，失效或淘汰删点。失败退避重试，达到上限保留待排查记录，禁止重新调用蒸馏模型 | 写点超时后重启，恢复后只有一个点。删点失败不泄漏。旧删点与新版复活交错时，最终点与 MySQL 一致 |

**为什么要核实版本**　[图写入实现](../../../ArchMind/src/main/java/com/example/archmind/dao/neo4j/CodeGraphNeo4jWriter.java) 把重建与版本递增放在同一事务，[版本读取实现](../../../ArchMind/src/main/java/com/example/archmind/service/impl/GraphRevServiceImpl.java) 在读取失败时也会返回 0。首次启用先为已有项目确认版本。尚未确认或确认已超出约定的新鲜度时，暂不注入 FACT，保留可用的未决问题。后台检查存在延迟，验收时分别记录图生效到确认、确认到清理完成的时间。

**最小迁移建议**　4B 随 [ORM](../../../agent-service/app/store/orm.py) 增加索引待办表，按 `memory_id` 唯一，记录变更序号、尝试次数和下次执行时间。4C 共用。4D 再增加项目版本记录。同步编写 [Alembic 迁移](../../../agent-service/alembic/versions)，先在隔离库验证。具体约束如下。

- 任何影响向量的变更与待办同事务写入。后台按变更序号条件确认完成。执行中版本变化时保留新任务并重新对账。批量淘汰、到期也走同一路径。项目删除要清理版本记录与遗留向量，未完成的旧任务不能重新创建已删数据。
- 已有行分批核验，避免全库一次性重新向量化。历史来源无法验证时记录数量，保留原始行，禁止用最后一轮补造来源。跨用户、跨项目同文分别处理。回滚本身不触发索引删除。
- 若执行端崩溃导致旧请求迟到，依靠定期对账修复差异。对照 MySQL 的状态校验始终保留。记录不含正文的拒绝原因、分支变化次数、批次回滚数、待办积压和最老待办年龄。

## 如何验收

**本次基线**　2026-12-20，Python 3.12.5。现有八个测试文件共 69 项通过，22 项 MySQL 用例跳过，2 条测试客户端弃用警告。只证明现有受控路径通过。新场景尚未写成回归测试，真实 MySQL 的锁、保存点、扫描 SQL 和真实向量服务均待实施后验证。

在 PowerShell 运行同一组测试。环境变量只在此段临时修改。

```powershell
Push-Location 'D:\ArchMind\ArchMind\agent-service'
$oldMemory = $env:MEMORY_ENABLED
$oldMysql = $env:AGENT_TEST_MYSQL
try {
    $env:MEMORY_ENABLED = 'false'
    $env:AGENT_TEST_MYSQL = '0'
    $cases = @(
        'tests/test_distiller.py', 'tests/test_memory.py', 'tests/test_memory_repo.py',
        'tests/test_persistence.py', 'tests/test_agent_loop.py',
        'tests/test_turn_endpoints.py', 'tests/test_ask_stream.py', 'tests/test_conversations.py'
    )
    .venv/Scripts/python.exe -B -m pytest -q -p no:cacheprovider @cases --tb=short -rs
} finally {
    $env:MEMORY_ENABLED = $oldMemory
    $env:AGENT_TEST_MYSQL = $oldMysql
    Pop-Location
}
```

**实施后的检查点**

1. 4A、4B 在隔离 MySQL 运行分叉、限额、事务失败和双 worker 用例。用 `asyncio.Event` 控制模型停在返回前，先完成回滚再放行。检查新写记忆数和旧分支新增消费标记都为 0。反转顺序，让蒸馏先提交，回滚后显式与自动记忆都仍有效。
2. 4C 在同一数据集分别走普通、SSE、正常和模板路径。写入成功的每条记忆都能按用户、项目、会话、轮号找到唯一问答，主体属于那一轮证据。提交失败时成功确认数为 0。
3. 4D 在隔离 Qdrant 验证断网、恢复、任务重放与跨租户隔离。先观察失败期间无旧事实进入提示词，再核对恢复后的实际点、数据库和待办数。已有 [记忆评测脚本](../../../agent-service/scripts/eval/run_memory_eval.py) 用于检查召回回归，不能替代提取验收。
4. 启用前另取带人工标注的多轮样本，核对事实文本、来源轮、漏提与冲突。统计每批模型调用数、写入成功数和失败原因。真实质量和成本以样本结果为准。回退时先关闭记忆开关，保留数据和待办，不回滚已提交问答。
