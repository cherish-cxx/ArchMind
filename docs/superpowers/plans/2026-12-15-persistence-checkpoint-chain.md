# ArchMind 持久化改造：agent_context 每轮一行 + parent 链 + 任意轮回滚

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 把 `agent_context` 从一行一会话的覆盖写改成每轮一行的 Checkpoint 链（复合主键 + `parent_turn_no` 指针），支持按 LangGraph 语义回滚到任意轮并保留旧分支。

**Architecture:** 快照表 `agent_context` 改成复合主键 `(conversation_id, turn_no)`，每轮 `commit_turn` INSERT 新一行、`parent_turn_no` 指向上轮；读改为「最新 = ORDER BY turn_no DESC LIMIT 1」。回滚/时间旅行 = 把目标轮快照复制为新的 fork 行成为新 head（**旧分支原样保留、不标废、可再次被指定继续**）；「当前对话线」= 从最新 head 沿 `parent_turn_no` 回溯的祖先链（派生，不落列）。

**Tech Stack:** Python 3.12 / FastAPI / SQLAlchemy 2.0 async / Alembic / MySQL 8 / pytest（集成测试 `AGENT_TEST_MYSQL=1`）

**Spec:** [2026-12-14-foundation-architecture-directions.md](../2026-12-14-foundation-architecture-directions.md)「二、持久化」+「十一」（供移植基线，本文档是重新定案的最终 schema，十一节的 MySQL 加 4 列方案已回撤）、LangGraph `checkpoints` 表结构（`(thread_id, checkpoint_ns, checkpoint_id)` 复合主键 + `parent_checkpoint_id` 指针，见本文档 Global Constraints 引用的源码行为）

## Global Constraints

- MySQL 8 是唯一真相库，不引 SQLite 做生产存储；旧 `agent_context` 数据**不迁移直接删**（用户已拍板），由 0003 迁移删除表再按新 schema 重建。迁移前旧数据丢弃，不备份。
- `agent_turn` 流水不动、`agent_conversation` 不动（发号器 + 索引 + 冷加载三职责）。`user_id`/`project_id` 本就冗余在快照列里，不新增。
- 回滚按 LangGraph 模型（源码依据：`checkpoint/base/__init__.py` 的 `CheckpointMetadata.source ∈ input|loop|update|fork`、`pregel/_loop.py:1157-1180` 时间旅行前先写 `source="fork"` 新 checkpoint、`pregel/main.py:1774/1889` 的 `update`/`__copy__` fork、`checkpoint/memory/__init__.py:284-288` 的「最新 = max checkpoint_id」）：每次从旧轮继续 = 读目标轮快照 → 复制 → INSERT 新 fork 行成为新 head（`snapshot_source="fork"`）；**旧分支的快照与 `agent_turn` 流水原样保留，不改 status、不标 SUPERSEDED、不删改**；无常驻「作废」标记——「当前对话」= 最新 head 沿 `parent_turn_no` 回溯的祖先链（派生，不落库）。旧分支随时可按 turn_no 再次 rollback 继续。
- 复合主键 `(conversation_id, turn_no)`。`turn_no` 由唯一发号器 `agent_conversation.turn_count` 分配；**fork 行也是新 turn_no**，主键不冲突（发号器连续递增，禁止回跳、不加负数）。schema 校验：fork 行与源头轮可并存（同 conversation 既有「旧分支轮」也有「fork 新轮」）。
- 列名沿用 snake_case 数据库契约：`parent_turn_no`（对应 LangGraph `parent_checkpoint_id`）、`snapshot_source`（对应 `metadata.source`）、`snapshot_ts`（ISO8601，对应 `metadata.ts`）。前端 API 走 camelCase alias，`by_alias=True`。
- 测试铁律：`AGENT_TEST_MYSQL=1` 集成测试连不上就 skip（环境问题不制造假红）；其余测试用 fakes 替身，不连库。
- Python 版本：3.12；测试命令 `.venv/Scripts/python -m pytest`（Windows）。
- 每任务独立可测可提交，遵循「失败测试 → 实现 → 通过 → commit」飞轮。

## Review Focus

以下五类输入/失败模式是 spec 未显式写、但最可能咬人的，各配一条测试固定在归属任务：

1. **复合主键已有一行时，同轮再次 INSERT 必须被数据库兜底拒绝**（不该被 Python 层吞掉或静默覆盖）——Task 1 `test_duplicate_snapshot_turn_raises`。
2. **回滚后同一 conversation 下 fork 新轮与旧分支轮并存**，`load_context`（取最新）必须取 fork 新轮、旧分支轮也能单独按 turn_no 读——Task 3 `test_rollback_to_forks_and_keeps_old_branch`。
3. **rollback 到不存在或当前轮必须报错**而非半截写库（幂等防重）——Task 3 `test_rollback_unknown_turn_raises` / `test_rollback_to_current_turn_raises`。
4. **rollback/fork 后旧分支的轮次仍在库里，可按 turn_no 再 fork 继续**；而 `load_turns`（会话历史）只返回当前 head 沿 `parent_turn_no` 的祖先链（对话面只显示活跃线）——Task 3 `test_fork_from_old_branch_remains_usable` / Task 4 `test_load_turns_follows_head_lineage`。
5. **Redis 快照必须随 rollback 刷新到 fork head**（而非仍是 rollback 前的旧 head，否则下一问会从被分叉掉的状态继续）——Task 4 `test_rollback_refreshes_redis`。

---

### Task 1: `agent_context` 复合主键 + Alembic 0003 迁移

**Files:**
- Modify: `app/store/orm.py:122-136`（`ContextSnapshot`）
- Create: `alembic/versions/0003_context_checkpoint_chain.py`
- Test: `tests/test_persistence.py`（追加）

**Interfaces:**
- Consumes: 现有 `ContextSnapshot` 覆盖写形态（orm.py:122-136）、0001 建表 SQL（0001_init_agent_tables.py:89-101）。
- Produces: `ContextSnapshot` 新列 `turn_no`、`parent_turn_no`、`snapshot_source`、`snapshot_ts`；复合主键 `(conversation_id, turn_no)` 类 `PrimaryKeyConstraint`；Alembic 0003 迁移把 `agent_context` 重建为链式表。

- [ ] **Step 1: 写必败测试 —— 同一会话表里能存每轮一行**

在 `tests/test_persistence.py` 追加（沿用 `repo` fixture 与 `_USER_ID`、`_PROJECT_ID` 常量）：

```python
async def test_context_table_stores_one_row_per_turn(repo):
    cid = f"c_test_{uuid.uuid4().hex[:8]}"
    # 同一会话直接向快照表插 turn 1、turn 2 两行 —— 旧表 PK=conversation_id 只放得下一行
    from sqlalchemy import select
    async with repo._db.session() as s:
        async with s.begin():
            # FK：快照行引用 agent_conversation，必须先建会话行再插快照
            s.add(Conversation(id=cid, user_id=_USER_ID, project_id=_PROJECT_ID, turn_count=0))
            s.add(ContextSnapshot(
                conversation_id=cid, turn_no=1, user_id=_USER_ID,
                project_id=_PROJECT_ID, parent_turn_no=None,
                snapshot_source="input", snapshot_ts="2026-12-15T00:00:00+00:00",
                state_json={"n": 1},
            ))
            s.add(ContextSnapshot(
                conversation_id=cid, turn_no=2, user_id=_USER_ID,
                project_id=_PROJECT_ID, parent_turn_no=1,
                snapshot_source="loop", snapshot_ts="2026-12-15T00:00:01+00:00",
                state_json={"n": 2},
            ))
        rows = (await s.execute(
            select(ContextSnapshot.state_json).where(ContextSnapshot.conversation_id == cid)
        )).scalars().all()
    assert len(rows) == 2
```

Expected: 迁移前 FAIL（IntegrityError：旧表 PK 是 `conversation_id`，第二行同 cid 插不进去）。这是 Task 1 的红 → 绿 的唯一正确方向：**新版是「每轮多行」而不是「依旧一行」**。

- [ ] **Step 2: 写回归测试 —— 同轮重复 INSERT 仍被拒**

同一测试文件追加（断言的是**不回归**：复合主键对「同轮再来一行」仍要拒绝）：

```python
async def test_duplicate_snapshot_turn_raises(repo):
    cid = f"c_test_{uuid.uuid4().hex[:8]}"
    async with repo._db.session() as s:
        async with s.begin():
            # FK：先建会话行
            s.add(Conversation(id=cid, user_id=_USER_ID, project_id=_PROJECT_ID, turn_count=0))
            s.add(ContextSnapshot(
                conversation_id=cid, turn_no=5, user_id=_USER_ID,
                project_id=_PROJECT_ID, parent_turn_no=None,
                snapshot_source="loop", snapshot_ts="2026-12-15T00:00:00+00:00",
                state_json={"n": 1},
            ))
            with pytest.raises(Exception):    # IntegrityError
                s.add(ContextSnapshot(
                    conversation_id=cid, turn_no=5, user_id=_USER_ID,
                    project_id=_PROJECT_ID, parent_turn_no=None,
                    snapshot_source="loop", snapshot_ts="2026-12-15T00:00:01+00:00",
                    state_json={"n": 2},
                ))
```

Expected: 迁移前 FAIL（旧表同 cid 才 PK 冲突，turn_no 不同反而放行 → `pytest.raises` 捕获不到）；迁移后 PASS（复合主键拒绝同轮重复）。

- [ ] **Step 3: 运行两个测试确认它们现在红**

Run: `AGENT_TEST_MYSQL=1 .venv/Scripts/python -m pytest tests/test_persistence.py::test_context_table_stores_one_row_per_turn tests/test_persistence.py::test_duplicate_snapshot_turn_raises -v`
Expected: 两个都 FAIL（前者 IntegrityError，后者 `pytest.raises` 未触发）。红是预期。

- [ ] **Step 4: 改 `app/store/orm.py` `ContextSnapshot` 为链式表**

`ContextSnapshot`（orm.py:122-136）改为（`PrimaryKeyConstraint` 需补进 orm.py 的 `from sqlalchemy import (...)`，现在只 import 了 `UniqueConstraint`）：

```python
class ContextSnapshot(Base):
    __tablename__ = "agent_context"

    conversation_id: Mapped[str] = mapped_column(String(64), ForeignKey("agent_conversation.id", ondelete="CASCADE"), nullable=False)
    turn_no: Mapped[int] = mapped_column(Integer, nullable=False)
    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    project_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    parent_turn_no: Mapped[int | None] = mapped_column(Integer, nullable=True)  # NULL = 源头轮
    snapshot_source: Mapped[str] = mapped_column(String(16), nullable=False, default="input")
    snapshot_ts: Mapped[str] = mapped_column(String(32), nullable=False)  # ISO8601
    state_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    model_version: Mapped[int] = mapped_column(Integer, nullable=False, default=2)

    __table_args__ = (
        PrimaryKeyConstraint("conversation_id", "turn_no", name="pk_agent_context_conv_turn"),
        Index("idx_agent_context_owner", "user_id", "project_id", "turn_no"),
    )
```

去掉 `updated_at`（每轮一行，以 `snapshot_ts` 记录时刻）。

- [ ] **Step 5: 建 Alembic 0003 迁移：重建 `agent_context` 为链式表**

创建 `alembic/versions/0003_context_checkpoint_chain.py`，revision="0003"，down_revision="0002"。upgrade：`op.drop_table("agent_context")` 后 `op.create_table("agent_context", ...)`（列与 orm.py 新模型一致，含 PrimaryKeyConstraint `(conversation_id, turn_no)`、Index、FK CASCADE、server_default 只给 `snapshot_source`/`model_version`）。downgrade：drop 后重建 0001 的旧四列形态。
**旧数据直接删**：不 SELECT、不迁移、不备份。

- [ ] **Step 6: 跑迁移**

Run: `.venv/Scripts/python -m alembic upgrade head`
Expected: `agent_context` 表重建为含 `turn_no`/`parent_turn_no`/`snapshot_source`/`snapshot_ts` 的四列以上新表（空表）。

- [ ] **Step 7: 跑两个新测试确认绿**

Run: `AGENT_TEST_MYSQL=1 .venv/Scripts/python -m pytest tests/test_persistence.py::test_context_table_stores_one_row_per_turn tests/test_persistence.py::test_duplicate_snapshot_turn_raises -v`
Expected: 两个都 PASS（前者 2 行、后者捕获 IntegrityError）。

⚠️ **本任务结束时 `test_turn_no_is_contiguous_and_context_round_trips` 等既有测试仍红**——`commit_turn` 里的 `s.get(ContextSnapshot, cid)` 对复合主键实体非法，是预期中间态，Task 2 一并修复。

- [ ] **Step 8: Commit**

```bash
git add app/store/orm.py alembic/versions/0003_context_checkpoint_chain.py tests/test_persistence.py
git commit -m "feat(store): agent_context 改每轮一行复合主键 + parent 链
Co-Authored-By: Claude Code <noreply@anthropic.com>"
```

---

### Task 2: `conversation_repo` 读写路径改 chain 形态

**Files:**
- Modify: `app/store/conversation_repo.py`
  - `commit_turn`（197-267）：覆盖写区块（251-265）→ INSERT 新行
  - `load_context`（47-67）：`get(PK)` 单行 → 最新一行
  - 新增 `load_snapshot(user_id, project_id, conversation_id, turn_no)` / `list_snapshots(conversation_id, before, limit)`
- Test: `tests/test_persistence.py`

**Interfaces:**
- Consumes: Task 1 的 `ContextSnapshot` 新模型（`turn_no`/`parent_turn_no`/`snapshot_source`/`snapshot_ts`）。
- Produces:
  - `ConversationRepo.commit_turn(ctx, user_id, project_id) -> int` —— 语义不变，内部改为 INSERT 新快照行；`parent_turn_no` = 当前最新快照的 turn_no（无则 NULL）；`snapshot_source` = `"input"`（首轮）/`"loop"`（普通轮）；`snapshot_ts` = `datetime.now(timezone.utc).isoformat()`。
  - ⚠️ 本任务**一并修复** Task 1 遗留的中间态红：`commit_turn` 里 `s.get(ContextSnapshot, ctx.conversation_id)`（单独 PK 查询）删除，改用「查当前最新快照 turn_no」的 SQL——这正是本任务 Step 4 的内容。跑到本任务 Step 6 之后，`test_persistence.py` 全量应重新全绿。
  - `load_context(user_id, project_id, conversation_id) -> AgentContext | None` —— 读 `WHERE conversation_id=? AND user_id=? AND project_id=? ORDER BY turn_no DESC LIMIT 1`。
  - `load_snapshot(user_id, project_id, conversation_id, turn_no) -> AgentContext | None`（读任意轮）。
  - `list_snapshots(conversation_id, *, before: int | None = None, limit: int = 50) -> list[ContextSnapshot]`（`ORDER BY turn_no DESC`，`before` → `WHERE turn_no < ?`）。

- [ ] **Step 1: 写必败测试 —— 多次 commit 产生每轮一行、读最新返回最后轮**

在 `tests/test_persistence.py` 追加：

```python
async def test_commit_appends_snapshot_row_and_loads_latest(repo):
    cid = f"c_test_{uuid.uuid4().hex[:8]}"
    ctx = _ctx(cid)
    for i, q in enumerate(["问题一", "问题二", "问题三"], start=1):
        ctx.begin_turn(q); ctx.append_answer(f"答{i}"); ctx.finish_turn("OK", 1)
        assert await repo.commit_turn(ctx, _USER_ID, _PROJECT_ID) == i

    loaded = await repo.load_context(_USER_ID, _PROJECT_ID, cid)
    assert loaded is not None and loaded.budget.turns == 3
    users = [m.content for m in loaded.messages if m.role.value == "user"]
    assert users == ["问题一", "问题二", "问题三"]

    # 任意轮可单独读（时间旅行的读侧）
    snap2 = await repo.load_snapshot(_USER_ID, _PROJECT_ID, cid, 2)
    assert snap2 is not None
    assert [m.content for m in snap2.messages if m.role.value == "user"] == ["问题一", "问题二"]
    assert await repo.load_snapshot(_USER_ID, _PROJECT_ID, cid, 99) is None
```

Expected: FAIL —— 测试体里 `repo.load_snapshot(_USER_ID, _PROJECT_ID, cid, 2)` 抛 AttributeError（方法未定义）。

- [ ] **Step 2: 实现 `load_snapshot`**

在 `conversation_repo.py` 的「读」区（`load_context` 之后）实现：

```python
async def load_snapshot(
    self, user_id: int, project_id: int, conversation_id: str, turn_no: int
) -> AgentContext | None:
```

列过滤 + `WHERE turn_no = ?`，反序列化逻辑与 `load_context` 共用（抽 `_deserialize_snapshot(row)` helper，`load_context` 也调它）。

- [ ] **Step 3: 实现 `list_snapshots`**

```python
async def list_snapshots(
    self, conversation_id: str, *, before: int | None = None, limit: int = 50
) -> list[ContextSnapshot]:
```

`WHERE conversation_id = ?`，`before` 非空加 `turn_no < ?`，`ORDER BY turn_no DESC LIMIT ?`。

- [ ] **Step 4: 改 `commit_turn` 覆盖写为 INSERT**

`commit_turn`（251-265）的 `snap = await s.get(...)` + 覆盖分支，替换为：在事务内（发号后、`state` 序列化后）查当前最新快照 `turn_no`（复用 `list_snapshots` 的查询，`LIMIT 1`），然后：

```python
s.add(ContextSnapshot(
    conversation_id=ctx.conversation_id,
    turn_no=turn_no,
    user_id=user_id, project_id=project_id,
    parent_turn_no=latest_turn_no,          # None 当首轮
    snapshot_source="input" if latest_turn_no is None else "loop",
    snapshot_ts=datetime.now(timezone.utc).isoformat(),
    state_json=state, model_version=ctx.version,
))
```

去掉 `snap.user_id != user_id → ConversationForbidden` 的跨租户检查（新行为 INSERT，租户过滤已由上层 `load_or_none` 的 SQL 承担；`ConversationForbidden` 在 `conv` 校验处仍在）。

- [ ] **Step 5: 改 `load_context` 为最新一行**

`load_context` 的 `select(ContextSnapshot.state_json).where(conversation+user+project)` 改为 `.order_by(ContextSnapshot.turn_no.desc()).limit(1)`。

- [ ] **Step 6: 跑全部减少测试**

Run: `AGENT_TEST_MYSQL=1 .venv/Scripts/python -m pytest tests/ -m "not require_java" -k persistence -v`
Expected: `test_commit_appends_snapshot_row_and_loads_latest` 通过，且既有 `test_turn_no_is_contiguous_and_context_round_trips` 仍绿。

- [ ] **Step 7: Commit**

```bash
git add app/store/conversation_repo.py tests/test_persistence.py
git commit -m "feat(store): commit_turn 按轮 INSERT 快照，load_context 取最新一行
Co-Authored-By: Claude Code <noreply@anthropic.com>"
```

---

### Task 3: 任意轮回滚 —— `rollback_to`（fork 语义，保留旧分支）

**Files:**
- Modify: `app/store/conversation_repo.py`（写区加 `rollback_to`）
- Test: `tests/test_persistence.py`

**Interfaces:**
- Consumes: Task 2 的 `load_snapshot` / `commit_turn` 内部 INSERT 逻辑、`ConversationForbidden`。
- Produces:
  - `ConversationRepo.rollback_to(user_id, project_id, conversation_id, target_turn_no) -> AgentContext`：读目标轮快照 → 反序列化 → 覆盖 `ctx`（清空 `ctx.turn` 产物，保留 messages/focus/viewport/budget）→ 在**一个事务内**新 INSERT 一行 fork 快照（`snapshot_source="fork"`，`snapshot_ts` 新时刻，`turn_no` 由发号器分配、`parent_turn_no`=target_turn_no）→ 返回新 ctx。**旧分支的快照与 `agent_turn` 流水原样保留，不改任何 status、不标 SUPERSEDED、不删改**（LangGraph time travel：每次从旧点继续都是新长分支；旧分支随时可再被指定为 target 继续）。
  - 回合级语义：`target_turn_no <= 0`、`target_turn_no` 不存在（`load_snapshot` 为 None）、`target_turn_no == 当前最新 turn_no` → 抛 `RollbackError`（`RollbackError(Exception)` 定义在 `conversation_repo.py` 顶部、与 `ConversationForbidden` 同族，带 `.reason` 区分 `"invalid_turn"`/`"unknown_turn"`/`"is_current"`——API 层按 `.reason` 映射错误码）。校验必须在任何 INSERT 之前完成——校验失败绝不留半截 fork 行。

- [ ] **Step 1: 写必败测试 —— rollback 保留旧分支、新 fork 行成为 head**

在 `tests/test_persistence.py` 追加：

```python
async def test_rollback_to_forks_and_keeps_old_branch(repo):
    cid = f"c_test_{uuid.uuid4().hex[:8]}"
    ctx = _ctx(cid)
    for q in ["问题一", "问题二", "问题三"]:
        ctx.begin_turn(q); ctx.append_answer(f"答: {q}"); ctx.finish_turn("OK", 1)
        await repo.commit_turn(ctx, _USER_ID, _PROJECT_ID)
    # 回滚到第 2 轮
    fork = await repo.rollback_to(_USER_ID, _PROJECT_ID, cid, 2)
    assert fork.budget.turns == 4                     # 新 fork 行拿新 turn_no
    assert fork.messages[-1].content == "答: 问题二"    # 状态还原到第 2 轮轮末
    # 旧分支第 3 轮快照仍在（LangGraph time travel 语义：不删历史）
    snap3 = await repo.load_snapshot(_USER_ID, _PROJECT_ID, cid, 3)
    assert snap3 is not None
    assert snap3.budget.turns == 3
    # 最新 head 是 fork 行
    latest = await repo.load_context(_USER_ID, _PROJECT_ID, cid)
    assert latest.budget.turns == 4
    assert [m.content for m in latest.messages if m.role.value == "user"] == ["问题一", "问题二"]
```

Expected: FAIL —— `rollback_to` 未定义。

- [ ] **Step 2: 写必败测试 —— 非法目标轮报错**

在 `tests/test_persistence.py` 追加（文件顶部 import 补 `RollbackError`：`from app.store.conversation_repo import ConversationRepo, RollbackError`）：

```python
async def test_rollback_unknown_turn_raises(repo):
    cid = f"c_test_{uuid.uuid4().hex[:8]}"
    ctx = _ctx(cid)
    ctx.begin_turn("一问"); ctx.finish_turn("OK", 1)
    await repo.commit_turn(ctx, _USER_ID, _PROJECT_ID)
    with pytest.raises(RollbackError) as exc:
        await repo.rollback_to(_USER_ID, _PROJECT_ID, cid, 7)
    assert exc.value.reason == "unknown_turn"

async def test_rollback_to_current_turn_raises(repo):
    cid = f"c_test_{uuid.uuid4().hex[:8]}"
    ctx = _ctx(cid)
    for i in range(2):
        ctx.begin_turn(f"q{i}"); ctx.finish_turn("OK", 1)
        await repo.commit_turn(ctx, _USER_ID, _PROJECT_ID)
    with pytest.raises(RollbackError) as exc:
        await repo.rollback_to(_USER_ID, _PROJECT_ID, cid, 2)  # 回退对象就是当前 → 幂等防重
    assert exc.value.reason == "is_current"
```

Expected: FAIL —— `rollback_to` 未定义。

- [ ] **Step 3: 写必败测试 —— 旧分支保留且能再作为 target 继续（LangGraph：旧分支不删不死）**

在 `tests/test_persistence.py` 追加：

```python
async def test_fork_from_old_branch_remains_usable(repo):
    cid = f"c_test_{uuid.uuid4().hex[:8]}"
    ctx = _ctx(cid)
    for q in ["问题一", "问题二", "问题三"]:
        ctx.begin_turn(q); ctx.append_answer(f"答: {q}"); ctx.finish_turn("OK", 1)
        await repo.commit_turn(ctx, _USER_ID, _PROJECT_ID)

    # 从第 1 轮 fork 新分支（新 head = turn 4，parent=1）
    fork1 = await repo.rollback_to(_USER_ID, _PROJECT_ID, cid, 1)
    assert fork1.budget.turns == 4
    # 在新分支上继续一问 → turn 5（parent=4）
    fork1.begin_turn("新分支问题"); fork1.append_answer("新分支答"); fork1.finish_turn("OK", 1)
    assert await repo.commit_turn(fork1, _USER_ID, _PROJECT_ID) == 5

    # 旧分支还在：从旧分支第 3 轮再 fork → turn 6（parent=3）
    fork2 = await repo.rollback_to(_USER_ID, _PROJECT_ID, cid, 3)
    assert fork2.budget.turns == 6
    assert fork2.messages[-1].content == "答: 问题三"     # 状态回到旧分支第 3 轮末
    # 两条线（旧 1-2-3、新 1-4-5、再 fork 1-2-3-6）的快照全在
    assert await repo.load_snapshot(_USER_ID, _PROJECT_ID, cid, 4) is not None
    assert await repo.load_snapshot(_USER_ID, _PROJECT_ID, cid, 5) is not None
    latest = await repo.load_context(_USER_ID, _PROJECT_ID, cid)
    assert latest.budget.turns == 6
```

Expected: FAIL —— `rollback_to` 未定义。

- [ ] **Step 4: 抽 `_persist_round` 共用发号块**

把 `commit_turn` 里「锁会话行 + 发号 + 插 Turn + 插 ContextSnapshot」整段（conversation_repo.py:207-266 的 if/else 与尾部）抽成私有 helper，`commit_turn` 变薄、只保留 payload 构建：

```python
async def _persist_round(
    self, ctx: AgentContext, user_id: int, project_id: int, *,
    insert_turn: bool, payload: dict[str, Any] | None, source: str,
    parent_turn_no: int | None,
) -> int:
    """锁会话行 → 发号 → (可选)插 agent_turn → 插快照行。返回新 turn_no。"""
```

`insert_turn=True`（`commit_turn`）时 `payload` 必传、插 Turn 行；`insert_turn=False`（`rollback_to`）时 `payload=None`、不插 Turn 行。租户校验（`ConversationForbidden`）留在 helper 内（它持有 conv 行）。`commit_turn` 调它为 `source="input"/"loop"`（首轮无 parent 取 None，否则取当前最新快照 turn_no）。

**保留原实现的关键顺序**：发号之后、`ctx.model_dump` 序列化**之前**回填 `ctx.user_id = user_id` 与 `ctx.budget.turns = turn_no`（fork 路径同样适用）——快照里的这两项是下一次 load 的权威值。

- [ ] **Step 5: 定义 `RollbackError` 并实现 `rollback_to`**

在 `conversation_repo.py` 顶部、`ConversationForbidden`（:31）旁定义：

```python
class RollbackError(Exception):
    """回滚目标非法。`.reason` 区分 invalid_turn / unknown_turn / is_current。"""
    def __init__(self, target_turn_no: int, *, reason: str) -> None:
        super().__init__(f"rollback to turn {target_turn_no}: {reason}")
        self.reason = reason
```

```python
async def rollback_to(
    self, user_id: int, project_id: int, conversation_id: str, target_turn_no: int
) -> AgentContext:
```

主体（全部包在一个事务里，任何一步失败整体回滚）：
1. 校验：`target_turn_no <= 0` → 抛 `RollbackError(reason="invalid_turn")`；`target_turn_no == latest`（`latest = await self.load_turn_count(user_id, project_id, conversation_id)`，该查询天然按 user/project 过滤）→ 抛 `RollbackError(reason="is_current")`。校验必须在任何 INSERT 之前。
2. `load_snapshot(user_id, project_id, conversation_id, target_turn_no)` → `None`（覆盖 `target_turn_no > latest` 或目标轮不存在/非本租户）→ 抛 `RollbackError(reason="unknown_turn")`；否则反序列化目标轮状态。
3. 用「目标轮状态」构造 `$` 返回用的 ctx 对象：把 state 倒回 `ctx.messages`（截到目标轮轮末）、`focus`/`focus_stack`/`method_uid`/`viewport`/`budget` 还原，`ctx.turn = TurnArtifacts()`（本轮产物清空、不插流水）、`ctx.turn_start = len(ctx.messages)`（对齐消费侧）。
4. 调 `_persist_round(insert_turn=False, source="fork", parent_turn_no=target_turn_no)`——发号器发新 `turn_no`、快照行 INSERT，`parent_turn_no` 指向目标轮。这就是 fork：老分支第 3 轮 turn_no=3 保留，fork 新轮占 turn_no=4，主键 `(cid, 4)` 与 `(cid, 3)` 并存。**不 UPDATE 任何 `agent_turn.status`**（旧分支流水原样保留；活跃线由 Task 4 的 `load_turns` 沿 parent 链派生）。
5. 返回带新 `turn_no` 的 ctx（`ctx.budget.turns = turn_no`）。

**关键语义**：fork 的 ctx **本轮不插 `agent_turn` 流水行**（它代表「回到历史状态」的动作，不是新一问），但**快照行必须 INSERT** 并拿新 turn_no。旧分支（快照 + 流水）原封不动留在库里，之后任意时刻都可以把旧分支的某一轮再当作 `target_turn_no` 调 `rollback_to` 继续（等价于 LangGraph 再次用旧 `checkpoint_id` 继续）。若需要在当前 fork 上继续，由上层 `/ask` 在返回的 fork ctx 上继续（下一问自然 INSERT 下一个 turn_no）。

- [ ] **Step 6: 跑测试**

Run: `AGENT_TEST_MYSQL=1 .venv/Scripts/python -m pytest tests/test_persistence.py -v`
Expected: 全部通过（含 Task 1/2 回归）。

- [ ] **Step 7: Commit**

```bash
git add app/store/conversation_repo.py tests/test_persistence.py
git commit -m "feat(store): rollback_to 任意轮 fork 保留旧分支
Co-Authored-By: Claude Code <noreply@anthropic.com>"
```

---

### Task 4: `ConversationStore` 门面 + rollback API + 「活跃对话线」= head 祖先链

**Files:**
- Modify: `app/store/conversation_store.py`（加 `rollback()` 门面）
- Modify: `app/store/conversation_repo.py`（`load_turns` 按 head 祖先链过滤 + 私有 `_active_turn_nos`）
- Modify: `app/api/agent.py`（加 `POST /conversations/{id}/rollback` 端点）
- Test: `tests/test_conversations.py`（API 面；`FakeConversationStore` 定义于本文件 22-56，文件内局部）
- Test: `tests/test_persistence.py`（`test_rollback_refreshes_redis`、`test_load_turns_follows_head_lineage`）

**Interfaces:**
- Consumes: Task 3 的 `repo.rollback_to` / `RollbackError`；Task 2 的 `ContextSnapshot`。
- Produces:
  - `ConversationStore.rollback(user_id, project_id, conversation_id, target_turn_no) -> AgentContext`：只调 repo → 成功后 `self._redis.save(ctx)` 回填热缓存 → 返回；repo 抛 `RollbackError` → 透传（API 层按 `.reason` 映射码）。语义 = LangGraph time travel fork：`target_turn_no` 可以是**任意已有快照的轮号**（含旧分支的轮）——「从旧分支某轮继续」走同一个入口。
  - `POST /internal/agent/conversations/{conversation_id}/rollback`，body `{userId, projectId, targetTurnNo}`，200 `{conversationId, turnCount, revertedTo, messages}`（`revertedTo`=目标轮回显，`messages`=还原后的对话面 users 消息列表），400 `{error: "ROLLBACK_INVALID_TURN"/"ROLLBACK_UNKNOWN_TURN"/"ROLLBACK_IS_CURRENT"}`。
  - `ConversationRepo.load_turns(user_id, project_id, conversation_id) -> list[Turn]`：**只返回当前 head 沿 `parent_turn_no` 回溯的祖先链上的轮次**（派生，不查 status）——`/messages` 的活跃对话线；无快照时退化为原全量查询。新增私有 `_active_turn_nos(conversation_id) -> set[int]`。

- [ ] **Step 1: 写必败测试 —— API 形状 + 回滚后对话面只显示 head 祖先链**

在 `tests/test_conversations.py` 追加（沿用 FakeConversationStore / fixture，`_PROJECT_ID`/`_USER_ID`/`_H` 已定义）：

```python
def test_rollback_returns_forked_state(client, store):
    store.turns = [                          # 3 轮历史
        SimpleNamespace(question="q1", answer_message="a1", turn_no=1,
                        headline=None, sections_json=[], citations_json=[], steps_json=[],
                        intent=None, confidence=0.9, graph_rev=0, latency_ms=10, created_at=datetime(2026,11,6,10,0,0)),
        SimpleNamespace(question="q2", answer_message="a2", turn_no=2,
                        headline=None, sections_json=[], citations_json=[], steps_json=[],
                        intent=None, confidence=0.9, graph_rev=0, latency_ms=10, created_at=datetime(2026,11,6,10,1,0)),
        SimpleNamespace(question="q3", answer_message="a3", turn_no=3,
                        headline=None, sections_json=[], citations_json=[], steps_json=[],
                        intent=None, confidence=0.9, graph_rev=0, latency_ms=10, created_at=datetime(2026,11,6,10,2,0)),
    ]
    # 依赖 FakeConversationStore 的 rollback 替身（见 Step 8）：线性历史里把活跃线截到 target 往前
    body = client.post(
        f"/internal/agent/conversations/{store.conversation_id}/rollback",
        headers=_H,
        json={"userId": _USER_ID, "projectId": _PROJECT_ID, "targetTurnNo": 1},
    )
    assert body.status_code == 200
    assert body.json()["revertedTo"] == 1           # 端点回显目标轮

    # 活跃线 = head 祖先链：回滚到第 1 轮后只剩第 1 轮；旧分支第 2/3 轮不进 /messages
    turns = client.get(
        "/internal/agent/conversations/c_a/messages",
        headers=_H, params={"userId": _USER_ID, "projectId": _PROJECT_ID},
    ).json()["messages"]
    stories = [(t["role"], t["text"]) for t in turns if t["role"] == "agent"]
    assert ("agent", "a1") in stories
    assert ("agent", "a3") not in stories
```

先按 Step 8 补 `FakeConversationStore`（`conversation_id="c_a"`、`rollback` 替身、`load_turns` 按 `active_turn_nos` 过滤），再运行本测试：API 端点未定义 → FAIL。

- [ ] **Step 2: 写必败测试 —— rollback 后 Redis 已刷新（Review Focus #5）**

在 `tests/test_persistence.py` 追加（`tests/fakes.py` 的 `FakeContextStore` 当 Redis 层，不连真 Redis）：

```python
from fakes import FakeContextStore            # 与 tests/ 其他测试文件风格一致，加到文件头

async def test_rollback_refreshes_redis(repo):
    cid = f"c_test_{uuid.uuid4().hex[:8]}"
    ctx = _ctx(cid)
    for q in ["问题一", "问题二", "问题三"]:
        ctx.begin_turn(q); ctx.append_answer(f"答: {q}"); ctx.finish_turn("OK", 1)
        await repo.commit_turn(ctx, _USER_ID, _PROJECT_ID)

    # Redis 层用假 ContextStore；塞一个 rollback 前的旧 ctx（第 1 轮末）模拟不同步
    cs = FakeContextStore()
    stale = await repo.load_snapshot(_USER_ID, _PROJECT_ID, cid, 1)
    assert stale is not None                  # 第 1 轮快照存在
    await cs.save(stale)
    assert cs.peek(_PROJECT_ID, cid).budget.turns == 1   # Redis 此刻是旧 head

    from app.store.conversation_store import ConversationStore
    store = ConversationStore(context_store=cs, repo=repo)   # 参数名见 conversation_store.py:25
    forked = await store.rollback(_USER_ID, _PROJECT_ID, cid, 1)
    assert forked.budget.turns == 4           # 新 fork 行拿新 turn_no
    got = await cs.load_or_none(_USER_ID, _PROJECT_ID, cid)
    assert got is not None and got.budget.turns == 4   # Redis 已是 fork head，不再是 stale
```

Expected: FAIL —— `ConversationStore.rollback` 不存在。

- [ ] **Step 3: 写必败测试 —— `load_turns` 只返回当前 head 的 parent 祖先链**

在 `tests/test_persistence.py` 追加（文件顶部 import 补 `Turn`：`from app.store.orm import Conversation, Turn`）：

```python
async def test_load_turns_follows_head_lineage(repo):
    cid = f"c_test_{uuid.uuid4().hex[:8]}"
    ctx = _ctx(cid)
    for q in ["问题一", "问题二", "问题三"]:
        ctx.begin_turn(q); ctx.append_answer(f"答: {q}"); ctx.finish_turn("OK", 1)
        await repo.commit_turn(ctx, _USER_ID, _PROJECT_ID)

    fork = await repo.rollback_to(_USER_ID, _PROJECT_ID, cid, 1)    # head=4, parent=1
    fork.begin_turn("新分支问题"); fork.append_answer("新分支答"); fork.finish_turn("OK", 1)
    await repo.commit_turn(fork, _USER_ID, _PROJECT_ID)            # turn 5, parent=4

    turns = await repo.load_turns(_USER_ID, _PROJECT_ID, cid)
    assert [t.turn_no for t in turns] == [1, 5]     # 活跃线：1 → fork 4 → 5

    # 旧分支流水仍在库（没删、没改 status）
    from sqlalchemy import select
    async with repo._db.session() as s:
        nos = (await s.execute(
            select(Turn.turn_no).where(Turn.conversation_id == cid).order_by(Turn.turn_no)
        )).scalars().all()
    assert list(nos) == [1, 2, 3, 5]

    # 旧分支还能继续用：从旧分支第 3 轮再 fork → head=6；活跃线变 1,2,3
    await repo.rollback_to(_USER_ID, _PROJECT_ID, cid, 3)
    turns = await repo.load_turns(_USER_ID, _PROJECT_ID, cid)
    assert [t.turn_no for t in turns] == [1, 2, 3]
```

Expected: FAIL —— `load_turns` 现在返回全部 4 条 `[1, 2, 3, 5]`，没按祖先链过滤。

- [ ] **Step 4: 改 `load_turns` 按 head 祖先链过滤**

在 `conversation_repo.py` 加私有 helper，并改 `load_turns`：

```python
async def _active_turn_nos(self, conversation_id: str) -> set[int]:
    """当前活跃线 = 最新快照沿 parent_turn_no 回溯到根收集的 turn_no 集合。"""
    async with self._db.session() as s:
        rows = (await s.execute(
            select(ContextSnapshot.turn_no, ContextSnapshot.parent_turn_no)
            .where(ContextSnapshot.conversation_id == conversation_id)
        )).all()
    parent = {int(r[0]): (int(r[1]) if r[1] is not None else None) for r in rows}
    cur = max(parent) if parent else None
    active: set[int] = set()
    while cur is not None and cur not in active and cur in parent:
        active.add(cur)
        cur = parent[cur]
    return active
```

`load_turns` 里 `active = await self._active_turn_nos(conversation_id)`；`if active:` 给原 `select(Turn)` 加 `Turn.turn_no.in_(active)`；`active` 为空（无快照的极端情况）则保持原全量查询不崩。仍按 `turn_no` 升序返回。**不按 `status` 过滤**（本方案不改 status）。

- [ ] **Step 5: 实现 `ConversationStore.rollback`**

在 `conversation_store.py` 写区加：

```python
async def rollback(
    self, user_id: int, project_id: int, conversation_id: str, target_turn_no: int
) -> AgentContext:
    ctx = await self._repo.rollback_to(user_id, project_id, conversation_id, target_turn_no)
    # 旧分支由 rollback_to 原样保留；此处只把新 head 写进 Redis 热缓存
    await self._redis.save(ctx)          # 回填热缓存：rollback 的 fork ctx 直接成为 Redis 最新
    return ctx
```

repo 抛 `RollbackError` 时透传给 API（不吞，API 按 `.reason` 映射错误码）。`FakeContextStore.save` 按 `(project_id, conversation_id)` 覆盖 `_data`，无需先 `delete` 旧值——直接 save 即完成回填。

- [ ] **Step 6: 加 `RollbackRequest` 到 `app/models/protocol.py`**

仿 `NavigateRequest`（protocol.py:52，`CamelModel`）写（`conversation_id` 走路径参数，不进 body——与 Interfaces 的 body `{userId, projectId, targetTurnNo}` 一致）：

```python
class RollbackRequest(CamelModel):
    project_id: int
    user_id: int
    target_turn_no: int
```

`CamelModel` 自动把 `target_turn_no` ↔ `targetTurnNo` 互转（JSON body 用 camel、python 属性用 snake）。

- [ ] **Step 7: 实现 POST 端点**

在 `agent.py`（`/navigate` 风格）加 `POST /conversations/{conversation_id}/rollback`：`@router.post("/conversations/{conversation_id}/rollback", dependencies=[Depends(require_internal_token)])`，函数签名 `(conversation_id: str, req: RollbackRequest, store: ConversationStore = Depends(get_context_store))`——`conversation_id` 直接取路径参数，body 只有 `userId/projectId/targetTurnNo`。校验：捕获 `RollbackError`（`app.store.conversation_repo`）按 `.reason` 映射——`invalid_turn` → 400 `ROLLBACK_INVALID_TURN`，`unknown_turn` → 400 `ROLLBACK_UNKNOWN_TURN`，`is_current` → 400 `ROLLBACK_IS_CURRENT`。成功：返回 `{conversationId, turnCount: ctx.budget.turns, revertedTo: target}` + 从 `ctx.messages` 抽 users 消息列表。**不调 LLM**（仿 navigate：参数里不放 llm 依赖，物理上禁止）。

- [ ] **Step 8: 补 `FakeConversationStore` 替身字段与 `rollback`**

注意：`FakeConversationStore` 定义在 `tests/test_conversations.py`（22-56）**文件内局部**，不在 fakes.py——Task 4 只补它。文件顶部补 `from app.models.context import AgentContext, ChatMessage, MessageRole`。给 `FakeConversationStore` 加：

```python
class FakeConversationStore:
    def __init__(self):
        ...
        self.conversation_id = "c_a"
        self.active_turn_nos = None          # None = 未回滚，全部可见（既有测试不用改）

    async def rollback(self, user_id, project_id, conversation_id, target_turn_no):
        # 假替身：线性历史里活跃线 = turn_no <= target 的轮次（真实现走 parent_turn_no 链）
        self.active_turn_nos = {t.turn_no for t in self.turns if t.turn_no <= target_turn_no}
        ctx = AgentContext(conversation_id=conversation_id, project_id=project_id, user_id=user_id)
        ctx.budget.turns = max(t.turn_no for t in self.turns) + 1   # 真实现里是新 fork 的 turn_no
        for t in self.turns:
            if t.turn_no <= target_turn_no:
                ctx.messages.append(ChatMessage(role=MessageRole.USER, content=t.question))
                ctx.messages.append(ChatMessage(role=MessageRole.ASSISTANT, content=t.answer_message))
        return ctx

    async def load_turns(self, user_id, project_id, conversation_id):
        if conversation_id != "c_a":
            return []
        if self.active_turn_nos is None:
            return self.turns
        return [t for t in self.turns if t.turn_no in self.active_turn_nos]
```

端点从返回的 `AgentContext` 取 `turnCount`/`messages` 拼响应。既有 fixture turns 没有 `turn_no`：既有测试不调 rollback、`active_turn_nos` 为 None 时 `load_turns` 直接返回原列表，所以**不用**给既有 fixture 补字段。

- [ ] **Step 9: 跑测试**

Run: `AGENT_TEST_MYSQL=1 .venv/Scripts/python -m pytest tests/test_conversations.py tests/test_persistence.py -v`
Expected: 新测试与既有全绿（`test_rollback_refreshes_redis`、`test_load_turns_follows_head_lineage` 在此通过）。

- [ ] **Step 10: Commit**

```bash
git add app/models/protocol.py app/store/conversation_store.py app/store/conversation_repo.py app/api/agent.py tests/test_conversations.py tests/test_persistence.py
git commit -m "feat(agent): rollback 端点 + ConversationStore 门面 + load_turns 按 head 祖先链过滤
Co-Authored-By: Claude Code <noreply@anthropic.com>"
```

---

### Task 5: `load_or_none` 落后即刷新——堵上「commit/rollback 之后 Redis 没写成」的读侧漂移

**Files:**
- Modify: `app/store/conversation_store.py`——`load_or_none`（42-45 Redis hit 分支）加「Redis 落后 MySQL 即用 MySQL 快照刷新」。
- Test: `tests/test_persistence.py`（`load_stale_redis_refreshes_from_mysql`，用 `fakes.FakeContextStore` 当 Redis 层）

**Interfaces:**
- Consumes: Task 2 的 `repo.load_context`（最新快照）；Task 4 的 `ConversationStore.rollback`（`/ask` 落库与回滚后都会 `_redis.save`，但偶发失败）。
- Produces: `ConversationStore.load_or_none(user_id, project_id, conversation_id) -> AgentContext | None` 行为扩展——**Redis hit 后不再直接 return**：先比 `ctx.budget.turns` 与 `repo` 最新快照 `turn_no`，Redis 落后且 MySQL 快照存在 → 用 MySQL 快照覆盖 + `_redis.save(ctx)`，再 return。无人调用的 `ContextStore.delete` 不做（YAGNI）。

- [ ] **Step 1: 写必败测试 —— Redis 落后于 MySQL 时读侧被对齐**

在 `tests/test_persistence.py` 追加（`FakeContextStore` 当 Redis 层；**不能**用真 `ContextStore`，否则读侧直接连真 Redis、测不到「落后即刷新」）：

```python
async def test_load_stale_redis_refreshes_from_mysql(repo):
    cid = f"c_test_{uuid.uuid4().hex[:8]}"
    ctx = _ctx(cid)
    for q in ["问题一", "问题二", "问题三"]:
        ctx.begin_turn(q); ctx.finish_turn("OK", 1)
        await repo.commit_turn(ctx, _USER_ID, _PROJECT_ID)

    cs = FakeContextStore()
    stale = await repo.load_snapshot(_USER_ID, _PROJECT_ID, cid, 1)   # 第 1 轮末
    assert stale is not None
    await cs.save(stale)                       # Redis 落后：只有 1 轮
    assert cs.peek(_PROJECT_ID, cid).budget.turns == 1

    from app.store.conversation_store import ConversationStore
    store = ConversationStore(context_store=cs, repo=repo)
    got = await store.load_or_none(_USER_ID, _PROJECT_ID, cid)
    assert got is not None and got.budget.turns == 3   # 对齐到 MySQL 最新 3 轮
    assert cs.peek(_PROJECT_ID, cid).budget.turns == 3   # 且回填进 Redis
```

Expected: FAIL —— `load_or_none` 现在 Redis hit 直接 return 第 1 轮，`got.budget.turns == 1`。

- [ ] **Step 2: 在 `load_or_none` 的 Redis hit 分支加「落后即刷新」**

`conversation_store.py:42-45` 现在 `if ctx is not None: return ctx`——改为（逻辑模式，实现者写正文）：

```python
ctx = await self._redis.load_or_none(user_id, project_id, conversation_id)
if ctx is not None:
    latest = await self._repo.load_context(user_id, project_id, conversation_id)
    # Redis 落后 MySQL && MySQL 快照存在 → 用 MySQL 快照覆盖并回填 Redis
    if latest is not None and latest.budget.turns > ctx.budget.turns:
        await self._redis.save(latest)
        return latest
    return ctx
```

关键点：**Redis hit 但 MySQL 快照缺失（`latest is None`）时原样 return ctx**——不因读不到快照就丢弃热缓存；只有「MySQL 有更新版本」才覆盖。

- [ ] **Step 3: 跑测试**

Run: `AGENT_TEST_MYSQL=1 .venv/Scripts/python -m pytest tests/test_persistence.py -v`
Expected: `test_load_stale_redis_refreshes_from_mysql` 通过，其余测试无回归。

- [ ] **Step 4: Commit**

```bash
git add app/store/conversation_store.py tests/test_persistence.py
git commit -m "feat(store): load_or_none Redis 落后即用 MySQL 快照刷新兜底
Co-Authored-By: Claude Code <noreply@anthropic.com>"
```

---

### Task 6: 方向文档「二」「十一」改写 + fakes 对齐 + 收尾验证

**Files:**
- Modify: `docs/superpowers/plans/2026-12-14-foundation-architecture-directions.md`
- Modify: `tests/fakes.py`（对齐新 `ContextSnapshot` 列——若替身有）
- Test: 全量 `tests/test_persistence.py` + `tests/test_conversations.py`

**Interfaces:**
- Consumes: Task 1-5 落地的最终 schema / 方法名 / API。
- Produces: 文档反映最终 schema；`ContextSnapshot` 旧引用全清。

- [ ] **Step 1: 改写「二」实现方向与「十一」定案节**

把「二」的 2026-12-15 简化口径/升级口径注释、`agent_context 不动` 段落，替换为「agent_context 每轮一行 + parent 链」最终方案；「十一」整节重写为：复合主键 `(conversation_id, turn_no)`、`parent_turn_no`/`snapshot_source`/`snapshot_ts` 三列、LangGraph 模型（时间旅行/回滚 = fork 新 head，旧分支永久保留可再指定继续；无 SUPERSEDED 状态；活跃对话线 = head 沿 `parent_turn_no` 的祖先链）、为什么不再用 agent_turn 加 4 列（快照/流水职责分离，LangGraph `checkpoints`/`writes` 同构）。

- [ ] **Step 2: 全量回归**

Run: `AGENT_TEST_MYSQL=1 .venv/Scripts/python -m pytest tests/test_persistence.py tests/test_conversations.py tests/test_memory_repo.py -v`
以及 `python -m pytest tests/ -x -q`（非 MySQL 组，确认无导入破坏）。
Expected: 全绿，无 `ContextSnapshot` 旧列名/旧读写散落的导入错误。

- [ ] **Step 3: git status 检查无遗留**

Run: `git status --short`
Expected: 无 `agent_context` 旧模型引用、无未提交的 tab/migration 残留。

- [ ] **Step 4: Commit**

```bash
git add docs/superpowers/plans/2026-12-14-foundation-architecture-directions.md tests/fakes.py
git commit -m "docs: 持久化方案改为 agent_context 链式快照 + 任意轮回滚
Co-Authored-By: Claude Code <noreply@anthropic.com>"
```