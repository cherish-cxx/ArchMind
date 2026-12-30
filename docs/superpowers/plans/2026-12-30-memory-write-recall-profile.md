# ArchMind 4C–4E 长期记忆实施计划

**目标**　显式保存可溯源，召回服从数据库有效性，用户画像跨项目可用。

**架构**　FastAPI、SQLAlchemy 2、Alembic、MySQL 8、Redis、Qdrant。对照[现行指南第四节](../../../agent-service/2026-12-14-foundation-architecture-directions.md#memory-write)。从 agent-service 运行下列命令。每项先写失败用例，再实现并复跑。每个任务独立审查，未勾选代表尚未验证。

## 全局约束与审查重点

只在隔离库迁移验收。沿用 MEMORY_ENABLED。模型、向量和缓存调用均在写事务外。重点检查并发错号、局部回滚、异步旧写覆盖、跨项目泄漏、画像字段丢失。验收时分别检查响应、流水、快照、记忆、最终 Prompt 和计数。

### 1 · 表结构和升级路径

- [x] 在临时 MySQL 8 上从 0003 升级，使用独立验证脚本。准备旧偏好、技术结论和已失效记录，断言迁移不改变原 ID、来源和状态。
- [x] 在 app/store/orm.py 与 alembic/versions/0004_memory_profile.py 同步新增 agent_user_profile。id BIGINT 主键，user_id BIGINT 唯一，profile_json、sources_json 为 JSON，version INT 起始 1，created_at、updated_at 为 DATETIME(3)。来源记录项目、会话和轮号。
- [x] agent_memory 增加 index_status、index_retry_count、next_retry_at、index_version 和到期扫描索引。旧有效 FACT 分批设 PENDING 重建，其他 NOT_REQUIRED，旧项目偏好不自动推广到全局。版本随正文或有效性改变递增。
- [x] 隔离库运行 .venv/Scripts/alembic.exe upgrade head，检查版本 0004。同一隔离库另测 downgrade 0003 再升级。生产回退优先关闭开关，降级删列会丢失画像及重试信息。

### 2 · 4C 真实轮号和提交边界

- [x] tests/test_agent_loop.py 改为只断言草稿。tests/test_turn_endpoints.py 用两个读取第 3 轮的请求逆序完成，断言来源分别为实际第 4、5 轮。
- [x] app/models/context.py 的 TurnArtifacts 增加临时草稿。app/core/turn_support.py、agent_loop.py 两条收尾路径只生成草稿。app/store/conversation_repo.py 的 _persist_round 在发号后绑定来源，准备副本并在同一 session.begin_nested() 内调用 MemoryRepo.upsert_in_session。检查 ignored，显式保存不改 memory_distilled_at。
- [x] app/store/memory_repo.py 允许新来源复活历史偏好，限制在已被替代的同类偏好。tests/test_memory_merge.py 覆盖第 5 轮显式、第 8 轮替代、第 10 轮改回、第 7 轮晚到，最终来源必须是 10。
- [x] 可恢复错误只撤销保存点。先在副本构造最终文案，再构建 payload 和快照。app/api/agent.py 同步最终回答，沿用 app/store/conversation_store.py 提交后刷新 Redis 的顺序。tests/test_persistence.py 注入保存点失败、外层失败、取消、Redis 失败，检查孤立记忆为零，失败无成功文案，SSE 最多一个 answer。

### 3 · 4D 先切读，再切写

- [x] tests/test_memory_index.py 固定候选 [104,101,104,103]，数据库乱序返回且 103 过期，预期 [104,101]。另测空行、跨用户、跨项目、未知图版本、查询失败和已更新正文。
- [x] app/store/index_repo.py 新增按用户、项目、ID 集合批量读取有效行的方法。app/core/memory.py 的 recall 只取 memoryId 和排名。app/core/turn_support.py 传当前可信图版本，不能用向量携带的版本自证。app/core/prompt.py 保持空段落不输出。app/core/agent_loop.py 在组装后仅统计实际注入 ID。
- [x] 所有读端完成升级后，app/tools/memory_store.py 和 app/core/memory.py 新写入去掉正文，沿用确定性 point_id。在本地引擎核对新点 payload，存量服务重建留待发布。回退到依赖正文的旧程序前先关闭记忆。

### 4 · 4D 有限重试和清理

- [x] tests/test_memory_index.py 添加 test_retry_generation_fence，模拟旧任务暂停、新版本提交、旧任务返回，确保不会误标新版本已同步。
- [x] app/store/memory_repo.py 与 app/store/distillation_repo.py 在写事务内登记待同步状态。app/core/memory.py 同步成功按 ID 和版本条件更新 INDEXED。失败后分别延迟 1、5、30 分钟，第四次失败进入 FAILED。超时或进程中断留下的 PENDING 可重新领取。
- [x] app/main.py 管理独立扫描任务，退出时取消并等待。多实例按到期时间条件领取并设置有限租期。外部写后复核，过时任务写到旧向量时重新排最新版本或清除失效点。tests/test_memory_index.py 验证删除超时立即过滤、重新激活不误删、统计失败正常回答。

### 5 · 4E 结构化画像

- [x] tests/test_profile.py 覆盖单轮显式身份、局部更新、两个项目不同角色、同名字段覆盖、来源项目删除及开关关闭。
- [x] 新增 app/models/profile.py 定义字段白名单和 Pydantic 增量结构，app/store/profile_repo.py 通过版本条件更新值和字段来源。app/core/memory_extraction.py 在原有输出中支持可省略的 profileUpdates；app/core/distiller.py 和 app/store/distillation_repo.py 在同批复核通过后原子写入，保持原来单轮蒸馏规则。显式入口走任务 2 保存点。
- [x] app/core/prompt.py 与 app/core/agent_loop.py 直接读取有限长度画像和项目偏好，即便有焦点也生效。用户内容以数据形式注入。项目删除路径清理对应来源，禁止读取其他用户画像。tests/test_distiller.py 验证旧模型响应兼容、字段缺失不删除、旧来源晚到不覆盖。

## 验收与发布

- [x] 分组运行 .venv/Scripts/python.exe -B -m pytest -q tests/对应文件.py -k 用例名，再运行 .venv/Scripts/python.exe -B -m pytest -q -rs。记录跳过项目，不能用跳过的 MySQL 用例证明事务正确。
- [ ] 在独立 MySQL、Qdrant 和 Redis 跑完整写读，先断向量服务再恢复，检查同一 ID 只有一个点。核对新会话能读取画像、项目隔离和来源轮号。确认旧读端已退出后再清理旧 payload。
- [x] 按迁移、事务、读端、写端、画像分别检查 git diff，保留无关工作区修改。
- [ ] 部署前确认旧版兼容、备份与回退路径。

## 2026-12-30 本地验收

- 临时 MySQL 8.0.43 从 0003 带旧数据升级到 0004，降至 0003 后再次升级。核对原始 ID、状态、来源轮号及待重建标记。未操作项目配置中的数据库。
- 配置中的 Java 接口返回 HTTP 403，首次全量运行有 6 项契约失败。将测试进程的 JAVA_BASE_URL 指向不可用的本机端口后，隔离运行 635 项通过、8 项跳过。跳过 7 项 Java 契约和 1 项避免写共享用户的画像测试。独立随机用户在 MySQL 完成显式画像、真实来源和跨项目偏好隔离测试。
- [向量恢复测试](../../../agent-service/tests/test_memory_repo.py)使用 Qdrant 本地内存引擎和固定向量，模拟写入超时，提前到期后重试，检查点数、正文、归属和失效删除。未验证独立服务 payload 索引或真实模型。Redis 使用替身。
- 最后调整项目清理顺序及显式事实的可信版本回填，重跑接口、对话、召回相关 55 项均通过。git diff --check 通过。
- 图版本变化可阻止旧事实注入。当前 Java 重分析尚未自动调用 mark_stale，旧向量物理清理仍依赖显式触发、到期或项目删除。
