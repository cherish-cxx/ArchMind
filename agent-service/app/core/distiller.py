"""会话结算蒸馏（4A / 4B）。

一段对话空闲 30 分钟后，把它的 `agent_turn` 流水读出来，交给一个**独立的**
LLM 调用判断"下次还值得想起什么"，写成 0–3 条技术结论或长期偏好。

## 为什么是独立的 LLM 调用

回答模型写的是给用户看的话：完整、有说服力、会补全。提取需要的是相反的目标——
"这轮里有什么是下周还值得想起、且能验证的"。用同一个模型自省，会把它的措辞
习惯和错误一起固化。

## 为什么从 agent_turn 读

`ctx` 会被 `prune_window` 删掉 TOOL/RETRIEVAL，`ctx.turn` 不进快照；
`AgentResponse` 没有 evidence / rev / outcome。只有 `agent_turn` 是完整、只追加的。

## 幂等

`memory_distilled_at` 就是状态：处理成功才写，LLM 失败保持 NULL 等下次扫。
Redis 锁用于减少重复调用。MySQL 提交时再核对分支、批次和消费状态。
"""

import asyncio
import logging

import redis.asyncio

from app.config import settings
from app.core.llm import Completer, LLMError
from app.core.memory import MemoryService
from app.core.memory_extraction import build_distill_messages, parse_memories, parse_profile_updates
from app.store.conversation_repo import ConversationRepo
from app.store.distillation_repo import DistillationRepo

logger = logging.getLogger(__name__)


class MemoryDistiller:
    def __init__(
        self,
        repo: ConversationRepo,
        memory: MemoryService,
        llm: Completer,
        redis_client: redis.asyncio.Redis | None = None,
    ) -> None:
        self._repo = repo
        self._batches = DistillationRepo(repo)
        self._memory = memory
        self._llm = llm
        self._redis = redis_client or redis.asyncio.from_url(
            settings.redis_url,
            db=settings.redis_db,
            password=settings.redis_password or None,
            decode_responses=True,
        )

    async def aclose(self) -> None:
        await self._redis.aclose()

    async def run_forever(self) -> None:
        """扫描循环。未启用记忆时直接返回，不占一个后台任务。"""
        if not settings.memory_enabled:
            return
        while True:
            try:
                done = await self.distill_once()
                if done:
                    logger.info("记忆蒸馏：本轮结算了 %d 个会话", done)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 —— 扫描失败不能把服务带下去
                logger.warning("记忆蒸馏扫描失败", exc_info=True)
            await asyncio.sleep(settings.memory_scan_interval_seconds)

    async def distill_once(self) -> int:
        """扫一轮，返回成功结算的会话数。"""
        if not settings.memory_enabled:
            return 0
        sessions = await self._repo.idle_conversations_for_distill(
            settings.memory_settle_idle_minutes,
            max_age_days=settings.memory_distill_max_age_days,
        )
        done = 0
        for conversation_id, user_id, project_id in sessions:
            if not await self._acquire(conversation_id):
                continue
            try:
                if await self._distill_session(
                    conversation_id, user_id, project_id
                ):
                    done += 1
            except Exception:  # noqa: BLE001 —— 一个会话失败不该影响其它会话
                logger.warning(
                    "结算会话 %s 失败，保留待重试", conversation_id, exc_info=True
                )
            finally:
                await self._release(conversation_id)
        return done

    async def _distill_session(
        self, conversation_id: str, user_id: int, project_id: int
    ) -> bool:
        batch = await self._batches.read_batch(
            user_id, project_id, conversation_id,
            limit=settings.memory_distill_max_turns,
            idle_minutes=settings.memory_settle_idle_minutes,
        )
        if batch is None:
            return False

        if len(batch.turns) < settings.memory_settle_min_turns:
            # 未达到阈值的会话不调模型，标记跳过前也要复核这批流水。
            await self._batches.commit_batch(batch, [])
            return False

        turns = list(batch.turns)
        try:
            raw = await self._llm.complete(
                build_distill_messages(turns), json_mode=True
            )
            drafts = parse_memories(
                raw.text, turns=turns, conversation_id=conversation_id,
            )
            updates = parse_profile_updates(raw.text, turns=turns)
        except (LLMError, ValueError) as exc:
            logger.warning("蒸馏失败，保留待重试 cid=%s reason=%s",
                           conversation_id, type(exc).__name__)
            return False

        changes = await self._batches.commit_batch(batch, drafts, updates)
        if changes is None:
            logger.info("会话分支或待消费批次已变化，跳过 cid=%s", conversation_id)
            return False

        # 事务已完成，索引故障不能再被报告为整批未提交。
        try:
            await self._memory.sync_distilled(changes.rows, changes.invalidated_ids)
            await self._memory.enforce_capacity(user_id, project_id)
        except Exception:
            logger.warning("记忆已提交，索引或容量维护异常 cid=%s", conversation_id,
                           exc_info=True)
        return True

    # ── 单会话锁 ────────────────────────────────────────────────────────────

    @staticmethod
    def _lock_key(conversation_id: str) -> str:
        return f"archmind:memory:distill:{conversation_id}"

    async def _acquire(self, conversation_id: str) -> bool:
        try:
            ok = await self._redis.set(
                self._lock_key(conversation_id), "1",
                nx=True, ex=settings.memory_distill_lock_ttl,
            )
            return bool(ok)
        except Exception as e:  # noqa: BLE001
            # 拿不到锁就跳过：多副本重复蒸馏的代价是一次多余的 LLM 调用
            logger.warning("记忆蒸馏锁不可用，跳过本轮：%s", e)
            return False

    async def _release(self, conversation_id: str) -> None:
        try:
            await self._redis.delete(self._lock_key(conversation_id))
        except Exception as e:  # noqa: BLE001
            # 锁有 TTL，删不掉最多等十分钟
            logger.warning("释放记忆蒸馏锁失败：%s", e)
