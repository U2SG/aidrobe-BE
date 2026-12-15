# Durable 数据面与恢复验证

## 事务与部署

API 事务登记 Run，写入 RUN_STARTED 和待启动的 Workflow 命令。Worker 从命令表按租约领取，使用稳定的 Workflow ID 启动 Temporal。PostgreSQL 是客户端可见事件的权威来源。Temporal 历史保存 Activity 重调度和 Child Workflow 的执行进度。

`alembic/versions/0062_durable_ledger.py` 创建 32 个 Thread Hash 分区。Event Ledger 的主键是 tenant、thread、seq，Run 归属由 tenant、thread、run 的复合外键校验。普通数据库角色的每次事务先设置本地 `durable.tenant_id`。跨租户领取必须由具有相应后台可见性的运维身份执行。迁移仅定义新表的 RLS 策略。运行角色分配由部署方管理。

`ledger.append_batch` 接受 1–128 条事件，序列化批次上限 1 MiB。函数校验官方 Schema 和身份，带 Home Epoch 更新一行 Thread，使用数据库 ordinality 将输入顺序映射到连续 BIGINT 序号。调用方提交时，域写入、游标、事件及一对一 Outbox 一起生效。Canonical hash 使用 UTF-8、紧凑分隔符、按 Unicode 码点排序的键和有限数值，将整数值浮点数及负零归一化。算法名称为 ledger canonicalization v1。

`delivery` 用分发状态行领取某一 Thread 的下一个序号。短事务提交后，向 Redis Stream 以 `{seq}-0` 为 ID 写入唤醒信号，再用 PG 时钟、租约、fencing token 及上一确认序号确认。发布后崩溃可重试，Redis 相同或更大的尾游标意味着重复唤醒已经覆盖。第 12 次或其后的失败会将队头标为 dead，保留顺序并记录错误日志。修复 Redis 后，授权运维可使用 `python -m app.infrastructure.durable.delivery redrive --tenant <uuid> --thread <id> --generation <uuid> --seq <n>`。一次重投仅重新开放该代际的精确死信队头，并保留累计尝试数。

订阅读取固定上界的有序数据库页，在 yield 之前结束数据库会话。空页后使用显式 `XREAD` 游标等待通知。通知到达、超时或 Redis 断开后均重新读取权威账本。Redis 只存序号，因此陈旧 Redis 帧不能携带过时投影。连接初始鉴权和运行中的访问期限检查由 API 层负责。

每次新建 Thread，数据库分配独立的 `thread_generation`。同名 Thread 在清除后重新建立时，订阅读页、Redis Stream key、Outbox 确认、归档 Manifest 核对与跨库回执都校验所属代际。Redis 写入唤醒和设置一天闲置过期时间在一个 Redis 事务中完成。Lease epoch 继续管理同一代 Thread 的区域接管。

## 独立数据库的领域回执

可选的来源表定义在 `domain-source-outbox.sql`。由来源产品按自己的迁移流程安装在来源 PostgreSQL，生产安装、身份授权和调度尚待产品接入。Aidrobe 同库 Ask 继续使用原来的单事务提交。来源必须是有权读取本租户真实领域状态的服务，用户、模型和客户端均无此入口。

1. 在领域写入事务内调用 `domain_outbox.enqueue_receipt`。持久化当前 Thread 代际、目标 Run、epoch、四态投影及稳定 receipt ID。传 `delivery_run=None` 时，平台在首次入账事务内为这一 Commit 创建专用同步 Run 和 Temporal 启动命令；重投和后续状态解析到同一 Run。显式传入活动 Run 时保留调用方的归属。领域事务失败时业务和 Outbox 一起回滚。同一 Thread 的来源事务按序分配队列位置。
2. 单次入口 `python -m app.infrastructure.durable.domain_outbox --tenant <uuid>` 使用环境变量 `DURABLE_DOMAIN_SOURCE_DATABASE_URL` 指向已授权来源，平台库使用应用的 `DATABASE_URL`。Worker 在短事务领取一个 Thread 的队头后释放来源连接。平台验证用户、产品、代际、epoch、活动 Run、聚合版本和状态迁移，随后在平台库一个事务中写 Inbox、Domain Commit、投影、事件和 Outbox。
3. 平台事务提交后，在来源库凭租约 token 确认。响应丢失时按原 receipt 重投。同一已落账回执可在原 Run 结束后确认。连续投递失败耗尽预算时，来源队头记录 `delivery_unavailable` 并等待核对。恢复连接并校验权威投影后可显式重投。
4. 已结束的投递 Run、过时代际、版本冲突等使来源队头停在 `needs_reconciliation`，保留原因码和后续回执。遇到 `new_run_required` 或同代 `fenced`，授权来源重新查询权威状态并获准使用活动的同步 Run 后，调用 `redrive_receipt`。该操作锁定原 Thread、代际及完整投影指纹，仅允许替换接收 Run 或 epoch。过期代际和被更新业务卡片替代的回执保留待人工裁决，平台不会将旧卡片重新置顶。独立来源的授权凭据、队列告警和源库保留/退租清理还需接入。

同代际的 Thread 已迁区时，接收端在新家区域可以确认切换前已入账的重复 receipt。首次收到的旧 epoch 回执需来源重新核对。来源队头的 wrong_home_region 可在切换接收区域后按相同回执与投影指纹重投。

## 开发环境

现有 Compose 文件提供业务 PostgreSQL、Redis 和迁移服务。可选覆盖文件 `docker-compose.durable.yml` 添加 Temporal 开发实例、独立领域 Worker 和 Redis 分发器。Temporal 历史保存在开发专用 SQLite volume，服务发布的 gRPC 和 Redis 端口仅绑定 loopback。Worker、API 应共享相同 Ask 配置及产品能力。本交付未连接或创建这些服务。

经数据库管理员按正常流程准备开发库后，部署方可使用以下组合配置。示例包含服务启动，运行时会依赖现有 Compose 的 migrate 服务。

```sh
docker compose -f docker-compose.yml -f docker-compose.durable.yml up -d api durable-worker durable-fanout
```

独立进程的入口是 `python -m app.jobs.durable_worker` 和 `python -m app.infrastructure.durable.delivery`。Worker 从环境读取 `TEMPORAL_ADDRESS`、`TEMPORAL_NAMESPACE`、`TEMPORAL_TASK_QUEUE`，默认 namespace 为 default。API 与两类 Worker 使用同一 PostgreSQL。Temporal 开发实例面向单机联调，生产部署另需持久化集群、mTLS、区域复制与故障演练。[Temporal 开发服务](https://docs.temporal.io/cli/command-reference/server) · [官方开发镜像](https://hub.docker.com/r/temporalio/temporal/tags)

## 快照、归档和清理

快照包含完整状态、消息和逐 Run 的活动、工具、步骤、Subagent、中断及未结束消息。已确认的 Interrupt Resolution 更新旧 Run 的中断状态并记录后继 Run。快照总是声明实际覆盖的 `through_seq_id`。归并在单次重建 2,048 个事件、4 MiB 输入预算或第一个尚无无损 reducer 的事件前停止；支持的完整快照最多 8 MiB。超出上限时返回先前可恢复的基态。客户端总是从该游标订阅尾部。未知插件事件、隐式 chunk 和未开放的 reasoning 语义保留在原事件尾部，完整跨语言 reducer 与大型快照对象引用仍待验收。

`archive.archive_prefix` 读取指定租户、Thread 和保留期限内可清理的连续前缀。最多 64 条、8 MiB 一个归档对象，每条记录带原始 payload、时间、源库哈希、协议版本及领域引用。S3 适配器要求 COMPLIANCE Object Lock、明确保留期及非空 VersionId。上传后读回该版本，验证对象和逐事件哈希、身份、连续性与官方事件 Schema。验证通过后写入 manifest。

`prune_verified` 每批重新读取锁定版本，校验清单、合法保全、完整快照校验和、已分发上界、保留期限及线上源摘要。使用 Thread 行锁和持久化下一次删除时间控制并发删除，每 Thread 每秒最多 64 条。快照无法无损覆盖的尾部会保留在线。

清理前，每批候选记录还会从前一个归档恢复点经过服务端同一投影 reducer 完整回放。已有相同游标的在线快照时比对校验和。清理核对线上 payload 的重新计算摘要、事件归属和逐聚合 refs。恢复点、删除及归档游标共同提交，每个 Thread 保留一个有界归档恢复点。线上清单登记发现 Thread 已被清除或替换时，将已上传的精确对象版本转入清理队列。

### 单次归档和负载控制

授权运维按租户的在线保留政策，在低峰期对一个 Thread 的明确代际执行一次操作。第一条命令创建有界恢复快照，上传并验证一段归档。第二条命令仅读取已经登记的 Manifest，再按负载和可恢复上界决定本次删除行数。两者使用明确的 S3 桶账户与版本。部署侧负责调度、跨租户总限流、监控数据发布、归档生命周期及灾备演练。

```sh
python -m app.jobs.durable_retention archive --tenant "$TENANT" --thread "$THREAD" --generation "$GENERATION" \
  --bucket "$BUCKET" --bucket-owner "$BUCKET_OWNER" --online-retention-days "$ONLINE_DAYS" \
  --object-retain-until "$RETENTION_DEADLINE_WITH_TIMEZONE"
python -m app.jobs.durable_retention prune --tenant "$TENANT" --thread "$THREAD" --generation "$GENERATION" \
  --bucket "$BUCKET" --bucket-owner "$BUCKET_OWNER" --online-retention-days "$ONLINE_DAYS" \
  --rows-per-second "$ROW_BUDGET" --policy "$POLICY_JSON" --storage-sample "$FRESH_STORAGE_JSON"
```

`--policy` 是部署维护的 JSON 对象，以下字段均必填，阈值按实测负载设定。

| 字段 | 单位与判定 |
|---|---|
| `max_wal_bytes_per_second` | 主库 `pg_stat_wal.wal_bytes` 两次采样之差除以实测秒数 |
| `max_relation_ops_per_second` | 集群 `pg_stat_io` 中 relation 的 reads、writes、extends 次数每秒增量 |
| `direct_replicas`、`max_replay_lag_bytes` | 全部预期直连物理副本的唯一 application_name 数组和最大重放滞后字节；明确单机可用空数组。连续两次采样的拓扑、streaming 状态和 replay_lsn 均须可验证 |
| `max_partition_dead_tuples`、`max_due_vacuum_age_seconds` | 当前归档序号所在叶分区的估计 dead tuples 和需 vacuum 时可接受的最长间隔。采用分区覆盖值或实例 autovacuum threshold/scale factor；达到触发线且没有近期 vacuum 或当前正在 vacuum 时暂停 |
| `max_device_iops`、`max_partition_bloat_percent`、`max_external_age_seconds` | 存储监控观测的实际设备 IOPS、目标分区膨胀百分比及其最大年龄（秒）。主库 relation 操作计数与实际设备操作各自计量 |

`--storage-sample` 由受信运维监控在同一主库上采样后原子发布为 JSON。其字段是 `thread_generation`、`partition`（物理叶分区名）、`postmaster_started_at`（数据库启动时刻）、`observed_at`（带时区）、`device_iops` 和 `partition_bloat_percent`。设备采样应覆盖承载数据及 WAL 的卷，按策略采用最繁忙卷的读写 IOPS；分区采样按组织认可的存储测量方法获取。凭据须能读取 `pg_read_all_stats` 所覆盖的主库统计。本工具不授予数据库权限。

两次 PostgreSQL 采样间隔两秒，期间释放数据库连接。统计不可读、主库切换、计数回退、所需副本缺失、外部采样缺失或过期均返回 `paused` 且保留在线记录。通过时按剩余负载比例收缩当前批次，最高使用 `--rows-per-second`；仍受快照、已分发序号、不可变归档和账本中的一秒冷却限制。任务输出 JSON，包含原因、测量值与实际删除行数。叶分区的维护交给常规 autovacuum 和受控维护窗口。[PostgreSQL 16 累积统计、复制与 I/O 视图](https://www.postgresql.org/docs/16/monitoring-stats.html)

## CI 证据

现有 CI 保持 pytest、ruff、mypy 和迁移往返。新增 `.github/workflows/durable-recovery.yml` 单独启动官方 Temporal 开发服务、Redis 以及 testcontainers PostgreSQL，使用真实存储与 Temporal Python Worker。每次运行生成 JUnit artifact。此工作树没有对应的 GitHub run ID。

| 用例 | CI 执行动作 | 核验 |
|---|---|---|
| D-01、D-05 | 独立 API 进程在收到 202 后直接退出，随后启动命令/事件分发 | 用户可在 Redis 空时获得序号 1，Temporal 按既有命令继续 |
| D-02 | 两个用例分别在 prepare 检查点和 Ask 领域事务提交后、确认 Temporal Activity 之前终止 Worker | 接管 Worker 重试；决策已提交的用例应只留下一个 Ask session 和已确认衣物卡片 |
| D-06 | 发布到 Redis 后丢弃租约持有者的确认，换新分发器 | Redis 序号去重，分发游标最终连续 |
| D-08、D-09 | 在 H=1 时启动 Thread Subscription，随后持续发生提交，最终清空隔离测试的 Redis Stream | 收到的 seq 恰好连续，重连能从 PG 恢复 |
| D-10、D-22、D-23、D-25 | 另见 `tests/durable/test_ledger.py` 中的真实 PG 并发追加、回滚和归档清理条件 | 失效游标显式异常，原子无空洞，归档对象损坏或 legal hold 阻止删除 |
| 租户隔离 | 在 testcontainers 的可回滚事务中切换到无登录权限、无 RLS 绕过权限的角色，分别查询账本父表和物理分区 | 每次仅看到当前租户，即使调用者获得子表 SELECT 权限；向另一租户插入应返回 PostgreSQL 42501 |

prepare 崩溃用例的替代 Worker 缺少模型配置，应发出 `RUN_ERROR(capability_unavailable)`。决策提交后崩溃用例使用真实 Ask 业务代码与确定性测试 LlmPort；替代 Worker 应恢复成功，且保留原始衣橱实体。常规 CI 的 `test_ledger.py` 另用第二个临时 PostgreSQL 数据库覆盖来源事务回滚、Run 无效、授权来源重定向、入账后确认丢失、重复投递和后续确认。两库同属容器内的测试实例。真实外部模型、跨端验收、S3、区域故障和性能指标分别需要独立证据。

## 遥测口径

数据面导出 OpenTelemetry API instruments。部署侧可使用自己的 SDK/exporter 注册，默认配置下 instrument 可为空操作。Trace 的 operation 为 ledger append、Outbox dispatch、snapshot rebuild、archive、prune 和 erase_version。计量标签只使用封闭的 outcome、reason 和 operation 枚举。消息、凭据、用户标识及 Provider 参数均不进入这些标签。

| 指标 | 定义 |
|---|---|
| durable.ledger.batch.events / batch.bytes | append SQL 全部成功后的本批条数与序列化字节数，调用方随后仍可回滚 |
| durable.delivery.dispatch | 实际持有有效 fencing token 的 Outbox 完成状态累计 |
| durable.delivery.page.events | 从 PostgreSQL 取出的一页可交付事件数量 |
| durable.delivery.event.age | 读取时与该页最后一个事件的 PostgreSQL 事务时间之差，包含历史回放 |
| durable.delivery.redis.fallback | Redis 读失败或外层超时后转入 PG 重新采样的次数 |
| durable.recovery.cursor.rejected | after_seq 超过高水位或落在已归档前缀中的次数 |
| durable.recovery.snapshot.tail | 返回快照后客户端仍需应用的事件数 |
| durable.retention.events / erasure | 已校验归档、已删除在线事件数量，以及每次精确版本删除的结果 |

生产 SLO 的 commit-to-live 需要 PG 实际提交时钟、客户端 ACK 与负载定义。上述事件年龄包含 catch-up，只可按该定义观察。这里没有延迟实测、压测或可用性结果。

## 删除回执与保全

版本清理入口 `python -m app.infrastructure.durable.archive_erasures` 每次最多处理指定租户一个解除保全的 sealed Thread 和一条对象版本待办，必须提供 `--tenant`、`--bucket` 和 `--bucket-owner`。同一事务完成精确版本登记及对应已封存 Thread 清理。用户在清除后新建的活动 Thread 会保留。运行会执行真实、不可撤销的 S3 版本删除。此入口没有自动挂接到开发 Compose 或定时调度。此交付未调用它。

首次归档将租户绑定到 archive authority。清理检查有待办、桶归属一致、对象键属于租户的内容寻址空间、版本明确、没有在线 manifest、租户及对应 Thread 没有法律保全。S3 返回保全 ON 或缺少明确 OFF 时延后处理。COMPLIANCE 期限尚未届满时保存下一次核对时间。执行时仅指定目标 VersionId，随后使用相同租户对象前缀列举版本与 delete marker，核实该版本确已消失后才移出待办。回执保存租户和键/版本的 SHA-256、结果与核查时间。S3 超时或响应丢失可以安全重查。

备份与副本需要独立登记保留政策、法律保全、备份过期以及还原后重放删除记录的流程。对象版本清除不证明快照副本或历史备份已清除。若在对象上传与 manifest 登记之间发生进程崩溃，后续重试以条件 PUT 复用同一内容地址；永久退租前还需按 tenant 前缀列举孤立版本、对账并归入合法的删除请求。轮换或移动归档桶前必须迁移 manifest、清理队列和权限绑定。

## 历史 Replay

`POST /platform/v1/threads/{id}/replay` 在游标早于在线前缀时默认返回 410。经鉴权的请求显式设置 `allow_archive: true` 才会读取历史对象。每个响应至多包含一片归档中的连续前缀，使用响应的 `next_after_seq` 分页至最初固定的 `through_seq`。历史 Replay 不调用任何 Workflow 或 Tool。

后端从已登记的租户 archive authority 选择桶，核验精确版本、内容寻址键、Object Lock 模式、对象及事件哈希、协议和序号。S3 读取期间释放数据库连接。返回前再次检查用户、Thread、产品、清单和租户桶绑定。对象未就绪、损坏或无法确认版本时返回 503。默认使用服务端 AWS 凭据链，可通过 `DURABLE_ARCHIVE_BUCKET_OWNER` 固定 12 位 AWS 账号。客户端请求无法指定桶、URL 或凭据。

## 本轮新增的持久化边界

- **Provider 文本流**。每个 Run 的 narrative 行保存 message_id、正文摘要和 applied_chars。START 与初始记录一起提交；每次 CONTENT 经 append_batch 将事件、Outbox 与新偏移一同提交。HTTP 等待、背压及取消等待均在事务外。重试按既有记录补齐；普通订阅只读事件账本。模型返回 usage 时按收据更新，否则使用有标记的估算；这是 Worker 级并发门槛和既有软预算，真实端到端耗时与账单需实测。
- **试穿**。领域 job 可早于任何观察 Run 存在。`async_jobs.payload.provider_effects` 按生成代数与渲染序号记录幂等键、输入摘要、pipeline、尝试及 Provider 收据。未核定结果在核对期间保留预算。上传前登记本次对象键的延后清理，资产采用、job 完成和解除清理同事务；失去租约的上传不能覆盖新尝试采用的键。查询或下载不占用领域事务。观察仍从权威资产状态产生 Activity。签名样本仅用于 fake 合约，真实供应商需要提供查询及回调规范。
- **DAG**。复用 0063 的 agent_run_nodes 和 agent_checkpoints。节点执行 ID 绑定 workflow、父调用、图版本和稳定节点名。子调用边界事件与对应的节点写入同事务。输入输出为内部引用，公开事件带标准 subagentRunId；嵌套开始事件另带 parentSubagentRunId。
- **Tool**。agent_tool_executions 保留业务去重键、实际调用标识、参数/结果摘要、attempt 和核对状态。0067 在 0066 后新增日历收据，记录创建的计划、原始版本和补偿时间，并通过外键随用户或效果记录清除。0068 回填原 Tool 调用关联并记录后续跨 Run 重用。每个 tenant/run/call 只能指向一个效果；重复 Run 可凭本 Run 的绑定读到原收据。补偿中的读取返回 in_flight，补偿结果不明返回 manual_review。两份迁移均未在本机执行。逻辑恢复或手工编辑导致版本无法匹配时须人工核对。跨租户请求在 Tool 和领域存储各自校验。

数据流和系统验收条件见 [ADR 010](../architecture/adr/010-provider-execution-and-tool-recovery.md) 与 [续接审查](continuation-audit.md)。
