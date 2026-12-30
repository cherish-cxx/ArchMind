"""Python 侧对外暴露的接口（Java → Python）。

Python **不是**给前端直接调的 —— 它是 Java 后面的内部服务。
所以这里和 Java 的 `/internal/**` 一样：只认共享密钥，不认用户 JWT。

**路由层有意保持很薄**：取 Context → 交给 `core/agent_loop.run_agent_turn` → 返回。
所有分支都不在这里 —— 编排在循环，讲解在 core/explain。
路由里如果出现 `if`，多半是编排漏到了这一层。
"""

import asyncio
import contextlib
import logging
import secrets
import time
import uuid

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse, StreamingResponse

from app.config import INTERNAL_TOKEN_HEADER, settings
from app.core.agent_loop import run_agent_turn
from app.core.events import ANSWER, ERROR, START, STEP, sse_frame
from app.core.llm import LLMClient, LLMNotConfiguredError
from app.core.memory import MemoryService
from app.core.navigation import navigate as apply_navigation
from app.core.retriever import Retriever
from app.models.context import AgentContext, MessageRole, Viewport
from app.models.protocol import (
    AskRequest,
    EvictRequest,
    NavigateOp,
    NavigateRequest,
    RollbackRequest,
    ViewportReport,
)
from app.models.response import AgentResponse, Meta
from app.store.conversation_repo import RollbackError
from app.store.conversation_store import ConversationStore
from app.tools.java_client import InternalAuthError, JavaClient


# 新建一个子路由“收纳盒”，何止里所有接口自动带上前缀internal/agent，在接口文档中归类到agent分组
# prefix="/internal/agent" 使得所有接口能够自动拼装上该路径
# tags=["agent"]只作用于swagger文档，把这一组接口归到名字叫agent的折叠分组里
router = APIRouter(prefix="/internal/agent", tags=["agent"])

logger = logging.getLogger(__name__)


# ==================== 依赖注入 ====================
#
# 为什么要 Depends 而不是在路由里直接 `request.app.state.java_client`：
# 那样测试就只能拿到真的 JavaClient 和真的 LLMClient，于是「低置信度会不会误调工具」
# 这类分支根本没法测。改成 Depends 之后，测试用 `app.dependency_overrides` 塞假对象进去。
#
# 也就是说：这两个函数的存在，是 P3 那一整层单元测试的前提。

# 定义一个Python函数
# request: Request 参数注解，代表传入的request变量类型是request，不是强制校验，只是给IDE和FastAPI看的提示
# `-> JavaClient` / `-> LLMClient`：返回值注解，表示这个函数返回的对象是`JavaClient` / `LLMClient`实例
# .属于访问语法 request.app.state.llm_client 拿request对象里的app属性的实例上的state属性中存的客户端对象
def get_java_client(request: Request) -> JavaClient:
    return request.app.state.java_client


def get_llm_client(request: Request) -> LLMClient:
    return request.app.state.llm_client

def get_context_store(request:Request) ->ConversationStore:
    return request.app.state.context_store


def get_retriever(request: Request) -> Retriever:
    """语义检索。是依赖不是模块级单例，测试里才能塞一个"永远返回空候选"的替身。"""
    return request.app.state.retriever


def get_memory_service(request: Request) -> MemoryService:
    """长期记忆。未启用时它自己 no-op，路由层不需要知道开关在哪。"""
    return request.app.state.memory_service


# ==================== 会话 Context（P4.1：已搬进 Redis db1）====================
#
# P3 时这里是进程级 dict（`_CONTEXTS`）：重启即丢，多 worker 时各存一份 ——
# 第二轮到别的 worker 就当成新会话，**静默失忆**。P4.1 搬进 `store/context_store.py`。
#
# key 不变：`agent:ctx:{projectId}:{conversationId}`。
# projectId 参与做 key 是防御性的 —— 万一 Java 侧串了 projectId，
# 也不会让两个项目的对话互相污染 Context。
#
# ⚠️ 这里**不再有** `_CONTEXTS` / `_load_context`：存取全走 store，
# 路由层只多 `await store.load(...)` / `await store.save(...)` 两行，
# **executor 与 Context 模型一行都没改**。


def _new_conversation_id() -> str:
    return f"c_{uuid.uuid4().hex[:16]}"


def _iso(value) -> str | None:
    return value.isoformat() if value is not None else None

# 确定请求的锚点在这个会话上
def _apply_focus(ctx: AgentContext, focus) -> None:
    """把请求里的锚点应用到这个会话上。

    焦点变化时**旧的压栈** —— 这正是「回到上一个」能工作的原因（设计 §7 决定④：栈不是数组）。
    同一个类重复点是日常操作（用户点了又点），不该往栈里塞重复项。
    """
    if focus is None:
        return
    if ctx.focus is not None and ctx.focus.uid == focus.uid:
        return
    #焦点与当前不同--旧focus压入focus_stack,再替换ctx.focus
    if ctx.focus is not None:
        ctx.focus_stack.append(ctx.focus.uid)
    ctx.focus = focus


async def _prepare_ask(
    req: AskRequest, store: ConversationStore
) -> tuple[str, AgentContext | None, AgentResponse | None]:
    """解析/创建本轮 Context，并应用锚点。

    返回 `(conversationId, ctx, expired)`。`expired` 非空时调用方**直接返回它**，
    不要再跑循环 —— 「带 cid 却找不到」是会话过期，不是新会话。

    抽出来是因为 `/ask` 与 `/ask/stream` 必须行为完全一致：
    两份拷贝迟早会漂，而漂的那一处一定是过期分支。
    """

    '''
    没有 cid
  → 新建 AgentContext(conversation_id, project_id, user_id)
  → budget.turns = 0

有 cid
  → store.load_or_none(user_id, project_id, cid)
    '''
    conversation_id = req.conversation_id or _new_conversation_id()
    
    if req.conversation_id is None:
        # 没带 cid = 新会话。这是**唯一**该走「创建」的路径。
        ctx = AgentContext(conversation_id=conversation_id, project_id=req.project_id,
                           user_id=req.user_id)
    else:
        ctx = await store.load_or_none(req.user_id, req.project_id, conversation_id)
        if ctx is None:
            return conversation_id, None, _session_expired(conversation_id)
        ctx.user_id = req.user_id

    _apply_focus(ctx, req.focus)
    # 每轮都覆盖：前端清掉锁时（不传）这里必须跟着清，否则会拿上一轮的方法答题
    ctx.method_uid = req.method_uid
    return conversation_id, ctx, None


# ==================== 鉴权 ====================


async def require_internal_token(
    x_internal_token: str | None = Header(default=None, alias=INTERNAL_TOKEN_HEADER),
) -> None:
    """共享密钥校验。**不走 JWT** —— 调用方是 Java，按设计它拿不到用户 token。

    用 `compare_digest` 而不是 `==`：定长比较，避免逐字符短路带来的时序侧信道，防止的是利用访问响应时间差异猜密钥
    和 Java 侧 `InternalTokenFilter` 的做法对齐。
    """
    # 判断请求头里是否有token，与配置的钥匙是否一致，失败抛出401，请求直接终止，不会执行后面的ask接口代码
    if x_internal_token is None or not secrets.compare_digest(x_internal_token,settings.internal_token):
        """
        secrets.compare_digest(a,b)：安全的字符串对比
        不管前面字符对不对，固定消耗一样时间
        """
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="内部接口鉴权失败")


# ==================== 主入口 ====================


def _terminal_error(exc: Exception) -> dict[str, str]:
    """只公开稳定原因，异常链可能包含响应正文或凭据。"""
    if isinstance(exc, InternalAuthError):
        reason, message = "InternalAuthError", "下游工具服务鉴权失败，请检查服务配置"
    elif isinstance(exc, LLMNotConfiguredError):
        reason, message = "LLMNotConfiguredError", "模型服务未配置"
    else:
        reason, message = "InternalError", "本轮回答失败，请重试"
    logger.error("ask_failed reason=%s exception=%s", reason, type(exc).__name__)
    return {"reason": reason, "message": message}


"""
response_model = agentResponse返回结果自动校验格式，并生成接口文档
dependencies=[Depends(require_internal_token)：进入这个接口函数之前，先执行这个依赖：
校验内部调用token，token不对直接拒绝请求，进不到下面的代码
"""
@router.post("/ask", response_model=AgentResponse, dependencies=[Depends(require_internal_token)])
async def ask(
    req: AskRequest, #接收前端POST传过来的请求体，自动校验请求参数是否符合AskRequest模型
    java: JavaClient = Depends(get_java_client),#自动执行之前那个依赖函数，拿到全局的java客户端，变量名java
    llm: LLMClient = Depends(get_llm_client),#自动执行一阿里，拿到全局LLM客户端，变量名llm
    store: ConversationStore = Depends(get_context_store),
    retriever: Retriever = Depends(get_retriever),
    memory: MemoryService = Depends(get_memory_service),
) -> AgentResponse:#返回值类型注解，返回agentResponse对象
    """执行一轮问答。

    R6 第三步起**只有多步循环这一条链路**：模型自己选工具，
    预算耗尽或模型不可用时退回模板（设计 §8-C2），不会整轮失败。
    """
    # 这一段的语义（新会话 / 过期 / 锚点覆盖）全在 `_prepare_ask` 里，
    # 因为 `/ask` 和 `/ask/stream` 必须**逐字一致** —— 两份拷贝迟早会漂。
    conversation_id, ctx, expired = await _prepare_ask(req, store)
    if expired is not None:
        return expired
    """
    执行一轮 Agent 回答：模型自己选工具、多次取数，最后用 answer 收口。
    LLM 不可用或预算耗尽时退回模板，不会直接崩掉整个请求。
    """
    try:
        response = await run_agent_turn(ctx, req.message, java, llm, retriever, memory)
    except (InternalAuthError, LLMNotConfiguredError) as exc:
        raise HTTPException(status_code=500, detail=_terminal_error(exc)) from None
    persisted = await store.commit_turn(ctx, req.user_id, req.project_id)
    if persisted and ctx.turn.memory_draft is not None:
        response.message = ctx.turn.answer_message
    if response.meta is not None:
        response.meta.persist_failed = not persisted
    # 循环不知道 conversation_id 是新生成的还是回传的（那是路由层的事），所以在这里补上
    response.conversation_id = conversation_id
    return response


# ==================== 流式问答（R6 收尾）====================
#
# 和 `/ask` 的关系：**同一轮循环，只是把步骤边跑边推出去**。
# 答案仍然是一次性的 —— 它是 `answer` 事件里的完整 AgentResponse。
#
# 为什么用旁路而不是改造 `/ask`：
#   - 评测脚本、契约测试、前端回退路径都还在用 `/ask`，改它等于同时改三处；
#   - SSE 只是传输层，循环一行都不用知道。


@router.post("/ask/stream", dependencies=[Depends(require_internal_token)])
async def ask_stream(
    req: AskRequest,
    java: JavaClient = Depends(get_java_client),
    llm: LLMClient = Depends(get_llm_client),
    store: ConversationStore = Depends(get_context_store),
    retriever: Retriever = Depends(get_retriever),
    memory: MemoryService = Depends(get_memory_service),
) -> StreamingResponse:
    """跑一轮，但把步骤实时推给调用方。

    事件顺序**由构造保证**：单生产者（这一轮）写队列、单消费者（生成器）读，
    `answer` / `error` 永远在最后一个 `step` 之后。
    """
    conversation_id, ctx, expired = await _prepare_ask(req, store)
    queue: asyncio.Queue[tuple[str, dict] | None] = asyncio.Queue()

    def emit_step(step) -> None:
        queue.put_nowait((STEP, step.model_dump(mode="json", by_alias=True)))

    async def run() -> None:
        try:
            if expired is not None:
                queue.put_nowait((ANSWER, expired.model_dump(mode="json", by_alias=True)))
                return
            response = await run_agent_turn(
                ctx, req.message, java, llm, retriever, memory, on_step=emit_step
            )
            persisted = await store.commit_turn(ctx, req.user_id, req.project_id)
            if persisted and ctx.turn.memory_draft is not None:
                response.message = ctx.turn.answer_message
            if response.meta is not None:
                response.meta.persist_failed = not persisted
            response.conversation_id = conversation_id
            queue.put_nowait((ANSWER, response.model_dump(mode="json", by_alias=True)))
        except asyncio.CancelledError:
            # 提交前取消不提交半轮。已经完成的写入无法靠断连撤销。
            raise
        except Exception as e:  # noqa: BLE001 —— 流已经开始，只能把它变成一帧
            queue.put_nowait((ERROR, _terminal_error(e)))
        finally:
            queue.put_nowait(None)

    async def frames():
        # 未开始消费的流没有 finally 执行机会，不能提前启动本轮任务。
        task = asyncio.create_task(run())
        try:
            yield sse_frame(START, {"conversationId": conversation_id})
            while True:
                item = await queue.get()
                if item is None:
                    break
                event, data = item
                yield sse_frame(event, data)
        finally:
            # 生成器被关闭 = 客户端断开。取消在跑的那一轮，别再烧 token。
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

    return StreamingResponse(
        frames(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            # 反代（nginx）看到这个头就不再攒包
            "X-Accel-Buffering": "no",
        },
    )


def _session_expired(conversation_id: str) -> AgentResponse:
    """带了 cid 但 Context 已不在 —— 会话过期。**如实说，绝不悄悄重开一个。**

    它和 `store.load_or_none` / viewport 的拒绝是**同一件事的三个出口**，
    所以 reason 统一用 `SESSION_GONE`，前端只用认这一个值。
    """
    return AgentResponse(
        conversation_id=conversation_id,
        message="这段对话已经过期（超过 2 小时没有活动），内容不再保留。请开始新的对话。",
        session_expired=True,
        # intent 是个裸 str（不是那六个的封闭枚举）：这里**根本没有 LLM 参与**，
        # 是路由层直接拒绝的。那条「封闭枚举」规则约束的是 **LLM 不许发明意图**，
        # 不是不许路由层表达自己的状态。
        meta=Meta(intent="SESSION_GONE", confidence=1.0, graph_rev=0, latency_ms=0),
    )


# ==================== 零 LLM 导航（P4.3）====================
#
# 这条路是「前端**点按钮**，直接声明意图」—— 设计 §3.3 的决策，
# 目的只有一个：**点击变成零 token**（E2：用户点一下展开就烧一次 token 是要避免的）。
#
# ⚠️ 用户完全可能在输入框里**打字**说「退回去」—— 那条走的是循环里的 `navigate` 工具。
#    两条路最终都改同一份 `ctx.focus` / `focus_stack`。


@router.post("/navigate", response_model=AgentResponse,
             dependencies=[Depends(require_internal_token)])
async def navigate(
    req: NavigateRequest,
    store: ConversationStore = Depends(get_context_store),
) -> AgentResponse:
    """导航：只动焦点，**一次 LLM 都不调**。

    注意这里**没有 `llm` 依赖** —— 这不是省事，是**物理上保证**它调不了 LLM：
    参数里没有 llm，就没有误调的可能。测「零 LLM」时也就不需要注入假 LLM。
    """
    if req.op is not NavigateOp.BACK:
        # EXPAND 的语义一直不存在（navigate() 只做出栈/清空）。
        # 如实回一句「还没做」，**不静默当成 BACK 执行** —— 那会让用户以为展开成功了。
        return AgentResponse(
            conversation_id=req.conversation_id,
            message="「展开」这个操作还没做，目前只支持「退回去」。",
            meta=Meta(intent="NAVIGATE_UNSUPPORTED", confidence=1.0,
                      graph_rev=0, latency_ms=0),
        )

    # 同 /viewport：用 load_or_none **不用 load**。
    # 同一个 `raw is None`，在 /ask 是「新会话」，在这里是「**会话已过期**」——
    # 导航针对的是一个已存在的会话（栈在它的 Context 里），不建空的。
    ctx = await store.load_or_none(req.user_id, req.project_id, req.conversation_id)
    if ctx is None:
        return _session_expired(req.conversation_id)
    ctx.user_id = req.user_id

    started = time.perf_counter()
    # 导航也是一轮：它要进历史，并且落库时需要本轮的消息 delta。
    ctx.begin_turn("")
    # steps 传空列表、started 现取：这条路没有 INTENT 步（没判意图），
    # 计时也只从这一刻算 —— 那些都是 /ask 那条路才有的东西。
    resp = apply_navigation(ctx, [], started)

    # ★ 必须落库：apply_navigation 的副作用是 pop 焦点栈 + 改 ctx.focus，
    #   不存的话这次出栈就丢了，下次「退回去」会退到同一个地方。
    persisted = await store.commit_turn(ctx, req.user_id, req.project_id)
    if resp.meta is not None:
        resp.meta.persist_failed = not persisted
    resp.conversation_id = req.conversation_id
    return resp


# ==================== 屏幕状态上报 + 会话读回（P4.2）====================
#
# 这两条是**反向通道**：上面的 ask / evict 是「Java 让 Python 干活」，
# 这两条是「前端告诉后端屏幕上发生了什么」和「前端把会话要回去」。
#
# ⚠️ 它们用 `store.load_or_none`，而不是 `store.load`。语义差别见那两处注释：
#    在 `/ask` 上「会话不存在」是**新会话**，在这里是**会话已过期**。
#    同一个 `raw is None`，含义完全不同 —— 所以要用两个方法，而不是一个带开关的。


@router.post("/viewport", dependencies=[Depends(require_internal_token)])
async def viewport(req: ViewportReport, store: ConversationStore = Depends(get_context_store)) -> dict:
    """前端上报屏幕状态。后端**只接受比当前更大的 rev**，快照直接覆盖。

    **不创建会话** —— 理由见 `ViewportReport` 的类注释。

    响应里**永远回带当前 rev**：前端据此跳到最新。
    没有它，前端被拒之后只会一直重发自己那个旧 rev，永远同步不上。
    """
    ctx = await store.load_or_none(req.user_id, req.project_id, req.conversation_id)
    if ctx is None:
        # 会话已过期。**不建** —— 见上面那段「同一个 raw is None」。
        return {"accepted": False, "reason": "SESSION_GONE", "rev": None}
    ctx.user_id = req.user_id

    if req.rev <= ctx.viewport.rev:
        # 旧快照：乱序到达（网络重传 / 用户开了两个标签页）。
        return {"accepted": False, "reason": "STALE_REV", "rev": ctx.viewport.rev}

    # 截断（硬上限 60）在模型里做 —— 前端的报告是**不可信输入**，它说「我没截断」不算数。
    ctx.viewport = Viewport.from_report(
        rev=req.rev,
        visible_nodes=req.visible_nodes,
        visible_relations=req.visible_relations,
        focused_node=req.focused_node,
        mode=req.mode,
        center_uid=req.center_uid,
        hops=req.hops,
        folded_count=req.folded_count,
    )
    await store.save(ctx)
    return {"accepted": True, "reason": None, "rev": ctx.viewport.rev}


@router.get("/conversations", dependencies=[Depends(require_internal_token)])
async def list_conversations(
    user_id: int = Query(alias="userId"),
    project_id: int | None = Query(default=None, alias="projectId"),
    store: ConversationStore = Depends(get_context_store),
) -> dict:
    """会话索引：一个项目下可以有多个会话，每个会话是一份独立上下文。

    不传 projectId 时跨项目返回（前端「最近会话」一次拿全）；
    projectId 只用于过滤，归属隔离仍由 user_id 保证。
    """
    rows = await store.list_conversations(user_id, project_id)
    return {
        "conversations": [
            {
                "id": c.id,
                "projectId": c.project_id,
                "title": c.title or "新会话",
                "turnCount": c.turn_count,
                "status": c.status,
                "createdAt": _iso(c.created_at),
                "updatedAt": _iso(c.updated_at),
            }
            for c in rows
        ]
    }


@router.get(
    "/conversations/{conversation_id}/messages",
    dependencies=[Depends(require_internal_token)],
)
async def get_conversation_messages(
    conversation_id: str,
    project_id: int = Query(alias="projectId"),
    user_id: int = Query(alias="userId"),
    store: ConversationStore = Depends(get_context_store),
) -> dict:
    """会话历史：把回合流水还原成前端可直接渲染的消息列表。

    只给**已经落库的完整回合**（ACTIVE），不重放工具调用与检索细节 ——
    那些在 `agent_turn` 里，属于审计面，不是对话面。
    """
    turns = await store.load_turns(user_id, project_id, conversation_id)
    if not turns:
        return {"exists": False, "reason": "SESSION_GONE", "messages": []}

    messages: list[dict] = []
    for t in turns:
        created = _iso(t.created_at)
        messages.append({
            "role": "user",
            "text": t.question or "",
            "createdAt": created,
        })
        messages.append({
            "role": "agent",
            "text": t.answer_message or "",
            "headline": t.headline,
            "sections": t.sections_json or [],
            "citations": t.citations_json or [],
            "steps": t.steps_json or [],
            "meta": {
                "intent": t.intent,
                "confidence": t.confidence,
                "graphRev": t.graph_rev,
                "latencyMs": t.latency_ms,
                "persistFailed": False,
            },
            "createdAt": created,
        })

    return {
        "exists": True,
        "reason": None,
        "conversationId": conversation_id,
        "messages": messages,
    }


@router.post(
    "/conversations/{conversation_id}/rollback",
    dependencies=[Depends(require_internal_token)],
)
async def rollback_conversation(
    conversation_id: str,
    req: RollbackRequest,
    store: ConversationStore = Depends(get_context_store),
):
    """回滚到任意历史轮（LangGraph time travel fork，零 LLM）。

    `conversation_id` 直接取路径参数，body 只有 `userId/projectId/targetTurnNo`。
    回滚后 Redis 热缓存由 `ConversationStore.rollback` 刷新到 fork head；
    旧分支快照与流水原样保留。
    """
    try:
        ctx = await store.rollback(
            req.user_id, req.project_id, conversation_id, req.target_turn_no
        )
    except RollbackError as e:
        code = {
            "invalid_turn": "ROLLBACK_INVALID_TURN",
            "unknown_turn": "ROLLBACK_UNKNOWN_TURN",
            "is_current": "ROLLBACK_IS_CURRENT",
        }.get(e.reason, "ROLLBACK_INVALID_TURN")
        return JSONResponse(status_code=400, content={"error": code})

    return {
        "conversationId": conversation_id,
        "turnCount": ctx.budget.turns,
        "revertedTo": req.target_turn_no,
        "messages": [
            {"role": m.role.value, "text": m.content}
            for m in ctx.messages if m.role is MessageRole.USER
        ],
    }


@router.get("/conversations/{conversation_id}", dependencies=[Depends(require_internal_token)])
async def get_conversation(
    conversation_id: str,
    project_id: int = Query(alias="projectId"),
    user_id: int = Query(alias="userId"),
    store: ConversationStore = Depends(get_context_store),
) -> dict:
    """读回会话 —— **刷新页面时恢复屏幕用**。

    只给恢复屏幕必需的**两样**：

      - `viewport`：照它把图重画出来（快照驱动，不重放任何命令）
      - `focus`：当前锚点在哪

    **不给 `history`** —— 那是 Agent 的内部记忆（而且存的是摘要），
    前端恢复屏幕用不上，给了只是白白扩大接口面。

    `project_id` 走 query 参数（由 Java 注入），和 body 里那个字段同义。
    会话不存在时 `exists: false`，前端据此把那个会话窗口置灰。
    """
    ctx = await store.load_or_none(user_id, project_id, conversation_id)
    if ctx is None:
        return {"exists": False, "reason": "SESSION_GONE"}
    return {
        "exists": True,
        "reason": None,
        # mode="json"：显式转成 JSON 安全的原始类型（枚举 → 字符串）
        # by_alias：显式写死，理由同 store.save 那处
        "viewport": ctx.viewport.model_dump(mode="json", by_alias=True),
        "focus": (ctx.focus.model_dump(mode="json", by_alias=True)
                  if ctx.focus is not None else None),
    }


@router.post("/admin/evict", dependencies=[Depends(require_internal_token)])
async def evict(req: EvictRequest, request: Request,
                store: ConversationStore = Depends(get_context_store)) -> dict:
    """项目删除时清掉它的全部会话 Context 与向量索引。

    索引清理是**尽力而为**：Qdrant 暂时不可用时只告警，不能因此让项目删不掉。
    响应形状保持不变，Java 网关无需跟着改。
    """
    n = await store.evict_project(req.project_id)
    try:
        await request.app.state.indexer.delete_project(req.project_id)
    except Exception:
        logger.warning("清理向量索引失败 projectId=%s", req.project_id, exc_info=True)
    # R8：能力索引是独立集合，尽力而为地一起清掉；失败同样只告警。
    try:
        await request.app.state.capability_indexer.delete_project(req.project_id)
    except Exception:
        logger.warning("清理能力索引失败 projectId=%s", req.project_id, exc_info=True)
    # 数据库清理不能依赖向量服务可用。残留点也无法通过数据库回查。
    await request.app.state.memory_repo.purge_project(req.project_id)
    try:
        await request.app.state.memory_store.delete_project(req.project_id)
    except Exception:
        logger.warning("清理记忆向量失败 projectId=%s", req.project_id, exc_info=True)
    return {"ok": True, "note": f"已清理 {n} 个会话 Context"}
