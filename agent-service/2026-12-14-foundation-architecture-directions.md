# ArchMind Agent 地基改造指南

> **维护入口 · 2027-01-01**　持久化和[第三节「异常处理与重复调用」](#phase-3)的代码已落地。两项自动行为默认关闭，真实服务对照评测待完成。[第四节「记忆提取」](#memory-write)已完成 4A、4B 的开发与隔离 MySQL 验证，4C–4E 已实现，独立服务联调待完成。[第五节「记忆检索」](#memory-read)已实现自主召回及离线评测，真实 Java 版本对照和模型评测待完成。R10 上下文工程后置。
>
> 本文沿用 [12 月 14 日原稿](../docs/superpowers/plans/2026-12-14-foundation-architecture-directions.md) 的章节编号。后续在这里维护设计取舍、验收证据和进度。[AGENT.md](AGENT.md) 管服务约束，[开发路线图](../记录每日工作/复杂到可探索/开发路线图.md) 管产品历程。未实施章节仍是建议，新增依赖或调整架构约束须先确认。

**开启重试后的验收场景。** 用户问“下单后谁扣库存”，模型调用一次 `call-chain`。第一次请求快速返回 503，第二次取到路径。用户看到一个查图步骤，模型收到一条与原调用 ID 配对的结果，审计能解释两次 HTTP 尝试。模型随后又用等价参数查同一条路径，可以复用结果。若两次都失败，模型能换查法，不能靠换个调用 ID 一直重发。

## 一、范围与进度

| 章节 | 状态 | 交付边界 |
| --- | --- | --- |
| 二、十一　持久化 | 已落地 | 轮末快照、任意已有快照分叉、活跃历史、Redis 落后纠正 |
| [三　异常处理与重复调用](#phase-3) | **代码已落地，待真实环境评测** | 只读工具的失败分类、有限重试、重复调用治理、消息配对、截断与观测 |
| [四　记忆提取](#memory-write) | [4A](#phase-4a)、[4B](#phase-4b) 已实现，4C–4E 已实现，独立服务联调待完成 | 动态选轮，只提取明确偏好和高价值技术结论。保留 P0，另增有限索引重试 |
| [五　记忆检索](#memory-read) | 5A–5D 已实现，5E 离线基线已跑通 | 真实模型试跑遇到 HTTP 402，暂不决定是否增加目录 |
| [六　项目检索](#rag) | 后续 | 在类与能力两路基线上验证查询改写的收益 |
| 七　中断恢复 | 暂缓 | 保留取消语义，轮内恢复随 R10 单独设计 |

这里的“第三阶段”指原稿第三节。总纲占第一节，持久化占第二节。原稿第八节的“批次”不再作为排期依据。R5、R6、R9 已有的记忆、多步问答、SSE 和领域下钻继续复用，工程化工作接续路线图 R9.1。

**不变的边界。** Python 负责问答编排、检索和记忆，Java 提供工具数据。保留 `api → core → tools → models` 的依赖方向，`store` 不反向依赖编排层。查图起点 `known` 和可引用集合分开。引用只取本轮工具证据与经源码、项目类名核验的 UID。检索候选、记忆、错误提示和缓存命中次数均不能扩大白名单。

<a id="persistence"></a>

## 二、持久化基线（已完成）

依据 [12 月 15 日实现计划](../docs/superpowers/plans/2026-12-15-persistence-checkpoint-chain.md)、[完工后记录](../记录每日工作/复杂到可探索/开发过程/12月15日持久化完工后理解.md) 和当前仓库。具体字段与 API 见[第十一节](#snapshot-contract)。

- MySQL 持有轮末状态。`agent_conversation.turn_count` 发号，`agent_context` 追加快照并指向父轮，`agent_turn` 保留问答流水。回滚复制目标快照，另发新号，只增一行 `fork`，旧分支保留。
- `load_turns` 沿最新快照的父链筛选历史。Redis 命中但轮号落后时，`load_or_none` 以 MySQL 为准并回填。MySQL 提交失败会通过 `meta.persistFailed` 反馈。缓存写失败与数据库提交失败含义不同。
- 轮次发号只能区分已提交记录。两次相同的 HTTP 提问仍可能获得两个轮号。第三节只处理**同一轮内的工具调用**，不自动重放 `/ask`、`rollback`、`commit_turn` 或记忆写入。将来若要支持客户端重复提交，需另定请求标识、冲突校验和结果复用规则。

<a id="phase-3"></a>

## 三、异常处理与重复调用（2026-12-20 实现）

**生效范围。** 九个只读数据工具已启用参数归一化、轮内复用、失败抑制、预算约束、调用配对和结果裁剪。自动重发与无进展干预由两个独立开关控制，默认关闭。关闭时仍会记录可用于对照的计数。开关、指标和复验命令见 [3.9](#phase-3-eval)。

| 批次 | 从这里读代码 | 用这些测试核对 |
| --- | --- | --- |
| 3A | [单次 HTTP 与失败分类](app/tools/java_client.py) → [普通与流式问答](app/api/agent.py) → [强制收尾](app/core/agent_loop.py) | [模拟 HTTP](tests/test_java_client_errors.py)、[接口与取消](tests/test_turn_endpoints.py) |
| 3B | [工具声明](app/tools/registry.py) → [准备与派发](app/tools/executor.py) → [轮内执行策略](app/core/tool_policy.py) | [重发、预算和失败抑制](tests/test_tool_policy.py)、[整轮行为与转录](tests/test_turn_reliability.py) |
| 3C | [批次进展](app/core/tool_progress.py) → [渲染与可见源码](app/core/tool_render.py) → [四组评测](scripts/eval/run_ab_eval.py) | [裁剪](tests/test_tool_render.py)、[评测统计](tests/test_ab_eval.py) |

### 3.1 先区分三种重复

| 现象 | 判断依据 | 谁处理 | 模型与用户看到什么 |
| --- | --- | --- | --- |
| 一次工具请求遇到短暂故障 | 同一 `call_id`，同一份已校验实参 | 执行策略决定能否再发一次 | 一条最终工具消息，一个工具步骤 |
| 模型再次索取本轮已有结果 | 新 `call_id`，同一工具与有效参数 | 本轮缓存复用并按新 ID 回填 | 每个 ID 各有回复，复用标记为 `cached`，不重复累计证据 |
| 模型反复得到同一结果且调查无进展 | 多次规划都只产生重复命中或相同失败 | 循环引导换查法，持续无进展时收尾 | 先给可操作提示，再走既有 `answer` 或模板 |

### 3.2 改造前基线与改造后约束

下表用现有 `FakeJava`、`FakeLLM` 直接驱动 [run_agent_turn](app/core/agent_loop.py)，未请求真实 Java 或模型。数字是改造前观察值。

| 输入                                                                 | 改造前观察                                           | 改造后约束                                      |
| ------------------------------------------------------------------ | ------------------------------------------------ | ----------------------------------------- |
| 同轮 `classes({})`、`classes({"limit":40})`、`classes({"limit":"40"})` | 3 次请求，实际 limit 都是 40，扣 3 次                       | 1 次请求、1 份信封、3 条配对消息                       |
| 两个不同 ID 调 `overview`，均抛 `ToolTransportError`                       | Java 替身被调 2 次，工具预算为 0                            | 首次外发占预算，最终失败后同键不再启动新一轮重试                  |
| 同样两次调用，返回 HTTP 200 对应的 `ok=false` 信封                               | 只请求 1 次，扣 1 次，已复用失败原因                            | 保持可解释的业务失败，不重试，不增加证据                      |
| 锁定方法预取，接着显式请求 300 行，再省略行数                                          | 实发两次 300 行。预取缓存键省略了真实行数                          | 显式 300 行与预取共用。保留同一锁定方法省略行数时的复用，显式 120 行另算 |
| 模型先给纯文本，强制收尾返回 `answer`                                            | `ctx.messages` 有该 ID 的 tool 回复，缺对应的 assistant 调用 | 强制收尾与常规路径使用相同的配对检查，保留可核对的轮内转录             |
| `_clip` 输入 10,000 个单行字符                                            | 输出 8,020 字符，截断提示额外占位                             | 提示计入 8,000 字符上限，结构化结果可解析                  |

旧实现的缺口集中在下面四个位置。以下说明用于复盘当时的行为。

- [JavaClient._send](app/tools/java_client.py) 将网络异常及非 200、非 401 响应归入同一 `ToolTransportError`，异常文本可能含响应正文。200 响应的解码和 DTO 校验分布在 `_post` 与各 GET 方法中。仅捕获这个异常类，既会误重试部分永久错误，也漏掉了坏信封。
- [工具循环](app/core/agent_loop.py) 在 `_run_call` 前判断工具预算，随后用原始 JSON 排序生成缓存键。[execute_tool](app/tools/executor.py) 更晚才执行[参数归一化](app/tools/args.py)和锚点校验。预算耗尽时，已在同一批中返回的缓存也可能被挡住。
- `_ask` 增加 `steps_used` 和 `llm_calls_this_turn`。`_run_call` 拿到信封才增加 `tool_calls_this_turn`。可见的 `StepType.TOOL`、规划次数和 HTTP 请求次数是三个不同的量。
- `_force_answer` 调用 `_ask` 后直接进入验收和 `_settle`，常规路径还会先调用 `_remember`。只检查最终回答正文发现不了这处转录问题。

### 3.3 框架选型与复用位置

**实际选型为原有 Agent Loop 和 asyncio。** 仅 [ToolExecutionState](app/core/tool_policy.py) 可以重发一次已经准备好的只读查询。下表保留选型时的参考。如果未来把整个问答循环画成图，仍只给查询节点配置重试。执行单元选得过大，会重复已经完成的规划、导航或记忆写入。

| 官方依据 | 对 ArchMind 的具体用法 | 取舍 |
| --- | --- | --- |
| [LangGraph 容错](https://docs.langchain.com/oss/python/langgraph/fault-tolerance) | 用 `retry_on` 判断异常，`max_attempts` 含首发，耗尽后才进入错误处理 | 对齐 `max_attempts=2` 语义。节点单次超时之外仍需控制整次调用的时限 |
| [LangChain 工具重试中间件](https://docs.langchain.com/oss/python/langchain/middleware/built-in) | 已使用 LangChain Agent 时，可按工具筛选并设置耗尽后的返回或抛错 | `max_retries=1` 等价于最多两次尝试。当前走自有 `Completer` 和 `ToolSpec`，直接接入需要适配调用协议 |
| [CrewAI 工具缓存](https://docs.crewai.com/en/concepts/tools) 与 [Agent 重复调用保护](https://docs.crewai.com/en/concepts/agents) | 借 `cache_function` 的按结果决定缓存，以及把缓存命中也计入重复检测的做法 | 允许重复命中，但识别整轮无进展。保留本项目已有的有据收尾能力 |
| [Microsoft AutoGen Core 工具](https://microsoft.github.io/autogen/stable/user-guide/core-user-guide/components/tools.html) | 参考 `FunctionExecutionResult(call_id, is_error, …)`，将调用身份、结果和取消传递到执行层 | 继续使用现有 `ToolCall.id`、`role=tool` 和 asyncio 取消。无需增加多 Agent 调度 |
| [Temporal 重试策略](https://docs.temporal.io/encyclopedia/retry-policies) 与 [AWS 超时、重试和抖动](https://aws.amazon.com/builders-library/timeouts-retries-and-backoff-with-jitter/) | 对可能重复执行的操作先判断副作用，限制尝试次数，等待加入随机抖动，只在一层重试 | 缓存只能复用已拿到的结果，不能证明超时请求未生效。读操作可重发的依据来自工具契约 |

**后续评估 LangGraph 时，可先用一条 `call-chain` 做对照。** 保留 `run_agent_turn` 的输入输出，图内只划分“准备请求 → 查询 Java → 整理结果”三个节点。仅在查询节点配 [RetryPolicy](https://docs.langchain.com/oss/python/langgraph/fault-tolerance)，让可重试异常离开节点，由框架捕获。若提前转成普通失败消息，框架会将它视作一次正常返回。扣逻辑预算放在准备阶段，证据合并、配对和推送放在重试结束后。外层约束总时限与每轮额度。沿用 MySQL 轮末快照，不同时启用第二套会话持久化。

**后续演进。** 当前九个查询工具共用一套执行策略。若希望复用现成的等待、停止和重抛逻辑，可单独评估 [Tenacity 的 AsyncRetrying](https://tenacity.readthedocs.io/en/stable/)。需要多个可独立重试、并行或恢复的步骤时，优先评估上面的 LangGraph 方案。用 3.8 同一组用例比较额外请求、P95、取消传播和改动范围。每条路径只选一个重试执行者。当前未引入任何依赖。

### 3.4 谁可以重试

[ToolSpec](app/tools/registry.py) 的 `retry_safe` 与 `cacheable` 分别控制能否重发、能否在本轮复用，新工具默认关闭。明确开启两项能力的工具有 `overview`、`classes`、`class-relations`、`call-chain`、`method-body`、`list-domains`、`get-domain`、`list-capabilities`、`get-capability`。工具语义决定是否只读，现有查询同时使用 GET 和 POST。

[Java 客户端](app/tools/java_client.py) 仅负责单次请求和失败分类。先检查状态码，只读取 200 响应正文。`ToolTransportError` 提供 `kind`、`status_code`、`retry_after`，`ToolContractError` 区分编码、JSON 和 DTO 异常。网络层保留原始异常链供内部诊断。策略不解析异常文本，不把上游正文、地址、凭据或堆栈交给模型或 SSE。

| 信号 | 自动再试 | 耗尽或拒绝后的去向 |
| --- | --- | --- |
| 非法 JSON 参数、未知工具、字段或锚点错误 | 否，零 HTTP | 保留 `ToolError` 的 `reason/field/hint`，模型可改参。新证据可能使先前未知的锚点变得合法 |
| 200 且 `ok=false` | 否 | 将可公开的 `note` 回填，轮内同参可复用该业务结果。不将失败当作新证据 |
| 已识别的临时连接故障、连接或读取超时、连接重置、502/503/504 | 白名单工具、时间和次数都有余量时最多一次 | 仍失败则回填一次脱敏的 `transport`，提示改查其他证据或说明缺口 |
| 429 | 有可解析的 `Retry-After` 且时间足够才重试 | 不足则结束本次调用。503 带等待提示时同样尊重它，不缩短服务端要求的等待时间 |
| 其他 4xx、其余未确认可恢复的状态、本地连接池耗尽、未知传输异常 | 默认否 | 记录具体分类，模型只收到可理解的失败摘要。未知原因先观测 |
| 200 但 JSON 或 DTO 无法解析 | 否 | 单列为契约错误，记录诊断并告警，向模型说明结果不可用。仅在解码处捕获预期异常，程序错误继续上抛 |
| Java 401 引起的 `InternalAuthError`、`LLMNotConfiguredError` | 否 | 终止本轮，按 3.7 的接口语义报告，不生成模板成功答案 |
| 外部任务取消 `CancelledError` | 否 | 立即停止等待及后续调度，向上抛出，禁止补发或转成工具失败 |
| 其他 `LLMError` | 本阶段不加重试 | 保留已有模板降级，模型的重新规划与 HTTP 重发分开 |

**明确排除。** `navigate(back)` 两次就该退两级，`answer`、`clarify` 负责结束本轮。这三个本地工具全部绕开数据工具的缓存和重试。记忆、索引、MCP、RAG、LLM 客户端不继承这套重试策略。源码校验的 `_class_uids` 保持一次尽力查询，不消耗模型工具预算，独立记实际请求数。

### 3.5 调用链与计数

```text
收到一次模型调用（call_id）
  → 解析 → 查 ToolSpec → 归一化并校验锚点 → 生成本轮有效参数键
  → 已有信封？按当前 ID 回填，结束
  → 同键已失败并耗尽？返回已有失败提示，结束
  → 还能发起新查询？不能则回填预算提示，结束
  → 首次外发前扣一次工具预算，启动本次调用的总计时
  → 发送一次 → 分类 → 有条件地等待并重发一次
  → 选定唯一最终结果 → 回填当前 ID → 记录一次工具步骤
  → 仅新取得的有效结果进入证据和图合并
```

**分层。** [executor.py](app/tools/executor.py) 负责把校验与单次执行拆成可复用的两步，保留现有 `execute_tool` 入口给其他调用方。锚点校验在查缓存之前完成。由 [ToolExecutionState](app/core/tool_policy.py) 协调预算、缓存、截止时间、退避与取消，`_run_call` 只接收最终结果。重试判定提成纯函数，测试注入时钟、等待和随机数。避免 JavaClient、executor 和循环各自重试。

| 计数 | 当前口径 |
| --- | --- |
| 规划步数和 LLM 调用数 | 仍由 `_ask` 计，常规上限分别为 12、6。保留原有额外一次强制收尾，工具重试不触发新规划 |
| `tool_calls_this_turn` | 首次外发即扣 1，成功与最终失败都计。默认上限 8，预取包含在内，校验失败、复用和内部重发不重复扣 |
| 实际 HTTP 尝试 | 每次实际派发单独记。开启重试后每轮最多额外重发 2 次，故受策略管理的请求上限为 8 + 2。单个查询至多首发加一次重发。校验花名册等额外流量单独列出 |
| 工具消息和可见步骤 | 每个需要继续交给模型的调用 ID 恰好有一条结果。内部尝试不逐次推送。不同 ID 的缓存命中保留现有 `cached` 步骤 |

**时间参数为试验起点。** [HTTPX 的超时](https://www.python-httpx.org/advanced/timeouts/)分别约束连接、读取、写入和连接池等待，当前的 8 秒配置不能保证整个调用在 8 秒内结束。代码以 [asyncio.timeout_at](https://docs.python.org/3.12/library/asyncio-task.html#asyncio.timeout_at) 约束单个逻辑查询，首发、退避和重发共享 8 秒。调用方可用 `run_agent_turn(tool_deadline=...)` 传入基于 `loop.time()` 的更早截止时间。当前网关没有额外传入该值。外层取消会立即向上传播。重发前等待 50–200 毫秒，若服务端要求更长时间则按其要求等待。等待后至少剩 500 毫秒才发第二次，第二次仅用余量。首发已经耗尽时限就直接回填。用真实延迟分布再校准，8 秒不代表整轮 SLA。

**预算边界。** 对已经收到的一批调用，先逐一配对，仍可复用缓存。只有新外发受工具次数限制。批次结束后照常检查 `_exhausted`，不为取缓存再开一轮规划。

### 3.6 缓存、失败抑制与停止条件

- **有效参数键。** 缓存只活在一次 `run_agent_turn` 内。以工具名、项目及[归一化](app/tools/args.py)后的有效实参生成稳定键，排除 `call_id` 和纠正说明。保留方向、深度、行数等影响结果的字段。拒绝未知字段，保留不透明 UID 的既有契约，不按短类名合并。检测到图版本变化时停用旧版本结果并记录差异，禁止跨轮或跨分支复用。
- **锁定方法。** [预取](app/core/agent_loop.py) 实际指定 300 行，[schema](app/tools/schemas.py) 默认 120 行。按真实实参记录缓存。只有本轮成功预取、同一锁定方法、未显式指定行数且其他有效参数一致时，允许复用已有的 300 行。保留“是否显式传入”这个信息，避免把显式 120 行也归并进去。预取失败沿用静默跳过，不伪造工具交换，第一版预取本身不自动重发。
- **失败抑制。** 最终传输或契约失败只记录本轮失败摘要，供相同查询再次出现时提示换查法。它不进入成功结果和证据集合。业务失败复用允许公开的说明，原始信封保留在审计记录中。模型换合法参数、获得新锚点或进入下一轮时仍有机会查询。预取失败不阻断模型首次主动查同一方法。
- **无进展判定。** 默认只记录，开启 `TOOL_STALL_GUARD_ENABLED` 后才干预。首次查询即便失败也给模型调整机会，新的参数纠正信息同样视为进展。一次规划返回一批调用，整批只有相同的缓存命中或失败、没有新结果也没有状态推进时才计一次。连续两批无进展后提示换工具、换参数或基于已有证据作答，再重复一批才触发强制收尾。首个新结果、有效导航、澄清和正常结束不应误判。不能只看 evidence 数量，`classes` 可以只扩展 `known`。

### 3.7 收尾、流式响应与观测

**消息配对。** 普通路径和强制路径都要成对记录 assistant 的调用及对应 tool 结果。若强制调用无效而退回模板，也要结清已记录的 ID。同批里提前出现 `answer` 或 `clarify` 时，剩余调用标明未执行，不产生额外 HTTP。预取仍只在在途消息中成对出现。验收要同时检查发给模型的序列和剪窗前的 `transcript_json`。窗口收缩不能用来掩盖不完整的审计记录。

**两个 HTTP 入口。** [agent.py](app/api/agent.py) 的入站鉴权失败在开流前就返回 401。运行中 Java 拒绝鉴权是下游配置故障。两入口共用 `_terminal_error`。普通请求的 `detail` 与流式 `error` 都包含 `reason` 和 `message`。同批调用 ID 重复时，LLM 客户端在进入循环前拒绝整批，沿用模型异常的模板降级。

| 场景 | `/ask` | `/ask/stream` 已开流后 |
| --- | --- | --- |
| 工具最终不可用 | 回填给模型，允许换工具或基于已有证据回答 | 输出一个结果步骤，正常收尾仍用 `answer` |
| 下游鉴权或模型未配置 | HTTP 500，返回稳定原因与脱敏文案 | 只发一次终止 `error`，同一原因，不再发 `answer`，不尝试改已发送的 HTTP 状态 |
| 轮末 MySQL 写失败 | 已生成回答保留 `meta.persistFailed` | 最终 `answer` 带相同标记，不重跑整个问答 |

正常流维持 [start → step* → answer 或 error](app/core/events.py)。断连时取消任务。提交前取消不主动提交半轮，提交后断连不能承诺撤销数据库事实。显式记忆在 `commit_turn` 之前有独立写操作，不能据此推断“断连没有副作用”。涉及错误码或响应结构调整时先核对 Java 调用方，不在本轮修改跨服务契约。

**长结果。** 参考 [Anthropic 工具设计](https://www.anthropic.com/engineering/writing-tools-for-agents)，优先用工具已有的 `limit/maxLines/maxDepth` 缩小返回范围。[渲染层](app/core/prompt.py) 对文本按完整条目、方法或行裁剪，超长单行才按字符兜底。保留截断提示与缩小查询范围的建议。JSON 先裁对象或列表再序列化，极端情况返回可解析的简短摘要。前述 8,000 字符限制只约束给模型的结果，独立于 Java 信封的 `truncated` 和数据库的载荷裁剪。`_source_uids` 仅从此前请求实际发给模型的代码片段提取类型，显式全限定名保留包名。同批新取回的源码要等下一次规划才能用作补充引用。候选 UID 仍须在同版本信封或校验名册中存在。名册最多取 200 项，未能核验时不放行。图版本变化后替换后续请求中的旧工具正文，清除旧缓存、名册、来源和证据，原始转录仍可核对。已有图证据的类继续按证据校验。

**最小观测。** 参考 [OpenAI Agents SDK 的追踪与敏感字段控制](https://openai.github.io/openai-agents-python/tracing/)，先用本地结构化日志。用临时运行 ID 关联一轮，配合 `call_id` 和尝试序号。记录工具名、结果类型、耗时、等待、是否复用和停止原因，不记录原始参数、源码、凭据或响应正文。外部追踪服务不在本次范围内。

例如一次 503 后成功，日志能还原“调用 c1 → 尝试 1 返回 503 → 等待 90 ms → 尝试 2 成功”。[Step](app/core/step_sink.py) 只呈现一次总耗时。[tool_calls_json](app/store/conversation_repo.py) 当前从 `turn.tool_results` 生成，只保存拿到的信封。耗尽时不伪造信封，靠失败日志和配对消息解释。提交前的致命错误也必须能从日志定位。

### 3.8 回归检查顺序

| 顺序 | 先验证的场景 | 验收标准与现有测试入口 |
| --- | --- | --- |
| 1　分类 | 超时、503、400、401、429、坏 JSON、缺必填字段、200 业务失败 | 验证单次请求的类型映射，覆盖 POST 与 GET。用 HTTP 替身模拟边界，不能只给 `FakeJava` 塞异常。[执行器测试](tests/test_executor.py) |
| 2　复用 | 默认值、数字字符串、参数排序、方向变化、预取 300 与显式 120 | 等价输入只外发一次，不等价输入分别执行。锚点校验不可绕过，`back` 两次退两级。[参数测试](tests/test_tool_args.py)、[循环测试](tests/test_agent_loop.py) |
| 3　重试 | 快速 503 后成功、连续失败、剩余时间不足、重试额度用完、退避时取消 | 两次尝试只扣一次、只产一条 tool 消息和一个工具步骤，成功只入一份信封。耗尽后同键不再外发，取消后不补发。使用可控时钟和顺序返回的替身 |
| 4　收尾 | 同批多调用、最后一个预算位、反复命中、模型只说话、强制答复格式错误 | 无孤立 ID，不提前截断有新起点的调查。保留仅提供 `answer`、`tool_choice=required` 的强制收尾及模板兜底。[消息测试](tests/test_context_messages.py) |
| 5　接口 | 配置错误、提交失败、断开、空候选与空记忆 | 两入口失败含义一致，SSE 无重复终帧，正常步骤顺序不漂移。无可选上下文时保持现有提示词。[流式测试](tests/test_ask_stream.py)、[步骤测试](tests/test_step_events.py) |
| 6　结果质量 | 超长单行、JSON 列表、失败信封、同名类与截断源码 | 提示计入长度，结构合法，引用越界为零，图和 UI 指令不重复。[引用测试](tests/test_guard.py)、[循环测试](tests/test_agent_loop.py) |

<a id="phase-3-eval"></a>

### 3.9 运行开关与验收方式

| 配置 | 默认值 | 开启后 |
| --- | --- | --- |
| `TOOL_RETRY_ENABLED` | `false` | 具备重试资格的单个查询最多重发一次，全轮共两次额外派发 |
| `TOOL_STALL_GUARD_ENABLED` | `false` | 连续两批无进展后提醒模型换查法，第三批仍无进展才提前收尾 |

本地从 [Settings](app/config.py) 读取环境变量或服务目录下的 `.env`。Compose 由 [agent-service 的环境变量](../deploy/docker-compose.yml) 传入，示例在 [deploy/.env.example](../deploy/.env.example)。修改配置后须让对应服务进程重新加载环境。回退任一行为时只需关闭对应开关，分类、配对和预算约束继续生效。

**用最后一次预算验收。** 同批收到四次调用，只有第一次能启动新查询。处理 `c2` 后继续处理 `c3` 和 `c4`，直至所有 ID 配对，再进入强制收尾。见 [整轮测试](tests/test_turn_reliability.py)。

| 调用 | 当前结果 | 实际派发 |
| --- | --- | --- |
| c1 查询 `classes({})` | 正常结果，预算从 1 变成 0 | 1 |
| c2 查询合法的 `method-body` | `budget` | 0 |
| c3 查询 `classes({"limit":"40"})` | `cached`，使用 c1 的结果 | 0 |
| c4 查询 `classes({"limit":20})` | `budget` | 0 |

**离线验证。** 在 `agent-service` 目录执行下列命令。接口用例覆盖普通和流式请求，评测用例使用替身，不需要模型密钥。

```powershell
$previousMemoryEnabled = $env:MEMORY_ENABLED
try {
    $env:MEMORY_ENABLED = "false"
    $cases = @(
        "tests/test_java_client_errors.py", "tests/test_tool_policy.py",
        "tests/test_turn_endpoints.py", "tests/test_turn_reliability.py",
        "tests/test_tool_render.py", "tests/test_ab_eval.py", "tests/test_llm.py"
    )
    .venv/Scripts/python.exe -B -m pytest -q -p no:cacheprovider @cases --tb=short
} finally {
    $env:MEMORY_ENABLED = $previousMemoryEnabled
}
```

**真实对照。** 在可访问 Java、Redis、嵌入服务、Qdrant 和模型的环境中，使用 [R6 20 题](scripts/eval/r6_golden.json)。先核对项目 ID 与索引。下列命令默认逐题运行四组，共 80 轮问答，会产生真实模型调用费用。四组均使用本次修复后的基础逻辑，评测参数只影响当前轮次。

```powershell
.venv/Scripts/python.exe scripts/eval/run_ab_eval.py --project-id 2115334472151040002 --policy-matrix --dataset scripts/eval/r6_golden.json --out scripts/eval/out/phase3-matrix.json
```

- 报告的 `baseline` 关闭两项，`retry_only` 仅重发，`stall_guard_only` 仅提前收尾，`retry_and_stall_guard` 同时开启。先检查各组错误数，再比较相同问题的答案、引用、缺口披露、Token、降级率与 P95。
- `totalToolCalls` 统计首次查询，`totalManagedHttpAttempts` 含内部重发，`totalRosterAttempts` 单列名册校验，`totalHttpAttempts` 合计两类 Java 请求。检索、模型、记忆等请求不在这组统计中。
- `retryRecoveryRate` 统计重发后收到合法信封的比例，含业务失败。`finalFailureRate` 统计传输或契约最终失败占逻辑查询的比例。无样本的比率为 `null`。若放大流量却没有改善答复，保持重试关闭。
- `reviewStopCandidateIds` 列出越过拟收尾点后仍出现进展的问题。对比同题提前收尾前后的证据与答案，人工复核误判后再决定是否开启。离线故障测试不能替代这一步。

<a id="memory-write"></a>

## 四、记忆提取（2026-12-21 更新）

**已确认的回滚规则。** 回滚只影响后续从哪些轮次提取记忆。此前已提交的显式记忆与自动蒸馏记忆都保留，继续按用户、项目和有效状态参与召回。切换分支不删除、不隐藏，也不重置已消费标记。图版本失效和容量淘汰独立处理。

<a id="phase-4a"></a>

### 4A 已实现 · 单会话多分支，动态计算提取资格

**产品边界。** 用户回滚是为了在同一张画布上回到过去的探索位置。沿用 [rollback_to](app/store/conversation_repo.py) 的分叉方式，保留 `conversation_id`，复制目标快照并分配新轮号，父指针指向目标轮。保留旧路径，不复制问答流水，不自动创建独立会话。若未来要并排比较多条探索路径，再评估独立会话。前端能否完整还原画布需另行验证。

**提取规则。** 沿最新快照的 `parent_turn_no` 回溯，得到当前分支。按用户、项目、会话限定范围，只读取链上仍为 `ACTIVE`、尚未消费且非纯导航的问答，按轮号升序取上限。fork 本身没有问答。切回旧路径后，未消费问答自然恢复资格。保留 `memory_distilled_at` 表达消费结果，不新增 `memory_eligible` 或同步版本字段，避免回滚后资格标记滞后。

**调度边界。** 候选会话按页扫描，数据库扫描量和实际蒸馏名额分别控制。仅剩旧分支待处理的会话不占蒸馏名额，继续向后查找。代价是需要读取父指针。具体分页、批量读取与异常处理见 [4A 实施清单](../docs/superpowers/plans/2026-12-20-phase-4-memory-extraction.md#a)。4A 决定读取时可用的材料，4B 负责处理模型执行期间发生的分支变化。

<a id="phase-4b"></a>

### 4B 已实现 · 从对话中提取两类长期语义记忆

**输入与边界。** 4A 选出问答后，后台只从用户和助手消息提取候选。会话消息沿用现有上下文，当前任务状态、工具结果留在运行状态或流水中，画布焦点和视口由 Checkpoint 恢复。工具结果可供校验，不整段转存。暂不增加独立会话摘要、情景记忆、跨会话任务续接、程序性记忆或经验归纳。

| 长期记忆 | 值得保存 | 跳过 | 来源索引 |
| --- | --- | --- | --- |
| `PREFERENCE` 用户偏好 | 用户明确表达的长期工作习惯、输出方式，如“以后先给调用链” | “这次简单说”、助手推测、单次探索目标 | 用户原话所在会话和轮号。无工具调用也可成立 |
| `FACT` 技术结论 | 复杂调查中已确认、值得复用的根因和解决办法 | 一次查图可得的普通关系、重复讨论但未经证实的猜测 | 来源会话、能支持结论的轮号、图版本及相关实体 UID |

**写入与引用。** 保留显式“记住”和后台蒸馏两条路径，写入方式与记忆类型分开。已有 `OPEN_QUESTION` 保留，暂停自动新增。长期记忆不复制源码、工具信封或证据正文。允许返回空数组。技术结论只提供查证线索，回答当前代码行为仍须通过工具核验，不扩大引用白名单。

**整合与冲突。** 先判断价值和来源，再按用户、项目、作用域与类型做文本哈希去重。区分新增、重复、补充、冲突。偏好按同类同作用域下用户明确表达的先后处理，临时指令不覆盖长期设置。技术结论不凭相似度自动合并，也不以写入时间裁决矛盾。旧图结论不能覆盖新版，同版冲突须重新查证。首版不引入额外的 LLM 裁决步骤。

**实现与限制。** [提取器](app/core/memory_extraction.py) 要求一条记忆能对应单轮完整原句，允许常见 Markdown 排版和句末标点差异。事实还须来自未降级的成功回答、有正图版本和本轮可见的实体 UID。原句和 UID 只能验证出处，不能独立证明因果关系。跨轮才能归纳的结论可能漏提。[整合规则](app/store/memory_repo.py) 首版只自动替换可明确识别的回答语言及讲解顺序偏好。对同主体同版本、仅差特定否定词的矛盾，两条均标为 `stale`，等待重新查证。

**验证记录 · 2026-12-21。** [选轮测试](tests/test_distill_selection.py) 覆盖连续十个旧分支候选不占名额、断链与环等场景。[批次测试](tests/test_distiller.py) 在隔离 MySQL 8.0.43 验证两种回滚顺序、并发重复提交、写入失败重试及提交后的索引同步边界。模型与向量服务使用替身，实际提取质量仍待评测。未改开关或数据库结构。

### 阶段四并发与一致性 · P0 基线

[详细计划、改造前实验和复验命令](../docs/superpowers/plans/2026-12-20-phase-4-memory-extraction.md)。五项均已实现，4C–4E 的验证范围见新版计划。P0 限制适用于并发与一致性工作，4B 的记忆分类和来源规则继续保留。

| 批次 | P0 处理 | 关键验收 |
| --- | --- | --- |
| 4A | [动态分支筛选](app/store/conversation_repo.py) | 1 → 2 → 3，回到 1 生成 4，再问 5。上限 2 时取 1、5。消费后回到 3 生成 6，只取 2、3 |
| 4B | [提交前复核](app/store/distillation_repo.py) | 模型调用在事务外。返回后锁会话行，复核归属、head、来源和未消费状态。有变化就放弃本批，不写记忆、不改标记 |
| 4B | [记忆与消费原子提交](app/store/memory_repo.py) | 与复核共用同一 MySQL 事务。第二条有效记忆写失败，第一条和整批消费标记一起回滚 |
| 4C | [显式记忆绑定真实轮号](app/core/turn_support.py) | 发号后绑定来源。普通与 SSE 的确认、历史和快照一致，提交失败不说“已记住” |
| 4D | [召回时批量回查 MySQL](app/core/memory.py) | 失效、过期、越权、缺行或已知版本不符的候选不注入、不计使用。查库失败返回空记忆 |

### 4C–4E 设计定案 · 2026-12-30

[实施计划与迁移验收](../docs/superpowers/plans/2026-12-30-memory-write-recall-profile.md)取代旧计划的 4C、4D 待办。沿用现有数据库和记忆总开关。迁移脚本为 [0004](alembic/versions/0004_memory_profile.py)。先迁移再启用服务，旧读端退出后再开启索引重建。

**4C 显式保存。** 用户说“记住”时先生成草稿。保留用户提供的内容，标明来源，不自动调用工具查证，不扩大引用白名单，不从降级模板推断事实。主动提供的画像和偏好无需图证据。重复不追加提示，不另做语义检索。显式保存不消费整轮，4B 仍可提取其他结论。只对同作用域、同类别、明确且更新的长期偏好允许替代。用户改回原偏好时复用旧 ID 并更新来源、信任与轮号。临时指令不修改长期设置。

问答提交时锁会话取得真实轮号。问答、快照和可选记忆共用 MySQL 事务。记忆写入用 [Savepoint](https://docs.sqlalchemy.org/en/20/orm/session_transaction.html#using-savepoint) 隔离可恢复错误。仅在提交成功后发布确认和回填 Redis。普通与 SSE 返回相同最终文本，SSE 仅发一帧最终回答。未提交就取消则回滚，已提交不撤销，结果未知不声称成功、不重放。外层失败返回原回答和 persistFailed。并发导致的旧上下文覆盖另案处理。

**4D 检索与索引。** 技术记忆提交时设 PENDING，确认文案只承诺“已保存”，向量就绪前不承诺可检索。提交后按固定点 ID 同步，失败保留 MySQL，按 1、5、30 分钟间隔重试三次，再失败标 FAILED。旧任务不能确认新版。无需向量的记录设 NOT_REQUIRED。暂不引入 Outbox、队列或全量对账。

Qdrant 只提供候选及排名，保留必要过滤元数据，移除正文。先按首次出现去重，一次批量回查，恢复原排名。只使用归属正确、有效、未过期的 MySQL 正文。技术结论图版本未知或不符时跳过，不能用记忆冒充当前代码证据。无命中不补位，不添加空段落。查询异常仅跳过相关记忆。实际注入后才更新使用统计，统计异常不阻断回答。

沿用 [Zep 的历史有效性思路](https://help.getzep.com/v4/facts)。被替代、过时、过期和淘汰的记录先失效再删点，保留历史。仅确认永久删除或失效时可清点。空结果、越权、版本未知和超时均不能触发误删。回滚不清理已提交记忆。

**4E 用户画像。** 参考 [LangMem 结构化画像](https://langchain-ai.github.io/langmem/guides/manage_user_profile/)与 [Google Memory Bank 作用域](https://docs.cloud.google.com/gemini/platform/scale/memory-bank/generate-memories)。同一 MySQL 独立 agent_user_profile 表，按用户直接读。用户明确陈述的角色、阶段、技术背景、学习目标及全局偏好按字段增量更新，保存字段来源。复用 4B 调用，另支持单轮显式保存。不根据提问难度推断能力。项目身份和局部偏好留在 agent_memory，按用户与项目直读。优先级为本轮指令 > 项目偏好 > 全局偏好 > 默认风格。画像和稳定偏好独立于向量召回开关条件，仍受 MEMORY_ENABLED 控制。删除项目时清除项目级记录和失效来源链接，保留全局值。

**首个反例。** 本地内存库运行现有仓库读取语句，历史页得到 1、5，蒸馏上限 2 时却得到 1、2。先在[持久化测试](tests/test_persistence.py)固定此场景，再改查询。另在[蒸馏测试](tests/test_distiller.py)区分“模型返回前发生回滚”和“记忆已提交后发生回滚”。前者放弃过时批次，后者保留两类记忆。

<a id="memory-read"></a>

## 五、记忆检索

[阶段五开发方案](../docs/superpowers/plans/2027-01-01-phase-5-agent-recall.md)记录了 33 项决策、验收范围和复跑命令。普通问答与 SSE 共用 [run_agent_turn](app/core/agent_loop.py)。总开关 `MEMORY_ENABLED=false` 时关闭画像、记忆读写和后台任务。启用后每轮读取一次画像及项目偏好，`MEMORY_RECALL_MODE` 仅影响项目事实读取。

| 模式 | 首次规划前 | 规划期间 |
| --- | --- | --- |
| A · `disabled` | 跳过项目事实 | 不提供工具，适用于紧急停读 |
| B · `rule_based` | 按原有规则预召回，仍校验可信版本 | 不提供工具，仅作对照 |
| C · `agent_only`（默认） | 跳过项目事实 | 模型按需调用 [recall_memory](app/tools/recall_memory.py)，支持看到代码后补查 |

**读路径**　模型只传 `query`。[查询构建和版本确认](app/core/recall.py)按需补充焦点、问题和近期实体。优先复用本轮成功 Java 信封的正整数图版本，缺失时最多请求一次 overview。索引版本不能替代当前图版本。后续发现版本冲突或有效版本变为 0，撤下旧结果并停止本轮召回。若换版没有出现在后续信封中，轮内快照无法感知。[检索服务](app/core/memory.py)按混合检索排名回查 MySQL，仅允许同用户、同项目、当前图版本、有效且未过期的项目事实。已提交事实不随会话回滚撤销。

**调度与留存**　[单轮调度](app/core/recall_session.py)默认单次 3 条、每轮 3 次新查询、最多 5 个不同 ID 和 600 字正文。缓存命中不重复外发。每个并行段最多容纳一个 Java 查询和多个独立记忆查询，按原顺序交付。导航、终止、overview 和第二个 Java 查询分隔批次。查询和返回正文仅参与本轮推理。持久转录保留配对、状态和交付 ID。正常对话保留，记忆不会扩大引用与导航白名单。仅在即将送入下一次规划或收尾时计曝光。

**评测**　[40 例数据集](scripts/eval/agent_recall_cases.json)和[对照脚本](scripts/eval/run_agent_recall_eval.py)使用独立的内存数据、合成项目概况和词面检索。离线模型按脚本调用工具，真实模式仅替换模型。工具调用频率、检索命中和最终采用分开计数。预算与故障样本单列。隐式依赖与历史纠正是否需要目录提示，待真实模型失败归因后再判断。

<a id="rag"></a>

## 六、项目检索（RAG）

[Retriever.search](app/core/retriever.py) 已能共享一次问题向量，并在索引可用时并发查类与能力，两路可独立失败。保留有锚点跳过、无候选正常作答和候选不进引用的约束。

1. 按 [Anthropic 的渐进检索思路](https://www.anthropic.com/engineering/effective-context-engineering-for-ai-agents)，先提供小规模候选，再由工具按需查明细。对含指代的追问尝试规则改写，保留原问题并把实际查询写入已有的 `rewritten_query`。不无条件增加一次 LLM 往返。
2. [Qdrant RRF](https://qdrant.tech/documentation/search/hybrid-queries/) 基于排名融合。记录来源、排名、得分与失败类别供诊断，不能把原始分数直接解释成正确概率，或与精确路分数直接相加。
3. 向量化和查询各有超时。先实测端到端耗时再考虑单路重试，健康分支不能随失败分支重跑。以[检索评测](scripts/eval/run_retrieval_eval.py)和[能力检索测试](tests/test_capability_retrieval.py)比较原句与改写的命中率、延迟和误召回。

## 七、中断恢复（后置）

当前 `on_step` 用于观察进度，已经落库的是轮末状态。R10 另行评审轮内恢复，现阶段保留取消传播，不写半轮流水，不新增暂停接口。参考 [LangGraph Interrupts](https://docs.langchain.com/oss/python/langgraph/interrupts)，恢复时节点可能从头执行。将来需分别保存已完成调用、待配对消息与副作用状态。步骤序号本身不足以恢复。

## 八、交付顺序和维护方式

| 顺序  | 建议交付                  | 完成依据                       |
| --- | --------------------- | -------------------------- |
| 已完成 | 轮末持久化和分支              | 第十一节的代码、迁移和回归用例            |
| 3A 已实现 | 分类、配对、基线观测 | HTTP 替身、两入口、转录和取消回归通过 |
| 3B 已实现 | 参数归一化后复用、有限重试、取消与预算 | 同键抑制、8 + 2 上限和共享时间约束通过 |
| 3C 已实现，待真实评测 | 无进展收尾、结果裁剪、四组评测 | 离线故障验证通过，保留两项开关的默认关闭值 |
| 4A–4E 已实现 | [记忆提取](#memory-write) | 显式保存、回查、重试和用户画像已接入。独立服务联调待完成 |
| 5A–5E 已实现，待真实对照 | [记忆检索](#memory-read) | 已跑 120 轮脚本化对照。真实联调后再评估目录和项目检索 |

每次更新先改第一节状态，再把决策、验证范围、结果和未覆盖项写回对应章节。实现计划可单列在 `docs/superpowers/plans`，从这里链接。仅有文档或示例不标记为已交付。

## 九、验证记录

**2027-01-01，第五阶段。** 基线 48 项通过，阶段五专项 75 项通过。使用独立 MySQL 8.0.43 临时实例、Alembic 0001–0004 和本地 Qdrant 引擎跑全量回归，712 项通过，8 项跳过，0 项失败。7 项需要在线 Java 服务，1 项按测试约定跳过共享 MySQL 用户的画像写入。临时 MockMvc 控制器验证 4 项通过。40 道合成题的三组离线轨迹均已生成，120 轮无工程违规。DeepSeek 试跑因余额不足返回 HTTP 402，真实效果暂无数据。[复跑命令及验收明细](../docs/superpowers/plans/2027-01-01-phase-5-agent-recall.md)。

**2026-12-20，第三阶段验收。** 在 `agent-service` 本地关闭后台记忆蒸馏后运行第 3.9 节的七个文件，186 项通过。覆盖 HTTP 分类、执行器、预算、外部取消、两个问答入口、模型响应校验、可见源码、消息配对与四组评测。

**全量回归。** 同一环境执行 `.venv/Scripts/python.exe -B -m pytest -q -p no:cacheprovider --tb=short`，530 项通过、0 项失败、29 项跳过，另有 2 条测试客户端依赖弃用警告。跳过项中 7 项要求真实 Java 在线，另 22 项为未开启 `AGENT_TEST_MYSQL=1` 的 MySQL 集成测试。未向数据库写入测试数据。

**独立故障演练。** 使用真实 `JavaClient`、HTTPX MockTransport 和脚本化模型，每轮连续四批请求等价的 `call-chain`，每批使用不同的调用 ID。五种场景分别跑四组开关，共 20 组。每组只占一个逻辑预算，四个查询 ID 各有一条回复。开启无进展治理时第三次重复后走强制回答，关闭时保持正常规划。

| HTTP 脚本 | 关闭重发 | 开启重发 | 后三批的处理 |
| --- | --- | --- | --- |
| 首次成功 | 1 次请求 | 1 次请求 | 复用成功信封三次，仅合并一次证据和图 |
| 首次 503，第二次成功 | 1 次请求，失败 | 2 次请求，恢复 | 关闭时抑制三次，开启时复用三次 |
| 持续 503 | 1 次请求 | 2 次请求 | 均抑制三次，无成功信封 |
| 200 但信封无法解析 | 1 次请求 | 1 次请求 | 抑制三次，不重发 |
| 429 要求等待 12 秒 | 1 次请求 | 1 次请求 | 等待时间超过 8 秒，抑制三次 |

**运行状态。** 本机实际读取到的两个工具开关均为关闭。Compose 校验时仅在当前命令中临时设置占位 `MCP_PUBLIC_URL`，四组开关都能独立传给 Agent 容器。没有更改真实环境文件，也没有部署。Java 未监听，MySQL、Redis、Qdrant 和嵌入服务连接超时，未运行真实模型的 R6 20 题对照。上表只验证控制流，不代表真实恢复率、回答质量或端到端 P95。

**2026-12-16，改造前基线。** 在 `agent-service` 本地使用 Python 3.12.5 跑以下 8 个现有测试文件。104 项通过，2 条测试客户端依赖弃用警告。另用已有替身在内存中核对了 3.2 的六个场景，未写入测试文件。没有运行真实 Java、MySQL、Qdrant 或模型的集成验收，也没有验证尚未实现的重试策略。

```powershell
# 测试期间关闭后台记忆蒸馏，完成后还原当前终端的设置
$previousMemoryEnabled = $env:MEMORY_ENABLED
try {
    $env:MEMORY_ENABLED = "false"
    $cases = @(
        "tests/test_tool_args.py", "tests/test_executor.py", "tests/test_agent_loop.py",
        "tests/test_step_events.py", "tests/test_ask_stream.py", "tests/test_guard.py",
        "tests/test_context_messages.py", "tests/test_memory.py"
    )
    .venv/Scripts/python.exe -B -m pytest -q -p no:cacheprovider @cases --tb=short
} finally {
    $env:MEMORY_ENABLED = $previousMemoryEnabled
}
```

## 十、Checkpoint 对照与设计边界

保留 [12 月 14 日 Checkpoint 笔记](../记录每日工作/复杂到可探索/开发过程/12月14日Checkpoint.md) 供追溯。下表说明哪些框架机制能直接解释当前实现。

| 概念 | 官方语义 | ArchMind 边界 |
| --- | --- | --- |
| [Checkpointer](https://docs.langchain.com/oss/python/langgraph/checkpointers) | 每个 super-step 边界保存图状态，同一步内还可保存已完成任务的写入 | 本服务每轮保存一次。问答流水和 Redis 回填均不具备 pending writes 的恢复语义 |
| [CheckpointTuple](https://reference.langchain.com/python/langgraph.checkpoint/base/CheckpointTuple) | 配置、状态、元数据、父配置、待合并写入 | 只映射需要的状态与父指针。没有逐任务写入表，`turn_no` 是业务轮号 |
| [metadata.source](https://reference.langchain.com/python/langgraph.checkpoint/base/CheckpointMetadata/source) | `input` 为输入，`loop` 为执行循环，`update` 为手动改状态，`fork` 为复制快照 | 本服务首份快照记 `input`，后续正常轮记 `loop`，回滚复制记 `fork`。普通工具返回不标 `update` |
| [Time travel](https://docs.langchain.com/oss/python/langgraph/use-time-travel) | replay 可能重新执行后续节点，fork 可以探索另一条路径 | `rollback_to` 只复制快照，零 LLM。下一次提问才启动新调查 |

<a id="snapshot-contract"></a>

## 十一、持久化定案与实现索引（2026-12-15）

**11.1 数据模型。** 保留 [0003 迁移](alembic/versions/0003_context_checkpoint_chain.py) 确立的链式结构。迁移重建旧表，未迁入旧快照。这里记录历史行为，无需重新执行。

| 对象 | 职责与约束 |
| --- | --- |
| `agent_conversation` | 会话索引与唯一发号器。已有会话在写事务内加行锁，`turn_count` 只增不回退，fork 也占号 |
| `agent_context` | 复合主键 `(conversation_id, turn_no)`，`user_id`、`project_id` 记录归属。另存 `parent_turn_no`、`snapshot_source`、`snapshot_ts`、`state_json` 和 `model_version` |
| `agent_turn` | 只追加问答流水，保存转录、模型调用、工具信封、证据、回答、步骤、指标与蒸馏标记。fork 不插问答 |
| `AgentContext` | 序列化可跨轮使用的消息、锚点、栈、视口、预算和上轮结果。本轮 `turn` 排除在快照外 |

**11.2 读写和分叉。** 迁移后首份快照的父号为 `NULL`，即使旧会话已有多轮流水也一样。下图保留原稿的操作顺序，并区分回滚校验与实际写入的事务范围。

```text
写入 commit_turn（已有会话的正常问答）
  锁 agent_conversation 行 → turn_count+1 发 turn_no → INSERT agent_turn 流水
  → parent_turn_no = max(agent_context.turn_no)（无则 NULL）
  → snapshot_source = "input"（首轮）/ "loop"（其余）
  → 先回填 ctx.user_id / ctx.budget.turns 再序列化整份 ctx → INSERT agent_context 新行
  → 成功后 ConversationStore 才写 Redis

读取
  load_context = WHERE conversation_id/user/project ORDER BY turn_no DESC LIMIT 1（最新 = head）
  load_snapshot(cid, turn_no) = 读任意轮（时间旅行的读侧）
  list_snapshots = ORDER BY turn_no DESC 分页

回滚 rollback_to(user, project, cid, target_turn_no)（先校验和读取目标，随后在写事务中发号并追加 fork）
  插入前校验目标轮号
    target <= 0            → RollbackError("invalid_turn")
    target == 当前最新 turn → RollbackError("is_current")
    load_snapshot 为 None  → RollbackError("unknown_turn")
  → 反序列化目标轮快照为 ctx（messages/focus/viewport/budget 一次还原）
  → 清空 ctx.turn 产物、ctx.turn_start = len(ctx.messages)
  → 发新 turn_no，INSERT agent_context 新行（snapshot_source="fork"、parent_turn_no=target）
    （fork 不插 agent_turn 流水行）
  → 旧分支的快照与流水原样保留，不 UPDATE 任何 status
  → ConversationStore.rollback 成功后把 fork head 写进 Redis

活跃对话线（派生，不落列）
  _active_turn_nos(cid) = 从最新 head 沿 parent_turn_no 回溯到根收集的 turn_no 集合
  load_turns = 只返回该集合上的流水（升序）。无快照的旧会话退化为原全量查询
```

**11.3 分支推演。** 从 1 → 2 → 3 开始。每一步都保留以前的记录。

| 动作 | 新快照 | 父轮 | 来源 | 新流水 | 当前可见问答 |
| --- | --- | --- | --- | --- | --- |
| 回到第 1 轮 | 4 | 1 | fork | 无 | 1 |
| 继续提问 | 5 | 4 | loop | 5 | 1、5 |
| 从旧分支第 3 轮继续 | 6 | 3 | fork | 无 | 1、2、3 |

**11.4 实现索引。** [ORM](app/store/orm.py) 和 [上下文模型](app/models/context.py) 定义数据。[ConversationRepo](app/store/conversation_repo.py) 实现读写和发号，[ConversationStore](app/store/conversation_store.py) 负责缓存。回滚请求使用 [RollbackRequest](app/models/protocol.py)，[路由](app/api/agent.py) 为 `POST /internal/agent/conversations/{conversation_id}/rollback`。输入 `userId/projectId/targetTurnNo`，成功返回 `conversationId/turnCount/revertedTo/messages`。业务拒绝原因包括 `ROLLBACK_INVALID_TURN`、`ROLLBACK_UNKNOWN_TURN` 和 `ROLLBACK_IS_CURRENT`。

回滚响应中的 `messages` 当前只选快照窗口的用户消息。分支表中的“当前可见问答”对应 `load_turns` 的历史列表，两者的返回内容有区别。

**11.5 后续回归点。** [持久化测试](tests/test_persistence.py) 和 [会话接口测试](tests/test_conversations.py) 记录了分叉、祖先链和缓存刷新预期。后续建议补三组场景。

- 普通提交会捕获 Redis 回写异常，回滚路径直接等待 Redis 保存。验证 MySQL 已成功但缓存写失败时如何向调用方明确结果，避免对已提交的分叉重复发号。
- 快照在 `_persist_round` 序列化，Redis 在后续 `prune_window` 后写入。比较同一轮从热缓存、MySQL、回滚三种路径读回时的下一次模型输入，尤其检查工具消息与调用配对。损坏快照退到 `load_recent_messages` 时也要验证分支范围。
- 两个请求可能都基于同一旧 head 开始推理。提交时的行锁保障发号，无法让先前生成的回答自动理解其间的新分支。后续若允许同会话并发，需明确是拒绝过时提交还是显式分叉，单独设计和验证。
