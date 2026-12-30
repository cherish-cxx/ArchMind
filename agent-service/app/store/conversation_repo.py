"""MySQL 侧的会话仓库 —— 发号、事务、级联删除（R5）。

**这里只做数据库的事**：不调 LLM、不碰 Redis、不知道意图是什么。
上层 `ConversationStore` 负责"MySQL 成功之后才写 Redis"。

## 发号

`agent_conversation.turn_count` 是唯一发号来源。整个 `commit_turn` 在一个事务里：

    锁住会话行 → turn_no = turn_count + 1 → 插 turn → 追加快照行（每轮一行）

任何一步失败都回滚，计数器也退回去 —— 所以 `turn_no` 连续、不跳号、不重号。
唯一索引 `(conversation_id, turn_no)` 是最后一道保险。
"""

import dataclasses
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import and_, delete, func, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.context import AgentContext, ChatMessage, MessageRole, TurnArtifacts
from app.store.db import Database
from app.store.memory_repo import MemoryRepo
from app.store.orm import ContextSnapshot, Conversation, Turn

logger = logging.getLogger(__name__)


_SCAN_PAGE_SIZE = 50
_PENDING = (
    Turn.memory_distilled_at.is_(None),
    Turn.status == "ACTIVE",
    Turn.outcome != "NAVIGATE",
)


def _lineage(parent: dict[int, int | None], head: int, cid: str) -> set[int] | None:
    """None 仅代表无快照的旧会话。坏链用空集拒绝读取，禁止退回全量流水。"""
    if not parent:
        return None
    active: set[int] = set()
    cur: int | None = head
    while cur is not None:
        if cur in active or cur not in parent:
            logger.warning("invalid_snapshot_chain cid=%s head=%s turn=%s", cid, head, cur)
            return set()
        active.add(cur)
        cur = parent[cur]
    return active


async def _snapshot_parents(
    s: AsyncSession, owners: list[tuple[str, int, int]]
) -> dict[str, dict[int, int | None]]:
    """一次读取整页的父指针，避免扫描时逐个拉取完整快照。"""
    parent: dict[str, dict[int, int | None]] = {cid: {} for cid, _, _ in owners}
    rows = await s.execute(
        select(ContextSnapshot.conversation_id, ContextSnapshot.turn_no,
               ContextSnapshot.parent_turn_no).where(
            tuple_(ContextSnapshot.conversation_id, ContextSnapshot.user_id,
                   ContextSnapshot.project_id).in_(owners)
        )
    )
    for cid, no, prev in rows:
        parent[cid][no] = prev
    return parent


class ConversationForbidden(Exception):
    """会话存在，但不属于这个 user + project。"""


class RollbackError(Exception):
    """回滚目标非法。`.reason` 区分 invalid_turn / unknown_turn / is_current。"""

    def __init__(self, target_turn_no: int, *, reason: str) -> None:
        super().__init__(f"rollback to turn {target_turn_no}: {reason}")
        self.reason = reason


async def _save_explicit(
    s: AsyncSession, ctx: AgentContext, user_id: int, project_id: int, turn_no: int,
) -> bool:
    """隔离可恢复的记忆错误。取消和外层事务错误由调用方处理。"""
    from app.store.profile_repo import save_explicit_profile

    draft = dataclasses.replace(
        ctx.turn.memory_draft, source_conversation_id=ctx.conversation_id,
        source_turn_no=turn_no,
    )
    try:
        async with s.begin_nested():
            saved = await save_explicit_profile(
                s, user_id, project_id, ctx.conversation_id, turn_no, ctx.turn.question,
            )
            if saved is None:
                _, action = await MemoryRepo.upsert_in_session(s, user_id, project_id, draft)
                saved = action in {"inserted", "revived"}
        return saved
    except Exception:
        if not s.is_active:
            raise
        logger.warning("显式保存失败 cid=%s turn=%s", ctx.conversation_id, turn_no, exc_info=True)
        return False


class ConversationRepo:
    def __init__(self, database: Database | None = None) -> None:
        self._db = database or Database()
        self.window_max_messages = settings.message_window_max_messages
        self.window_max_chars = settings.message_window_max_chars
        self.max_payload_bytes = settings.agent_turn_max_payload_bytes

    @property
    def database(self) -> Database:
        return self._db

    async def aclose(self) -> None:
        await self._db.aclose()

    # ==================== 读 ====================

    async def load_context(
        self, user_id: int, project_id: int, conversation_id: str
    ) -> AgentContext | None:
        """从 `agent_context.state_json` 读回最新一轮快照。租户过滤在 SQL 里，不在 Python 里。"""
        async with self._db.session() as s:
            row = (await s.execute(
                select(ContextSnapshot.state_json).where(
                    ContextSnapshot.conversation_id == conversation_id,
                    ContextSnapshot.user_id == user_id,
                    ContextSnapshot.project_id == project_id,
                ).order_by(ContextSnapshot.turn_no.desc()).limit(1)
            )).scalar_one_or_none()
        return _deserialize_snapshot(row, conversation_id)

    async def load_snapshot(
        self, user_id: int, project_id: int, conversation_id: str, turn_no: int
    ) -> AgentContext | None:
        """按 turn_no 读任意一轮快照（时间旅行的读侧）。"""
        async with self._db.session() as s:
            row = (await s.execute(
                select(ContextSnapshot.state_json).where(
                    ContextSnapshot.conversation_id == conversation_id,
                    ContextSnapshot.user_id == user_id,
                    ContextSnapshot.project_id == project_id,
                    ContextSnapshot.turn_no == turn_no,
                )
            )).scalar_one_or_none()
        return _deserialize_snapshot(row, conversation_id)

    async def list_snapshots(
        self, conversation_id: str, *, before: int | None = None, limit: int = 50
    ) -> list[ContextSnapshot]:
        """按 turn_no 倒序列出快照行；`before` 非空只取更早的轮。"""
        async with self._db.session() as s:
            stmt = select(ContextSnapshot).where(
                ContextSnapshot.conversation_id == conversation_id,
            )
            if before is not None:
                stmt = stmt.where(ContextSnapshot.turn_no < before)
            stmt = stmt.order_by(ContextSnapshot.turn_no.desc()).limit(limit)
            rows = (await s.execute(stmt)).scalars().all()
        return list(rows)

    async def load_turn_count(
        self, user_id: int, project_id: int, conversation_id: str
    ) -> int:
        async with self._db.session() as s:
            n = (await s.execute(
                select(Conversation.turn_count).where(
                    Conversation.id == conversation_id,
                    Conversation.user_id == user_id,
                    Conversation.project_id == project_id,
                )
            )).scalar_one_or_none()
        return int(n or 0)

    async def _active_turn_nos(
        self, s: AsyncSession, user_id: int, project_id: int, conversation_id: str
    ) -> set[int] | None:
        head = (await s.execute(
            select(Conversation.turn_count).where(
                Conversation.id == conversation_id,
                Conversation.user_id == user_id,
                Conversation.project_id == project_id,
            )
        )).scalar_one_or_none()
        if head is None:
            return set()
        parents = await _snapshot_parents(s, [(conversation_id, user_id, project_id)])
        return _lineage(parents[conversation_id], head, conversation_id)

    async def _branch_filter(
        self, s: AsyncSession, user_id: int, project_id: int, conversation_id: str
    ):
        active = await self._active_turn_nos(s, user_id, project_id, conversation_id)
        where = and_(Turn.conversation_id == conversation_id, Turn.user_id == user_id,
                     Turn.project_id == project_id)
        return where if active is None else and_(where, Turn.turn_no.in_(active))

    async def load_recent_messages(
        self, user_id: int, project_id: int, conversation_id: str, limit_turns: int = 8
    ) -> list[dict[str, Any]]:
        """冷加载重建窗口也先限定分支，防止损坏快照让旧路径进入下一轮。"""
        async with self._db.session() as s:
            branch = await self._branch_filter(s, user_id, project_id, conversation_id)
            rows = (await s.execute(
                select(Turn.transcript_json).where(branch, Turn.status == "ACTIVE")
                .order_by(Turn.turn_no.desc()).limit(limit_turns)
            )).scalars().all()
        return [m for chunk in reversed(rows) for m in (chunk or [])]

    async def list_conversations(
        self, user_id: int, project_id: int | None = None, limit: int = 50
    ) -> list[Conversation]:
        """会话索引页用：按最近活动倒序列出该用户的会话。

        project_id 为空时跨项目返回 —— 前端「最近会话」需要一次拿全，
        再自己按项目分组/标注项目名，避免每个项目发一次请求。
        """
        async with self._db.session() as s:
            stmt = select(Conversation).where(
                Conversation.user_id == user_id,
            )
            if project_id is not None:
                stmt = stmt.where(Conversation.project_id == project_id)
            stmt = stmt.order_by(Conversation.updated_at.desc()).limit(limit)
            rows = (await s.execute(stmt)).scalars().all()
        return list(rows)

    async def load_turns(
        self, user_id: int, project_id: int, conversation_id: str
    ) -> list[Turn]:
        """历史页按祖先链展示，消费状态不影响可见性。"""
        async with self._db.session() as s:
            branch = await self._branch_filter(s, user_id, project_id, conversation_id)
            return list((await s.execute(
                select(Turn).where(branch).order_by(Turn.turn_no)
            )).scalars())

    # ==================== 记忆蒸馏 ====================

    async def idle_conversations_for_distill(
        self, idle_minutes: int, limit: int = 10, max_age_days: int = 7
    ) -> list[tuple[str, int, int]]:
        """候选按时间和 ID 翻页。仅当前链有近期待处理问答时才占蒸馏名额。"""
        if limit <= 0:
            return []
        found: list[tuple[str, int, int]] = []
        invalid = 0
        async with self._db.session() as s:
            # 用数据库时钟统一两条时间边界。fork 没有流水，空闲计时必须看会话。
            now = (await s.execute(select(func.now()))).scalar_one()
            cutoff = now - timedelta(minutes=idle_minutes)
            floor = now - timedelta(days=max_age_days)
            recent = select(Turn.id).where(
                Turn.conversation_id == Conversation.id, Turn.user_id == Conversation.user_id,
                Turn.project_id == Conversation.project_id, *_PENDING, Turn.created_at > floor,
            ).exists()
            candidates = (
                select(Conversation.id, Conversation.user_id, Conversation.project_id,
                       Conversation.turn_count, Conversation.updated_at)
                .where(Conversation.updated_at < cutoff, recent)
                .order_by(Conversation.updated_at, Conversation.id)
                .limit(_SCAN_PAGE_SIZE)
            )
            page = candidates
            while len(found) < limit:
                rows = (await s.execute(page)).all()
                if not rows:
                    break
                owners = [(row.id, row.user_id, row.project_id) for row in rows]
                parents = await _snapshot_parents(s, owners)
                pending = {row.id: set() for row in rows}
                for cid, no in await s.execute(
                    select(Turn.conversation_id, Turn.turn_no).where(
                        tuple_(Turn.conversation_id, Turn.user_id, Turn.project_id).in_(owners),
                        *_PENDING, Turn.created_at > floor,
                    )
                ):
                    pending[cid].add(no)

                for row, owner in zip(rows, owners):
                    active = _lineage(parents[row.id], row.turn_count, row.id)
                    if active is not None and not active:
                        invalid += 1
                        continue
                    if pending[row.id] and (
                        active is None or not active.isdisjoint(pending[row.id])
                    ):
                        found.append(owner)
                        if len(found) == limit:
                            break
                if len(rows) < _SCAN_PAGE_SIZE:
                    break
                last = rows[-1]
                page = candidates.where(
                    tuple_(Conversation.updated_at, Conversation.id) > (last.updated_at, last.id)
                )
        if invalid:
            logger.warning("distill_scan invalid_chains=%d", invalid)
        return found

    async def undistilled_in_session(
        self, s: AsyncSession, user_id: int, project_id: int, conversation_id: str,
        limit: int = 30,
    ) -> list[Turn]:
        """读取与事务内复核共用此查询，先过滤当前分支再取上限。"""
        branch = await self._branch_filter(s, user_id, project_id, conversation_id)
        return list((await s.execute(
            select(Turn).where(branch, *_PENDING).order_by(Turn.turn_no).limit(limit)
        )).scalars())

    async def load_undistilled_turns(
        self, user_id: int, project_id: int, conversation_id: str, limit: int = 30
    ) -> list[Turn]:
        async with self._db.session() as s:
            return await self.undistilled_in_session(s, user_id, project_id, conversation_id, limit)

    async def mark_turns_distilled(self, ids: list[int]) -> int:
        """标记已蒸过。**只在这一轮处理完之后调用** —— 失败不标，下次重试。"""
        if not ids:
            return 0
        async with self._db.session() as s:
            async with s.begin():
                n = (await s.execute(
                    update(Turn)
                    .where(Turn.id.in_(ids))
                    .values(memory_distilled_at=func.now(3))
                )).rowcount
        return int(n or 0)

    # ==================== 写 ====================

    async def commit_turn(
        self, ctx: AgentContext, user_id: int, project_id: int
    ) -> int:
        """一轮落库。返回权威的 `turn_no`。

        失败抛异常，**由上层决定是否写 Redis**（方案 A：不写，Redis 保留上一轮）。
        """
        delta = ctx.messages[ctx.turn_start:]
        payload = build_turn_payload(ctx, delta, self.max_payload_bytes)
        return await self._persist_round(
            ctx, user_id, project_id,
            insert_turn=True, payload=payload,
            source=None, parent_turn_no=None,
        )

    async def rollback_to(
        self, user_id: int, project_id: int, conversation_id: str, target_turn_no: int
    ) -> AgentContext:
        """回滚到任意历史轮：读目标轮快照 → 复制为新 fork 行成为新 head。

        旧分支的快照与 `agent_turn` 流水原样保留，不改任何 status。校验全部在
        任何 INSERT 之前完成——失败绝不留半截 fork 行。
        """
        if target_turn_no <= 0:
            raise RollbackError(target_turn_no, reason="invalid_turn")
        latest = await self.load_turn_count(user_id, project_id, conversation_id)
        if target_turn_no == latest:
            raise RollbackError(target_turn_no, reason="is_current")
        ctx = await self.load_snapshot(user_id, project_id, conversation_id, target_turn_no)
        if ctx is None:
            raise RollbackError(target_turn_no, reason="unknown_turn")

        ctx.turn = TurnArtifacts()
        ctx.turn_start = len(ctx.messages)
        await self._persist_round(
            ctx, user_id, project_id,
            insert_turn=False, payload=None,
            source="fork", parent_turn_no=target_turn_no,
        )
        return ctx

    async def _persist_round(
        self, ctx: AgentContext, user_id: int, project_id: int, *,
        insert_turn: bool, payload: dict[str, Any] | None, source: str | None,
        parent_turn_no: int | None,
    ) -> int:
        """锁会话行 → 发号 → (可选)插 agent_turn → 插快照行。返回新 turn_no。

        `insert_turn=True`（commit_turn）：在持锁后查 `max(agent_context.turn_no)`
        派生 `parent_turn_no` 与 `snapshot_source`（无快照 → None / "input"，
        否则最新轮 / "loop"），忽略入参 `source` / `parent_turn_no`。
        `insert_turn=False`（rollback_to fork）：使用显式 `source="fork"` 与
        `parent_turn_no=target_turn_no`。
        """
        original = ctx
        if insert_turn and ctx.turn.memory_draft is not None:
            ctx = ctx.model_copy(deep=True)
        if insert_turn and payload is None:
            raise ValueError("insert_turn=True 时必须提供 payload")
        async with self._db.session() as s:
            async with s.begin():
                conv = (await s.execute(
                    select(Conversation)
                    .where(Conversation.id == ctx.conversation_id)
                    .with_for_update()
                )).scalar_one_or_none()

                if conv is not None and (
                    conv.user_id != user_id or conv.project_id != project_id
                ):
                    raise ConversationForbidden(ctx.conversation_id)

                if conv is None:
                    conv = Conversation(
                        id=ctx.conversation_id,
                        user_id=user_id,
                        project_id=project_id,
                        title=_title(ctx),
                        turn_count=0,
                        graph_rev_at_start=(payload or {}).get("graph_rev", 0),
                        status="ACTIVE",
                    )
                    s.add(conv)
                    await s.flush()          # PK 冲突会在这里炸，交给上层
                    conv.turn_count = 1
                    turn_no = 1
                else:
                    conv.turn_count += 1
                    turn_no = conv.turn_count

                if insert_turn:
                    row = Turn(
                        conversation_id=ctx.conversation_id,
                        user_id=user_id,
                        project_id=project_id,
                        turn_no=turn_no,
                        **payload,
                    )
                    s.add(row)
                    if ctx.turn.memory_draft is not None:
                        # 画像跨会话排序依赖 Turn.id，先在外层插入原回答。
                        await s.flush()
                        if await _save_explicit(s, ctx, user_id, project_id, turn_no):
                            answer = f"{ctx.turn.answer_message}\n\n（已保存：{ctx.turn.memory_draft.text}）"
                            ctx.turn.answer_message = answer
                            ctx.messages[-1].content = answer
                            final = build_turn_payload(
                                ctx, ctx.messages[ctx.turn_start:], self.max_payload_bytes,
                            )
                            for column, value in final.items():
                                setattr(row, column, value)
                    # 持锁后派生 parent：旧会话（迁移后无快照行）→ None/"input"；
                    # 并发 commit 也按已提交的最新快照链接，不会共用陈旧 parent。
                    latest_turn_no = (await s.execute(
                        select(func.max(ContextSnapshot.turn_no))
                        .where(ContextSnapshot.conversation_id == ctx.conversation_id)
                    )).scalar_one_or_none()
                    parent_turn_no = latest_turn_no
                    source = "input" if latest_turn_no is None else "loop"

                # 权威值必须在序列化**之前**回填：快照里的 user_id / budget.turns
                # 是给下一次 load 用的，晚一步就永远是上一轮的旧值。
                ctx.user_id = user_id
                ctx.budget.turns = turn_no
                state = ctx.model_dump(mode="json", by_alias=True)
                s.add(ContextSnapshot(
                    conversation_id=ctx.conversation_id,
                    turn_no=turn_no,
                    user_id=user_id, project_id=project_id,
                    parent_turn_no=parent_turn_no,
                    snapshot_source=source,
                    snapshot_ts=datetime.now(timezone.utc).isoformat(),
                    state_json=state, model_version=ctx.version,
                ))

        # 退出 begin 后才可让 API 和 Redis 看到确认。
        if original is not ctx:
            original.user_id = user_id
            original.budget.turns = turn_no
            original.turn.answer_message = ctx.turn.answer_message
            original.messages[-1].content = ctx.messages[-1].content
        return turn_no

    async def purge_project(self, project_id: int) -> int:
        """项目删除：级联清掉会话 / 流水 / 快照。返回删掉的会话数。"""
        async with self._db.session() as s:
            async with s.begin():
                n = (await s.execute(
                    select(func.count()).select_from(Conversation)
                    .where(Conversation.project_id == project_id)
                )).scalar_one()
                # FK ON DELETE CASCADE 带走 agent_turn / agent_context
                await s.execute(
                    delete(Conversation).where(Conversation.project_id == project_id)
                )
        logger.info("清掉 projectId=%s 的 %d 个会话", project_id, n)
        return int(n)

    async def mark_stale(self, project_id: int, current_rev: int) -> int:
        """重新分析后：旧 rev 的记录保留但标 STALE，不删。"""
        async with self._db.session() as s:
            async with s.begin():
                n = (await s.execute(
                    update(Turn)
                    .where(Turn.project_id == project_id, Turn.graph_rev != current_rev)
                    .values(status="STALE")
                )).rowcount
                await s.execute(
                    update(Conversation)
                    .where(Conversation.project_id == project_id,
                           Conversation.graph_rev_at_start != current_rev)
                    .values(status="STALE")
                )
        logger.info("projectId=%s 标记 %s 条旧回合为 STALE（rev=%s）", project_id, n, current_rev)
        return int(n or 0)


# ==================== 行构造 ====================


def _deserialize_snapshot(row: Any, conversation_id: str) -> AgentContext | None:
    """把 `agent_context.state_json` 反序列化成 `AgentContext`；坏了当不存在。"""
    if row is None:
        return None
    try:
        return AgentContext.model_validate(row)
    except Exception as e:  # noqa: BLE001 —— 坏了就当不存在，由上层重建
        logger.warning(
            "agent_context 反序列化失败，按不存在处理 cid=%s: %s", conversation_id, e
        )
        return None


def build_turn_payload(
    ctx: AgentContext, delta: list[ChatMessage], max_bytes: int
) -> dict[str, Any]:
    """把 `ctx.turn` + 本轮 delta 变成 `agent_turn` 的列值。

    **这是"写入路径直接从 ctx 读"的落点。**
    """
    turn = ctx.turn
    transcript = [_dump(m) for m in delta]
    tool_calls = _dump_tool_calls(turn.tool_results)
    sections = [_dump(s) for s in turn.sections]
    citations = [_dump(c) for c in turn.citations]
    ui_commands = [_dump(c) for c in turn.ui_commands]
    steps = [_dump(s) for s in turn.steps]
    graph = _dump(turn.graph)
    retrieval = _dump_retrieval(turn.retrieval)

    graph_rev = 0
    if turn.tool_results:
        graph_rev = turn.tool_results[-1].envelope.graph_rev

    payload: dict[str, Any] = {
        "transcript_json": transcript,
        "llm_calls_json": turn.llm_calls,
        "question": turn.question,
        "rewritten_query": turn.rewritten_query,
        "focus_before": turn.focus_before,
        "method_uid": turn.method_uid,
        # 六选一已删除，新行不再有意图；列保留给历史数据。
        "intent": None,
        "confidence": turn.confidence,
        "degraded": turn.degraded,
        "outcome": turn.outcome,
        "retrieval_json": retrieval,
        "tool_calls_json": tool_calls,
        "evidence_json": turn.evidence,
        "answer_message": turn.answer_message,
        "headline": turn.headline,
        "sections_json": sections,
        "citations_json": citations,
        "ui_commands_json": ui_commands,
        "graph_patch_json": graph,
        "steps_json": steps,
        "graph_rev": graph_rev,
        "latency_ms": turn.latency_ms,
        "truncated": False,
        "status": "ACTIVE",
    }
    size = _size(payload)
    if size > max_bytes:
        # 超上限：只丢工具返回的 data 体，其余（转录、引用、步骤）全部保留
        payload["tool_calls_json"] = [
            {**t, "data": None} for t in payload["tool_calls_json"]
        ]
        payload["truncated"] = True
        size = _size(payload)
        logger.warning(
            "单轮 payload 超限，已裁掉工具返回体 cid=%s turn=%s size=%s",
            ctx.conversation_id, turn.question[:30], size,
        )
    payload["payload_bytes"] = size
    return payload


def _title(ctx: AgentContext) -> str:
    for m in ctx.messages:
        if m.role is MessageRole.USER and m.content:
            return m.content.strip().replace("\n", " ")[:120]
    return "新会话"


def _size(payload: dict[str, Any]) -> int:
    blob = json.dumps(
        {k: v for k, v in payload.items() if k.endswith("_json")},
        ensure_ascii=False, default=str,
    )
    return len(blob.encode("utf-8"))


def _dump(obj: Any) -> Any:
    """Pydantic / dataclass / 基本类型 → JSON 安全结构。"""
    if obj is None:
        return None
    if hasattr(obj, "model_dump"):
        try:
            return obj.model_dump(mode="json", by_alias=True)
        except Exception:  # noqa: BLE001
            return repr(obj)
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return {k: _dump(v) for k, v in dataclasses.asdict(obj).items()}
    if isinstance(obj, (list, tuple)):
        return [_dump(x) for x in obj]
    if isinstance(obj, dict):
        return {k: _dump(v) for k, v in obj.items()}
    return obj


def _dump_retrieval(r: Any) -> dict[str, Any] | None:
    if r is None:
        return None
    return {
        "attempted": r.attempted,
        "reason": r.reason,
        "partial": r.partial,
        "candidates": [_dump(c) for c in r.candidates],
    }


def _dump_tool_calls(results: list[Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for r in results:
        env = r.envelope
        out.append({
            "tool": r.name,
            "ok": env.ok,
            "truncated": env.truncated,
            "note": env.note,
            "graphRev": env.graph_rev,
            "evidence": [_dump(e) for e in env.evidence],
            "data": _dump(env.data),
        })
    return out
