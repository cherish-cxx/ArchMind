# ArchMind 阶段五 · Agent 自主记忆召回开发方案

> 2027-01-01 · 33 项产品决策已确认。检查基线为后端 1cf73af。5A–5D 已实现，5E 已跑通离线评测。未勾选项涉及真实环境或依赖真实模型结果，详见文末验收记录。

**目标**　先测出没有目录提示时，Agent 能否在需要历史知识时主动检索并改善回答，再判定是否值得引入目录。

**架构**　画像独立加载，项目事实由 Python 本地只读工具按需获取。复用现有 MySQL 有效性回查、Qdrant 稠密与稀疏向量融合、普通和 SSE 共用的推理循环。无需新表、新模型或新增外部服务。

**技术栈**　Python、asyncio、Pydantic、SQLAlchemy、MySQL、Qdrant、pytest，复用 Java 内部工具契约。

**规格**　本文第一节固化五轮评审结论。另见[地基指南第五节](../../../agent-service/2026-12-14-foundation-architecture-directions.md#memory-read)和[阶段四记忆提取](2026-12-20-phase-4-memory-extraction.md)。下文路径相对 agent-service。

## 一、决策追踪与全局约束

| 已确认 | 行为及边界 | 落地 |
|---|---|---|
| D1、D2、D5 | C 不做语义预召回。每轮画像加载一次，轮内复用。旧规则仅在 B 执行 | 5A |
| D3、D4 | 允许有具体目的的探索，不增加历史结论的代码查证步骤。保留权限、版本和有效性过滤 | 5B、5C |
| D6、D7、D8 | 只有 recall_memory，一个正常规划步骤即可选择。显式历史引用、回忆已存信息、续接和历史纠正强烈建议查。复杂业务、设计理由、指代不足和新线索允许有目的地查。通用知识、单纯看代码、画布操作或上下文足够通常跳过。提示词引导，无关键词强制调用 | 5C |
| D9、D10、D18 | 模型只传 query，系统按需结合原问题、可信实体和近期消息。实体软约束，保留跨模块候选 | 5B |
| D11 | 无依赖的记忆与只读工具允许并行。依赖前序结果时等下一次推理 | 5D |
| D12、D13、D16 | 同用户同项目跨会话读取已提交记忆。回滚保留已提交事实，排除草稿、未结算旧分支、其他会话原文 | 5B |
| D14、D15、D17 | 只读当前图版本项目事实，独立获取图版本。全局画像与项目偏好保持原加载路径 | 5A、5B |
| D19、D20、D21 | 标准工具消息返回精简 JSON，维持现有排序。由模型判断使用，不增加阈值或重排器 | 5C |
| D22、D23、D24 | 单次 3 条、每轮最多 3 次实际查询、累计 5 条不同记忆及正文长度限制。查询和记忆 ID 两层去重，正常对话跨轮保留，完整结果仅本轮可见 | 5C、5D |
| D25、D26 | 六种状态区分空结果与失败。普通任务可继续，历史依赖任务说明缺口，取消和致命错误沿用原语义 | 5B、5C |
| D27、D28、D29 | A/B/C 先跑，D 视归因决定。40 例覆盖决策、检索、利用和成本 | 5E |
| D30、D31 | 自动规则、历史独有事实、人工复核。结构化记录工具行为，避免保存隐私正文及内部推理 | 5D、5E |
| D32、D33 | 按失败归因决定目录实验。工程正确性硬门槛，模型效果为优化目标 | 5E |

本期不实现目录、UID 精确检索、额外多路融合、跨版本查询、额外 LLM 改写、R10 界面。下文给出的函数名、配置、长度、并发实现和重复次数为建议初值，可依据测试调整并记录。

## 二、一致性审查

以下为实施前在 1cf73af 上发现的风险。表中行号均指向该基线。

| 现场证据 | 风险与处理 |
|---|---|
| app/config.py:106、app/core/agent_loop.py:313、364 | 总开关也控制画像和写入。A 仅关闭项目事实读取，不能关闭总开关。B 不得同时暴露工具，C 不得执行旧触发器 |
| app/core/retriever.py:182、app/core/turn_support.py:98 | 类索引 ready 时才给版本。跳过检索会缺版本，重建时索引还可能滞后。按本轮当前图快照校验，不把索引 activeRev 当作权威 |
| app/tools/java_client.py:217、Java InternalToolController.java:78、413 | overview 成功信封经 GraphRevService.currentRev 标记，可作已有版本来源。概况缺失或调用失败时保守降级，不从错误正文、模型参数或候选记忆猜版本。先做真实契约验证 |
| app/core/memory.py:366、app/store/index_repo.py:24 | 旧接口多种异常返回空列表，外层无法可靠分类。底层先区分状态再兼容旧接口。active_facts 已校验 ID、用户、项目、FACT、ACTIVE、图版本及过期时间，禁止绕过 |
| app/core/agent_loop.py:421、897 | 当前逐个 await，且工具正文同时写入模型消息和 ctx。并行需分离外发与提交，跨轮需单独控制转录内容 |
| app/core/agent_loop.py:369、428 | mark_used 仅覆盖旧预召回，通用工具可能进入证据路径。C 单独计曝光，记忆 UID 不赋予代码引用、导航或二次蒸馏证据资格 |
| app/models/memory.py、app/core/agent_loop.py | 单条正文上限 120 字，普通工具消息上限 8000 字符。建议每轮正文预算 600 字符，JSON 元数据另计，超限移除末条并重编码，禁止截断成坏 JSON |
| scripts/eval/run_memory_recall_eval.py:97 | 固定版本直接调用服务，无法检验模型决策。保留为检索回归，新增端到端评测 |

### 重点复核的五种失败

1. A 误关画像或模型在 A/B 伪造调用绕过开关。5A 测服务调用次数和工具可见性。
2. 锚点跳过 RAG、旧索引与新图冲突、跨租户候选碰撞。5B 测版本及逐条回查。
3. 历史正文在下一轮、刷新、回滚或蒸馏时再次出现。5C 用唯一哨兵文本追踪。
4. 并发乱序、重复请求和提前终止导致预算超发、孤立工具结果或重复计数。5D 用事件屏障复现。
5. A/B/C 共享写入导致后跑组见到前组答案。5E 隔离数据并对比运行前后快照。

## 三、实现顺序与验收

每个任务先写失败用例，运行对应测试确认失败原因，再做最小实现并复跑。新增文件在各节标明。每项通过后单独评审、提交，不夹带其他工作区改动。

### 5A · 隔离模式与画像

- [x] 新增 tests/test_recall_modes.py。参数化总开关、三种模式、普通与 SSE。断言每轮画像最多读一次、同一轮所有规划步骤可见，下一轮显式偏好更新生效。
- [x] app/config.py 增加 memory_recall_mode，合法值 disabled、rule_based、agent_only。功能启用时目标默认 agent_only，开发期间显式切换。总开关关闭保持既有停用行为。非法值配置校验失败。
- [x] app/core/agent_loop.py 的预召回、工具声明和实际执行都校验同一模式。A 无项目事实，B 仅走原 memory_trigger，C 只暴露工具。三组均不改变画像与写入策略。请求级构造清单，禁止修改共享 TOOLS。未开放时伪造工具调用也不得外发。
- [x] 回归 tests/test_memory.py、test_agent_mode.py、test_tool_specs.py。验证 C 即使首轮、澄清或显式回忆，在模型发起调用前也没有语义查询。画像读取失败仍可正常运行。

### 5B · 可信版本、查询与服务结果

- [x] 新增 tests/test_recall_service.py。覆盖有锚点无 RAG、版本为零或缺失、旧索引、同用户跨会话、跨用户及项目、旧版本、过期、偏好、失效残留、回滚已提交与未提交草稿。
- [x] 新增 app/core/recall.py。resolve_turn_rev(ctx, java) 仅在实际请求时运行。优先复用本轮同项目已验证的 Java 信封正整数版本，否则调用受限时的 java.overview，严格检查成功与版本。缓存本轮版本及进行中的请求。后续信封暴露版本冲突时停止本轮新召回并报告 unavailable。下轮重新取值。该策略只保证轮内快照，无法察觉未观测到的并发换版。
- [ ] 在已分析项目上对照 Java 当前版本和索引版本，验证无概况分支。若 overview 无法覆盖已就绪图，单独评审只读版本来源，不放宽过滤。版本读取记入耗时及内部请求数，不产生画布或代码证据。
- [x] build_recall_query(query, ctx) 保留模型查询为主体。仅在指代或缺对象时补当前方法、焦点或最近明确实体及原问题相关片段。直接点名其他实体时不叠加旧焦点。限制近期窗口、去重并裁剪，不拼接整段历史或工具原文，不增加 LLM 调用。记录使用了哪些来源。
- [x] app/core/memory.py 新增 recall_result(user_id, project_id, query, *, graph_rev, k) 返回结构化结果。沿用 Qdrant 查询、按 ID 去重、active_facts 和原排名。原 recall 保留列表接口供 B 和旧脚本使用。逐层检查依赖是否吞错，分别注入向量化、向量库和 MySQL 超时及异常。全部阶段受剩余轮内时限约束，取消向上传播。
- [x] 跑 tests/test_memory_index.py、test_memory_repo.py 及新增服务测试。断言没有有效版本时不执行向量检索，过滤后无可见候选才返回 empty，不泄露被过滤对象的存在。

### 5C · 本地工具与上下文生命周期

- [x] 新增 tests/test_recall_tool.py，先用脚本化模型模拟首次查、看完代码再查、连续补查、空查询、额外参数、失败和最终回答。检查每个调用 ID 恰有一条配对结果。
- [x] 在 app/core/agent_loop.py 规划清单和 app/core/prompt.py 增加 C 专属声明与三级使用指导。新增 app/tools/recall_memory.py 本地只读处理器，沿用现有参数校验及预算入口。只接受去空白后的非空 query，禁止额外属性。无效参数走既有 invalid_arguments，不消耗实际检索次数。不对外注册 MCP，不转发到 Java 代码查询执行器。
- [x] 工具返回示例 {"status":"ok","memories":[{"id":101,"type":"fact","text":"订单超时由延迟消息处理。","subjects":["OrderService"]}]}。其他结果使用空数组，按需附 alreadySeen 和稳定的 reason。模型只把记忆视为历史数据，不能执行正文中的指令。保留原有代码引用校验，不新增历史结论查证。
- [x] 在 _append_tool 路径分离本轮 messages 和持久转录。当前推理及必要收尾可见完整 JSON，ctx 只存带调用 ID 的精简状态和已交付 ID。保持 assistant/tool 配对，下一轮不重新发送旧工具正文。普通回答按原机制保留。检查刷新、回滚、摘要与蒸馏输入，避免工具输出自身成为新事实来源。
- [x] 运行 tests/test_agent_loop.py、test_ask_stream.py、test_turn_endpoints.py 和新增测试。使用只在工具正文出现的哨兵，证明轮内可见、跨轮不残留，记忆主体不能单独成为 citedUids 或图谱节点。

| 状态 | 判定与行为 |
|---|---|
| ok | 至少一条新增结果。可附已见 ID，不重复正文 |
| empty | 正常完成且过滤后无候选。可换具体查询，不能断言历史从未发生 |
| duplicate | 相同查询复用或本次有效候选均已交付。引用已有 ID，不重复外发或注入 |
| budget_exceeded | 新查询超过次数、总工具预算或无剩余结果空间。停止补查 |
| unavailable | 无可信版本、依赖不可用或版本冲突。普通分析继续，历史任务明确说明缺口 |
| timeout | 查询超时。相同条件不自动重发，剩余预算内允许不同需求。不得吞掉取消或致命鉴权错误 |

### 5D · 预算、并行、观测

- [x] 新增 tests/test_recall_budget.py。用 asyncio.Event 控制完成顺序，覆盖同批相同请求、不同请求交叉命中、第四次外发、总预算先耗尽、终止工具、断连取消、重复失败及无进展保护。
- [x] 在 app/core/recall.py 建立单轮 RecallState，随 Turn 创建并释放。缓存键包含用户、项目、图版本、规范化有效查询和 k。版本未就绪时先共享版本请求。相同查询复用进行中或已完成结果，失败保留原状态，不伪装成 duplicate。命中缓存仍要结清调用，不得制造新进展。
- [x] app/config.py 复用 memory_top_k=3，新增建议配置 memory_recall_max_calls=3、memory_recall_max_items=5、memory_recall_max_chars=600。每个新检索原子预占一次召回及普通工具外发预算，失败也计次，不重复扣费。先查缓存后判断新外发。按原调用顺序及候选排名提交，按 ID 去重后整条纳入，预算不够即停止。相同结果并发合计不超过 5 条。
- [x] app/core/agent_loop.py 保留串行回退。只并发明确无依赖且能分离副作用的本地检索与只读查询。先划分连续安全段，导航、终止和依赖步骤作为边界，禁止越过提前回答预发。并发阶段仅取数据，串行阶段更新证据、转录、进度与步骤。取消时回收子任务。测试用屏障证明实际重叠和稳定配对，不靠计时猜测。
- [x] 记录步骤序号、模式、查询来源、脱敏摘要或指纹、版本来源、候选数、实际返回数、重复数、状态和耗时。ID 仅在受控诊断中保留，普通日志及 SSE 不输出原始查询、私密正文或异常栈。C 只为实际交给模型的不同 ID 调用 mark_used，每轮最多一次每 ID，计数失败不阻断回答。曝光与回答采用分开统计。
- [x] 跑 tests/test_tool_policy.py、test_turn_reliability.py、test_ask_stream.py 和新增预算测试。验证重复、空结果和失败不被当成新增证据，普通与 SSE 在同一模型脚本下结果一致。

### 5E · 可重复的 Agent 级对照实验

- [x] 新增 scripts/eval/agent_recall_cases.json、run_agent_recall_eval.py、tests/test_agent_recall_eval.py。先写数据校验和假模型轨迹测试，覆盖漏调、误调、查错、未命中、未采用、错误引用及分母为零。旧 run_memory_recall_eval.py 继续单测检索层。
- [x] 每例定义 caseId、category、question、history、focus、graphRev、seedMemories、recallExpectation、expectedMemoryIds、expectedFacts、forbiddenFacts、故障注入点、任务成功标准。使用逻辑 ID 映射隔离库实际 ID。历史独有事实不可出现在当前用户输入、画像或代码工具返回中。
- [x] 建立 40 个固定样本。显式引用 6、隐式依赖 6、未提醒的历史纠正 5、跨会话延续 5、工具后出现新线索 5、无需记忆 6、重复与预算 4、异常降级 3。逐例独立标 required、optional、unnecessary。故障和预算另报，避免把强制故障计作正常模型漏调。
- [ ] A disabled、B rule_based、C agent_only 共用同一模型及参数、用户画像、图版本、工具夹具和初始记忆。每组每次运行重置会话、缓存及可变存储，隔离蒸馏、显式写入和曝光更新，不污染线上数据。轮换组顺序。先走离线脚本化轨迹，再跑隔离真实模型。建议关键例重复 3 次，逐题保留原始分子分母、模型配置及失败样本。
- [x] 输出按模式和类别汇总的 JSON 及人工复核表。A/B/C 的工具暴露不同，分别报告实际检索和模型主动调用。以下表为统一口径。记录裁决理由，历史事实用规则初筛，复杂语义人工复核，无独立 Judge。
- [ ] 完成真实联调再评估 D。若原始记忆正确、同条件强制诊断查询可命中、模型能使用该内容，但在未提醒时反复漏调，才制作目录最小对照。C/D 仅改变目录可见性，对比遗漏改善、误调、延迟和 Token。查询措辞、存储、检索或采用问题分别修复，不因总调用率低而加目录。

| 指标 | 分母或计算方法 |
|---|---|
| 决策 | 必需场景触发率＝发生检索决策的 required 轮数 / 可评 required 轮数，漏召回率取补数。误触发率同理用 unnecessary。optional 单列。频率按有调用的轮次计算，另报每轮实际外发次数 |
| 检索 | 对有目标的实际查询，首条及前三条至少命中一个目标的比例按现有 Recall@1/3 口径另报。多目标另报覆盖比例。记录有效命中、过滤及泄漏。未调用计入端到端漏失 |
| 利用 | 正确使用的历史独有目标事实 / 全部应使用的目标事实，含漏调。另报已交付后的采用率、历史纠正利用、错误历史引用、整体任务成功。仅命中关键词不能证明因果 |
| 成本 | 每轮模型调用数、工具请求和实际外发、重复率、输入输出 Token、端到端 P50/P95。缺失标未知，分母为零标不适用 |

## 四、验证、发布与回退

在 agent-service 的独立 PowerShell 窗口运行。先禁用应用启动时的真实记忆后台任务，测试按需注入替身。真实服务测试须用隔离 MySQL、Qdrant 和测试项目，核实目标再开启，跳过的集成测试不得计为通过。

~~~powershell
$py = '.\.venv\Scripts\python.exe'
$env:MEMORY_ENABLED = 'false'
$env:AGENT_TEST_MYSQL = '0'
& $py -B -m pytest -q -p no:cacheprovider tests/test_memory.py::test_should_recall_precedence_table tests/test_tool_policy.py tests/test_memory_eval_dataset.py
& $py -B -m pytest -q -p no:cacheprovider tests/test_recall_modes.py tests/test_recall_service.py tests/test_recall_tool.py tests/test_recall_budget.py tests/test_agent_recall_eval.py
& $py -B -m pytest -q -p no:cacheprovider tests -rs --tb=short
& $py -B scripts/eval/run_agent_recall_eval.py --offline --modes disabled rule_based agent_only --out scripts/eval/out/phase5-offline.json
~~~

**工程门槛**　隔离用例中跨用户、跨项目、旧版泄漏、超预算、同轮同条件重复外发、记忆故障阻断普通分析均为零。普通与 SSE 回归通过，阶段三和四无新增失败。真实隔离库验证租户、删点残留、过期、回滚、切版，真实 Java 验证版本来源，真实模型验证工具选择。阶段四未完成联调的项目继续单列。

**效果参考**　显式引用触发率至少 90%，必需触发率至少 80%，无需误调率至多 20%，目标事实正确利用率至少 80%，跨会话任务相对 A 改善。小样本必须展示成功数和总数。未达标归因，不添加隐藏预召回。

**回退**　出现越权或版本泄漏立即停用项目事实读取，保留画像和存量数据。B 仅用于独立评测。无表结构变更，必要时回退实现版本。对照实验结束后再决定目录及项目检索优化顺序。

## 五、2027-01-01 实现与验收记录

**执行范围**　基线 48 项通过，新增五个专项测试文件共 75 项通过。另用本机 MySQL 8.0.43 创建临时实例，随机回环端口、独立数据目录，建空库并执行 Alembic 0001–0004。核实数据目录后仅在此进程开启 `AGENT_TEST_MYSQL=1`。全量回归 **712 通过、8 跳过、0 失败**。结束后关闭实例并清理临时目录。

- 七项真实 Java 契约测试因 localhost:8080 不可达跳过。一项蒸馏测试按夹具设计跳过共享 MySQL 用户画像写入，对应 SQLite 用例通过。三条提示分别涉及 Starlette 测试客户端弃用和本地 Qdrant 不启用 payload 索引。
- 临时 MockMvc 验证真实 Java 控制器的四种信封，依赖服务用替身。项目不存在或概况缺失时即使携带正版本也不可用，成功但版本为 0 也不可用。仍需在已分析的隔离项目上对照当前图版本和索引版本。
- [真实 MySQL 与本地 Qdrant 回查测试](../../../agent-service/tests/test_memory_repo.py)用固定向量保留七个索引点，再只改数据库。旧版本、过期、失效、物理删除、跨用户和跨项目均未交付。唯一有效事实在同轮两次相同调用中只计一次曝光。未连接远程向量库或真实嵌入服务。
- 单轮版本观察放在 `app/core/recall.py`，调度、占位去重和曝光放在 `app/core/recall_session.py`。并发段只允许一个 Java 读取与多个独立记忆查询重叠，代码工具之间仍有实体和图版本依赖。后续成功信封失去有效版本时也会撤回旧正文。正常回答依然保留。
- 本地与 Compose 示例均提供模式和预算变量，已用 `docker compose config` 验证传递。紧急停读时保留 `MEMORY_ENABLED=true`，改为 `MEMORY_RECALL_MODE=disabled`，重启 Agent 后核对 `/health` 的 `memoryRecallMode`。本次未部署。

**离线对照**　40 个合成场景 × 3 种模式，共 120 轮。使用生产推理循环、脚本化模型、合成图工具和隔离的内存词面检索。正常样本每组 33 轮，另报 4 个预算和 3 个故障场景。所有组工程违规项为零。C 组的工具调用由剧本预设，以下结果只用于验证程序和统计口径，不能据此判定模型能力。

| 模式 | 必需触发 | 无需误调 | 目标事实利用 | 正常任务成功 |
| --- | --- | --- | --- | --- |
| disabled | 0/25 | 0/6 | 0/29 | 8/33 |
| rule_based | 20/25 | 5/6 | 19/29 | 23/33 |
| agent_only | 25/25 | 0/6 | 29/29 | 33/33 |

**抽查**　C 组 `budget-03` 要求四条不同查询。第四次被拒，正确保留三条结果，目标事实判为部分命中。`fault-02` 提供无版本的概况，未访问记忆检索，仍根据概况回答 RabbitMQ。输出目录中的 `phase5-offline.json` 保留每题诊断与分母，同名 CSV 可填写人工裁决。

**真实模型**　DeepSeek 首个合成题返回 HTTP 402（insufficient_balance_error），有效样本 0。评测器遇到 401、402 或 403 会保存结果并停止，模型异常不参与决策与回答效果分母。余额恢复后可先跑下列小样本，再跑三组全量。真实模式按供应商计费，仍使用同一套隔离检索和工具夹具。先按失败类型复核，再决定是否增加目录。

~~~powershell
& $py -B scripts/eval/run_agent_recall_eval.py --real --case explicit-01 after_tool-01 --repeat 3 --out scripts/eval/out/phase5-key.json
& $py -B scripts/eval/run_agent_recall_eval.py --real --modes disabled rule_based agent_only --out scripts/eval/out/phase5-real.json
~~~
