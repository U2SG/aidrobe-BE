# Aidrobe Runtime 接入记录

基线 `14b4d1276af6c59bacad15f5ef9b7670e0728947`。以下为后端源码静态核对，未连接运行环境。

| 能力 | 代码证据 | 接入边界 |
|---|---|---|
| Ask / 设计师 | `app/presentation/api/v1/routers/ask.py:ask` 调用 `app/application/ask/answer_question.py:answer_question`；`StylingService.lock_conversation` 校验用户与聚合 revision | 保留功能启用条件、用户归属、brief 校验和旧路由。稳定 request_id 的旧 Ask 回放仅覆盖设计模式，普通 Ask 由平台 Effect Ledger 去重 |
| Tools | `app/application/ask/butler.py:AskButler` 按上下文建立 `ToolRegistry`；`app/application/ask/tools.py` 分派 read-only handler | 使用领域已验证工具；旧版工具 trace 含原始参数/结果，平台投影禁止直接透传 |
| 模型 | `app/bootstrap/container.py:llm_service` 选择 OpenAI、Qwen 或 NoOp；`answer_question` 记录真实或估算的 token 总数到历史 cost guard | Track A 保留完整响应。Track B 复用同一 Provider 的配置，Qwen Chat Completions 与 OpenAI Responses 均有 httpx 增量 SSE 入口 |
| 衣物证据 | `build_item_ref_snapshots` 批量将候选 ID 与当前用户的非删除衣物核对 | 权威卡片只交付归属核对后的 ID；图片在原业务 API 按请求签名 |
| 试穿 | `RequestStaticPreview`、`drain_static_tryon_jobs` 和质量门存在；`container.static_tryon()` 返回 `FakeStaticTryOn` | 开发执行器复用现有对象存储、资产和质量门。产品 job 可交由 Temporal Activity，观察 Run 继续订阅 generation_status。生产供应商待选型 |
| 导入 | `app/infrastructure/workers/import_worker.py` 包含 generation fence、重试与 dead-task 核对 | 原异步入口继续使用 `job_runtime`。0065 在已授权观察的任务变更时事务内捕获 task_status；Temporal 消费状态变化并生成 Activity |
| 异步执行 | `job_runtime.claim_one` 提交租约，完成时核对 attempt；`worker_main.py` 注册 ARQ drainers | Temporal 负责跨节点和子 Workflow。不可将同一外部调用交给两个引擎同时重试 |
| 成本 | `AsyncJob(job_type="llm_ask", status="succeeded")` 记录当前 Ask 总 token；`paid_generation_admission.py` 单独管理生成类预留 | 旧端口当前不拆 input/output token，不能推算精确费用 |


## 正在交付的执行路径

1. API 在同一事务登记 Run、首事件与启动命令。新 Run 获得独立的 Workflow ID，命令重试使用同一已登记 ID 和 REJECT_DUPLICATE。命令 Dispatcher 按 Thread 主区域领取，在租约有效期内用 fencing token 确认。清除账户数据后重新使用相同协议 ID 时，新旧 Temporal 执行依然可区分。
2. Run Workflow 在 PostgreSQL 留下已排程的 Ask 节点与准备检查点，调度独立的决策 Child Workflow。Activity 心跳只进入 Temporal。历史只持有 Run 引用、阶段和结果码。
3. Worker 从服务器登记的用户、Thread 绑定和当前资源所有权加载上下文。普通文字请求交给原来的 Ask 入口。同 Thread 使用 PostgreSQL 事务 advisory lock 串行化对话变更。同一数据库事务提交领域结果、已确认的 Domain Commit、事件、逐事件 Outbox、效果回执、聚合版本和检查点。旧 Ask 用例会跨模型等待持有数据库事务；分解为读/模型/短写阶段仍需供给侧重构和锁竞争压测。
4. 准备检查点与 Tool 的 reserved 记录一起提交。reserve_tool_execution 使用服务端目录和 Run 归属，按 tenant/product/tool/key 去重，比较发起者与参数指纹。派发先将记录改为 in_flight。此后如未找到可确认的本地结果，保留人工核对记录。已有 completed 记录直接供重投读取。现有 LLM 端口缺少可供自动查询或退款的 Provider 收据。执行中收到取消时再次检查数据库状态，回滚尚未提交的领域结果，保留已发生效果的记录。
5. 新决策检查点 durable.ask/2 包含 Domain Commit ID、confirmed 状态、已验证衣物 ID 及从锁定的颜色和类别生成的文字。展示名称仅用后端词典。Narrative Activity 校验原领域回执，持久化 message ID、文字摘要、已发布字符数和完成状态。每次写入把正文与偏移放在同一事务。旧版 durable.ask/1 先校验原摘要，从对应领域回执补齐状态，再按旧版文字继续。未知版本或摘要不符会结束为明确错误。首次 narrative 插入拥有派发资格。流式正文只能匹配已确认文本；后续尝试从 applied_chars 补齐剩余内容。原始自由文本可在已有 Ask 历史中查看。
6. 客户端声明 ui.focus_garment_slot 且有已验证衣物时，服务器登记待处理调用并发出成功 Outcome。末条是已接纳的 Tool Message 时，下一 Run 确认回执；末条是用户消息时执行新问题。Resume 优先恢复原中断决定。版本冲突进入当前 Run 的中断终态，新 Run 用中断时记录的版本重新校验，期间再有编辑会产生新中断。
7. 清除数据、法律封存、设备取消与区域 epoch 变化由服务端状态控制。决策和观察 Activity 在访问时核对具体 Workflow ID 及 epoch。生产多区域自动选主、任意插件检查点升级、MCP/A2A 和供应商自动补偿尚待实施。

## 工作进程与证据

应用入口见 `app/jobs/durable_worker.py`。Temporal 的地址、命名空间和 task queue 取自进程环境。数据库验证见 `tests/durable/test_runtime_effects.py`，覆盖持久化决策、原领域 Ask、跨设备中断竞争、丢回执、未知外部效果。该组按场景使用可控的测试 Provider。微批和节流覆盖见 `tests/durable/test_runtime_stream.py`，进程崩溃的真实 Temporal/Redis/PostgreSQL 测试见 `tests/durable/test_live_recovery.py`。这些属待 CI 执行的测试资产。当前 worktree 没有对应的 CI 运行结果或性能测量。

| 回归用例 | 在 CI 中检查的行为 |
|---|---|
| D-02、D-03 | Worker 分别在准备检查点提交后、领域提交后退出。第二种场景复用真实 Ask 服务和一条数据库衣物，模型响应由测试 Provider 提供。替代 Worker 关闭模型，仍须只有一个 AskSession、一次 Tool attempt，快照须带该衣物、蓝色上衣的说明及 confirmed 回执。两种终态都交给 Temporal describe/result 与公开账本交叉核对。 |
| D-11 | 以旧版内容及摘要恢复叙事，对未知版本和损坏的摘要分别返回明确错误。 |
| Ask 节点 | 在派发事务提交前注入超时。第二次 Temporal 尝试须能领取节点，外部效果尝试计数须为 1。检查未领取即完成、重复领取、陈旧 token、旧 epoch、取消后迟到结果和缺少完成节点的成功收尾均被拒绝。 |
| D-17、D-19 | Provider 接受后并发取消或丢失结果，禁止第二次调用，保留未知效果的人工核对记录。Temporal 专项用例在 Provider 仍等待时发送取消，检查信号可抵达决策 Child Workflow 和正在心跳的 Activity。 |
| D-28 | PostgreSQL 中两个产品或两个 Tool 使用相同业务键可各自预留，同一作用域和相同指纹读取原结果，不同指纹触发冲突。第二产品仅作隔离测试样本。 |
| 清除后重建 | 用相同 tenant/thread/run 重新接纳，旧 Workflow 的 prepare、decide、narrate、settle 均被拒绝。 |
| 同步 Run | 单独的 domain_sync Workflow 使用已登记的领域提交，按 pending_sync、confirmed 的权威回执完成终态。断言 AskSession 为零。 |

## Ask 节点的写入条件

`app/infrastructure/durable/runtime_nodes.py` 管理当前 Ask 节点。领取会核对原状态、Workflow ID、Thread epoch 及节点 fencing token，记录 Temporal attempt 并递增 token。派发意图与领取同事务提交。该事务回滚后，下一次 Temporal 尝试凭仍为 reserved 的效果记录，经 retry_wait 领取节点。派发意图已提交且 Provider 回执未知时进入核对。成功完成或修订冲突中断使用领取时取得的 token；提交前再次验证 Run 和用户。修订冲突回滚领域 savepoint 后，在同一事务写入节点 waiting_external、Interrupt、检查点和 Run 终态。取消经过 cancel_requested 到 cancelled。后继 Resume 创建自己的节点。

## 本轮调用路径

| 入口 | 执行与恢复 |
|---|---|
| `RuntimeActivities.narrate` | 根据已确认的 Ask 检查点选取 `llm_service`。两种 HTTP 流适配器在 `infrastructure/llm/text_stream.py` 读 SSE。每个 Worker 用 semaphore 限并发，每个 Run 的 coalescer 默认 50 ms，可配 50–100 ms。消费者写账本时最多预取下一片。显式取消由数据库状态驱动，独立订阅可以随时断开。 |
| `DecisionWorkflow`、`RegisteredDagWorkflow` | Ask 使用带 Temporal patch marker 的注册定义。其他可信后端可注册按产品与版本区分的只读 handler 和子图。真实 Child Workflow、Activity timeout/retry、节点 fence 与检查点负责恢复；图入口接受已接纳 Run 的引用。节点错误及取消关闭已经开始的子调用。 |
| `drain_static_tryon_jobs` | 原 job_runtime 负责付费接纳和领取。配置 TEMPORAL_ADDRESS 时派发 `TryOnJobWorkflow`；本地执行模式复用同一个带效果日志的执行器。提交、查询、结果读取、取消各自有边界。仅开发 Fake 具备当前可用的合约实现。 |
| `ToolCatalog`、`ToolGateway.invoke` | Ask 注册写工具，Butler 在单次请求内调用只读 handler；前端工具仅交给已授权的设备处理。效果网关在不同短事务之间派发和核对收据。内置日历 binding 限受信后端显式授权，按原始计划版本决定是否可撤销。 |
| `examples/durable_plugin/adapter.py` | 合成产品注册记录读取定义和 manifest，按租户与主体查询领域存储。示例未在 Aidrobe 的公开产品目录注册。 |

跨产品公共 HTTP 路由、客户投影、通用外部写 DAG 节点、MCP/A2A、真实供应商计费收据、真实端到端延迟仍待接入或验证。[本轮审查与验收条件](continuation-audit.md)

## 启动与只读审计

在已配置独立 PostgreSQL、Redis 与 Temporal 的运行环境中，使用项目的 Python 环境启动 `python -m app.jobs.durable_worker`。该进程注册 Ask Run、决策子 Workflow、叙述 Activity 和已有资源观察 Workflow，以及注册式 DAG、产品试穿 Workflow 与对应 Activity，另有命令分发循环。数据平面进程与开发 Compose 的配置见 data-plane.md。模型和图像 Provider 由原有配置和功能启用条件决定。

观察导入与试穿通过 Durable Run 的 `execution.observe` 指向已创建且属于当前用户的资源。0065 的 UPDATE/DELETE trigger 将域状态跃迁记录在产品事务中。观察 Workflow 发送已捕获阶段，没有记录的 Provider 内部进度不会补造；原 ARQ worker 继续领取产品任务；试穿的具体执行模式见上表。取消观察仅结束该 Run。

有租户读取权限的运维人员可对一个 Thread 导出小范围事件时间线，所用凭据由既有运行环境注入：

```sh
python -m app.jobs.durable_inspect --tenant "$TENANT_UUID" --thread "$THREAD_ID" --limit 30
python -m app.jobs.durable_inspect --tenant "$TENANT_UUID" --thread "$THREAD_ID" --after-seq 200 --limit 50 --verify
```

命令使用 PostgreSQL REPEATABLE READ、READ ONLY 事务和 5 秒单语句超时。默认查看最新 30 条在线事件，各类记录上限为 100 条。指定 after-seq 时返回该位置之后的事件。输出包含公开事件类型与摘要、Run 和 Temporal 执行关联、节点、效果状态、Domain Commit、最近物化快照的序号与计数。输出以 SHA-256 标记不透明 Thread/Run ID，保护运维日志。用户文本、Provider 原始参数、结果和签名媒体地址不在导出字段中。验证模式对本页限额内的事件内容在内存中核对摘要，超出 4 MiB 限额的记录标为 verified=null。快照的 stored_sha256 是已有记录值。提前游标、已过期游标或摘要不符会以非零状态结束。

记录的旧 Ask token 总量可能由 Provider 返回或由旧适配器估算。尚无可辨识的金额计量凭证时金额返回 null。OpenTelemetry API 记录工具 execution span、已提交 token 计数和 Run 终态；生产采样、采集器、KMS、报警、演练与真实 SLO 仍需部署验证。这个导出用于核对在线账本元数据，离线全文重放、历史对象读取、完整图形化 Agent Studio 与完整成本归因仍待交付。

按单个 Run 对账可使用 `python -m app.infrastructure.durable.run_reconciliation --tenant "$TENANT_UUID" --thread "$THREAD_ID" --run "$RUN_ID"`。默认输出 Temporal、公开终态和查询索引的比对结果。仅当两份权威证据一致并显式传入 `--apply` 时，在当前写区重查代际与实例并修复索引。若终态已归档或 Temporal 执行结果已过保留期，需从对应存储恢复证据。输出含状态和原因码；凭据由运行环境提供。
