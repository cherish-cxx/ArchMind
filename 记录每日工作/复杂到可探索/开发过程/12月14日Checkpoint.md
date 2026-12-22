## Checkpoint实现

**每个「超步」结束后落一份 checkpoint**（`metadata.source="loop"`，`step` 从 0 递增），存的是**那一刻图状态的完整快照**，不是增量。一个 `Checkpoint` 是 TypedDict（base.py:93）：

| 字段                 | 含义                                         |
| ------------------ | ------------------------------------------ |
| `v` / `id` / `ts`  | 格式版本 / 本检查点 id（单调递增）/ 时间戳                  |
| `channel_values`   | **所有 channel 的完整状态值**（图的全部状态都在这）           |
| `channel_versions` | 每个 channel 的版本号                            |
| `versions_seen`    | 各节点「已经看过哪些 channel 版本」→ **决定下一步该跑谁**（续跑书签） |
| `updated_channels` | 本超步更新了哪些 channel                           |

Checkpoint只是一个7个字段的dict，但他单独不构成回滚能力，必须metadata/parent_config/pending_writes组成的CheckpointTuple一起才完整；


---
## metadata元数据
`CheckpointMetadata`（TypedDict，5 个可选字段）：

| 字段                              | 值                        | 作用                            |
| ------------------------------- | ------------------------ | ----------------------------- |
| `source`                        | `input/loop/update/fork` | 这个检查点怎么来的（首次调用/超步推进/手动改状态/分叉） |
| `step`                          | int                      | 第几步（首次 `-1`，首个 loop `0`，之后递增） |
| `parents`                       | dict                     | 父检查点 id 映射（namespace→id）      |
| `run_id`                        | str                      | 哪个 run 创建的                    |
| `counters_since_delta_snapshot` | dict                     | 增量快照计数（beta，不管）               |
**作用是导航/审计**：`list()` 按 thread 列检查点、`filter` 按 metadata 过滤、`step == 5` 的检查点在哪——这些搜索全走 metadata，不走 channel_values。它是检查点的**门票/索引**，不是内容。


---
## parent_config —— 不是 dict 存的，是「指针」

内存里它是 `RunnableConfig`（一个含 `thread_id` + `checkpoint_id` 的 dict），但**落库时没有 body，只有 `parent_checkpoint_id` 那一列**。它的含义就是一句话：「我的前一个是谁」。

`get_tuple(config)` 恢复时，拿 CP 里的 id 去查 `parent_checkpoint_id` 就链回上一份，再上一份……这就是昨天说的回滚「走链」的物理形态——**它不是被存下来的内容，是被建出来的路径**。这也解释了为什么方向文档说 parent 列「缓做」：线性会话里这列永远等于上一行的 checkpoint_id，没有新信息；只有分叉时它才变得必要。

---
## pending_writes —— 不是 dict，是 `list[tuple]`，存「已执行完还没合入的写入」

```
PendingWrite = tuple[str, str, Any]          # (task_id, channel, value)
```

**它跟上面两个的性质根本不同**：checkpoint/metadata 是「**时刻的快照**」（每超步一份），pending_writes 是「**动作的日志**」（每个任务执行完成一行）。所以它落独立 `writes` 表，`(checkpoint_id, task_id)` 决定挂哪个快照、谁的输出。

`idx` 有个特殊映射 `WRITES_IDX_MAP = {ERROR:-1, SCHEDULED:-2, INTERRUPT:-3, RESUME:-4}` —— **interrupt 打断时，人类该填的输入会被记成 `idx=-3`/`-4` 的待定写入**，挂在那次的检查点下；恢复时 `_scratchpad` 从这块 pending_writes 里取 RESUME 值继续。这就是中断书签存放的物理位置。

**作用**（三个，对应 LangGraph 三个卖点）：

- **原子性**：super-step 内节点并发跑，输出先进 pending_writes，整步跑完才应用进 `channel_values` → 检查点永远只见完整状态，不见半截；
- **中断恢复**：interrupt/resume 值就躺在 pending_writes（上面刚说）；
- **崩溃恢复**：super-step 中途杀进程——checkpoint 没写、但 pending_writes 已落盘，重启能从那半截续上（比只存快照多一档韧性）。


---

```
用户:   "今天北京会下雨吗？帮我查一下天气，也告诉我该不该带伞。"
Agent:  [调用工具 get_weather(city="北京")]            ← 不是话，是一个 tool_call
工具:   [返回] 北京：多云转阵雨，23°C，降水概率 70%
Agent:  "北京今天有阵雨（降水概率70%），建议带伞出门。"
```

### 时间轴：4 个 checkpoint 怎么分布

|checkpoint|source|step|这步发生了什么|`messages` 增长到|
|---|---|---|---|---|
|c0|input|-1|收到输入、图还没动|`[用户问题]`|
|c1|loop|0|agent 节点跑：模型决定调工具|`[用户, AI(tool_call)]`|
|c2|loop|1|tools 节点跑：执行 get_weather|`[用户, AI(tool_call), 工具结果]`|
|c3|loop|2|agent 再跑：模型给最终回答|`[用户, AI(tool_call), 工具结果, AI(带伞)]`|


c0
```
# ─── Checkpoint：struct 容器晃───────────────────────────────┐
checkpoint = {
    "v": 1,                                        # 格式版本，固定 1
    "id": "c0",                                    # 唯一、单调递增
    "ts": "2026-12-15T10:00:00+00:00",
    "channel_values": {                            # ← 状态快照本体
        "messages": [HumanMessage("今天北京会下雨吗？...")],
        "remaining_steps": 25,
    },
    "channel_versions": {"messages": "1", "remaining_steps": "1"},  # 每个 channel 版本号
    "versions_seen": {},                           # 还没节点跑过
    "updated_channels": ["messages", "remaining_steps"],
}

# ─── metadata：查不定这检查点自己的描述────────────────────────
metadata = {
    "source": "input",          # 首次 input，不是 loop
    "step": -1,                 # 首个 input 检查点 step=-1
    "parents": {},              # 它没有父亲
    "run_id": "run-abc-001",
}

# ─── parent_config：它是链首，没有上一个──────────────────────
parent_config = None            # 数据库里就是 parent_checkpoint_id = NULL

# ─── pending_writes：图还没动，无待定写入─────────────────────
pending_writes = []             # []
```

c1
`c1` 是 agent 节点跑完、模型说「我要调 get_weather」之后落的：
```
checkpoint = {
    "v": 1,
    "id": "c1",
    "ts": "2026-12-15T10:00:01+00:00",
    "channel_values": {
        "messages": [
            HumanMessage("今天北京会下雨吗？..."),
            AIMessage(content="", tool_calls=[ToolCall(name="get_weather", args={"city":"北京"})]),
        ],
        "remaining_steps": 24,                     # 用掉一步
    },
    "channel_versions": {"messages": "2", "remaining_steps": "2"},
    "versions_seen": {"agent": {"messages": "2"}}, # agent 已看 messages v2
    "updated_channels": ["messages", "remaining_steps"],
}

metadata = {
    "source": "loop",            # ← 注意：从 loop 而来
    "step": 0,                   # 首个 loop 检查点 step=0
    "parents": {"": "c0"},       # 父亲：唯一的 namespace → c0
    "run_id": "run-abc-001",
}

parent_config = {"configurable": {"thread_id": "th-1", "checkpoint_ns": "", "checkpoint_id": "c0"}}
# ↑ 数据库里就是 checkpoints 表 c1 行里的 parent_checkpoint_id = 'c0'

pending_writes = []              # agent 的输出已合入 c1 的 channel_values，无挂起
```
**看 versions_seen 这一步决定了「下一步跑谁」**：`tools` 节点看到的是 `messages` v2，而它 remembered 的版本是空——`_triggers` 发现 `messages` 有新版本（2 > 未看过）→ tools 被触发。这正是之前说的「不是全图重算，是版本化触发」

###  c2 / c3 —— 视野完整
```
# c2（tools 节点执行后）
checkpoint = {
    "v": 1, "id": "c2", "ts": "2026-12-15T10:00:02+00:00",
    "channel_values": {
        "messages": [
            HumanMessage("今天北京会下雨吗？..."),
            AIMessage(content="", tool_calls=[ToolCall("get_weather", {"city":"北京"})]),
            ToolMessage(content="北京：多云转阵雨，23°C，降水概率70%", tool_call_id="call-1"),
        ],
        "remaining_steps": 23,
    },
    "channel_versions": {"messages": "3", "remaining_steps": "3"},
    "versions_seen": {"agent": {"messages": "2"}, "tools": {"messages": "3"}},
    "updated_channels": ["messages", "remaining_steps"],
}
metadata   = {"source": "loop", "step": 1, "parents": {"": "c1"}, "run_id": "run-abc-001"}
parent_config = {"configurable": {"thread_id": "th-1", "checkpoint_ns": "", "checkpoint_id": "c1"}}
pending_writes = []          # 工具结果已应用进 c2 的 channel_values

# c3（最终回答；同理，此处从略）
parent_config = {"configurable": {... "checkpoint_id": "c2"}}   # 链继续串
```
注意 **versions_seen** 在 c3 是 `{"agent": {"messages": "4"}, ...}`——agent 看了最新版本，没有未看的 → 图自然结束。整条 `c0←c1←c2←c3` 就是你的「回滚链」：`get_state_history()` 沿 `parent_config` 一条条走回来。


###  那 pending_writes 到底什么时候有内容？

上面例子里它一直是 `[]`——**这不是凑巧，是 LangGraph 的设计**：正常跑完，每步输出都合进了下一份 channel_values，没有残留。pending_writes 非空只有三个时刻：

1. **interrupt 等待**（最典型）——在 c2 处图打断等用户，此时 c2 的 pending_writes 会有内容。恢复后变成：
```
pending_writes = [
    # channel 常量名来自 serde/types.py: "__resume__"
    ("task-x", "__resume__", "再看一眼降雨时间再回答我"),   # idx=-4
]
```
2. **图跑一半被打断**（crash / 手动停）——某步的 writes 已写盘、还没合入 channel_values。重启后从这半截续。
3. **并行分支解等**——某个 task 的写入在等待的同时，主链已前进。

**所以 pending_writes 不是「历史回放 buffer」，是「还没进快照的增量」**——这是理解它最关键的一点，也是它跟 Checkpoint（时刻快照）互补的原因。






