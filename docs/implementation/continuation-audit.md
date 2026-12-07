# Durable Agent OS v2.1 续接审查与交付边界

工作区的 Git 基线为 14b4d1276af6c59bacad15f5ef9b7670e0728947。本轮开始时有 8 个 tracked 文件已修改，未跟踪成果包含平台模块、0062–0066 迁移、协议、CI 配置、测试和文档。本轮继续在原分支上实施。[完整目标架构与验收标准](../architecture/durable-agent-os-v2.1.md)

## 本轮交付与剩余工作

当前分支仍为 `feat/durable-agent-os-v2.1`。下表以本轮工作区源码为准，下面保留上一轮接手基线。implemented 表示已有调用路径和对应测试材料。运行、性能和设备通过均须独立记录。

| 范围 | 状态 | 当前实现或阻塞条件 |
|---|---|---|
| Track B 的生产者、背压、显式取消及重放 | implemented | OpenAI Responses、Qwen Chat Completions 使用原 httpx Provider 配置。只放行匹配已确认正文的片段。消息、进度和已提交前缀可恢复；仅首次派发，崩溃后用确定性后缀收尾。 |
| 真实模型验收 | partially verified | 2026-12-07 在隔离 Compose 中使用 Qwen + QWeather 完成一次合成用户真实 Ask：Run committed、Qwen 13,380 tokens、11 个事件、93 字 canonical answer；SSE 与 Conversation GET 字节一致。iOS 从历史恢复同一答案/天气/衣物卡，没有额外 Ask。该结果不等于持续负载或生产 Provider 验收。Track A 的旧 Ask 事务仍横跨一次完整模型调用。 |
| 领域试穿任务与 Durable Activity | implemented | 产品 job 保留计费接纳和 owner 边界，按租约和每次渲染分别核对。失败、未知、取消及最终入库各有处理。 |
| 试穿 Provider 和回调 | adapter-only | 开发 Fake、异步 port、HMAC 回调样本、按绑定 ticket 主动查询。生产供应商、正式回调入口及签名规范尚缺。 |
| 版本化 DAG 与 Subagent | implemented | 内部注册的有限图支持多层子图、并行、汇合和检查点。Ask 使用兼容旧 History 的决策定义。通用叶节点为只读 Activity，具备超时/重试预算。取消和终结的整棵子图保留原历史，自动重开已终结子树未实现。 |
| Tool OS | implemented | 注册、权限及 Schema 判定、产品限定的效果键、参数指纹、收据核对和可逆 binding。日历 Tool 可将未变动且未穿着的本次新计划软取消，保留原计划 ID 和日期唯一键，可由既有编辑入口重新启用；Ask 的计费结果未知时交人工。 |
| MCP / A2A、多产品写操作自动适配和 Saga 编排 | not started | 尚无注册的生产 MCP/A2A Provider 或任意写工具的通用补偿计划。 |
| 第二产品接入 | adapter-only | 合成记录插件、注册模板和独立权限/读取一致性用例已提供。生产产品与双方的发布证据仍缺。 |
| 真实双端、多区域和 SLO | partially verified | iOS CI、SwiftUI Simulator 的 canonical Ask 历史恢复和原生天气/衣物组件验收已通过；RN Web/Expo、Android、跨设备并发、独立区域仲裁与复制、基准集群及 SLO 压测仍未验收。 |

测试材料位于 tests/durable/test_{provider_stream,dag_recovery,tryon_workflow,tool_gateway,outfit_plan_tool,plugin_conformance}.py、tests/services/test_tryon_provider_effect.py。2026-12-07 最新后端提交 3b724df 的常规 CI、Durable Recovery 和四语言 Wire Contract 均通过：Testcontainers 2,465 passed / 11 skipped；Import Pipeline 393 passed；TypeScript、Swift、Kotlin、Python 各自完成 98 份冻结二进制语料的解码往返。详见 ../integration/CANONICAL_ASK_LIVE_ACCEPTANCE.md。

本轮文件级核对使用 Python 3.12 解析了含上一轮成果在内的 92 个 Python 文件与 392 个 JSON 文件。478 项冻结清单摘要匹配；新增跨端失败向量的 11 帧通过官方事件与交付 Envelope 的 Schema 检查。13 个 Durable OpenAPI 操作对应实际路由。API 的启用与禁用工具样例和目录一致，产品 OpenAPI JSON 与项目格式的 YAML 序列化一致。迁移静态图单头为 0068，本轮新增 0067 和 0068。Worker 注册符号和 DAG 示例参数已按源码核对。

### 待执行的系统验收

| 验收 | 操作与证据 | 通过标准 |
|---|---|---|
| 第二真实产品 | 用产品自己的域库注册一个只读节点、一个需授权的写 Tool 和领域收据。以双租户交叉读取、重复调用、收据丢失、并发修改和补偿为输入；保存产品版本、脱敏调用记录和 CI 链接 | 越权均被拒绝；相同业务键仅一次效果；回执丢失可读回；变更后的领域记录不被自动撤销；客户端能按该产品 schema 恢复 |
| 多区域 | 隔离环境建立两个写候选和独立仲裁，记录复制方式。向同 Thread 并发提交并保存客户端已确认游标，在提交前后分别断开主区域，切换流量并恢复旧主。比对两个区域账本、Outbox、Temporal 和业务效果 | 同一 epoch 无双写；旧写入被拒；全部已确认的事件和关键提交可回读，RPO 为 0，从故障注入到新写成功 RTO < 60 s |
| 客户端 | AGY 记录 RN Web 浏览器、Expo 设备和 SwiftUI 真机版本。在同 Thread 重放新旧 fixtures，在 CONTENT 与 END 之间断网、杀进程、重连，再做跨设备取消与 Resume。iOS canonical Ask 历史恢复已完成一次 Simulator 验收 | iOS 已验证 canonical answer、天气组件、衣物卡与无重复 Ask；完整 D-21–D-30 的两端逐帧 reducer/cursor 输出、RN Web/Expo/Android、断网切后台和跨设备并发仍需验收 |
| SLO | 在隔离集群固定 Provider、模型、设备、区域、连接池与版本。从低并发升到目标生产并发，分别记录预热后的 live Thread、新建 Thread、同一热 Thread 以及 1,000 事件积压。按接受、领域 commit、首个 Activity、首个 CONTENT、commit 到客户端实收打点，并采集数据库提交数、WAL、排队与错误率 | 接受 P95 < 150 ms，live 首 Activity P95 < 250 ms，确认后首字 P95 < 500 ms，fanout P95 < 100 ms / P99 < 300 ms，1,000 事件追赶 P95 < 500 ms。按窗口而非 token 计文本事务，已提交丢失与客户端重复效果均为 0。记录实际并发、时长、样本量、P95/P99 和误差 |

### 本轮变更文件

路径均相对于本 worktree。大括号内的名字共用同一路径前缀。

| 范围 | 文件 |
|---|---|
| 模型流与决策 | `app/application/ports/llm.py`、`app/application/durable/{narrative_stream,runtime_stream}.py`、`app/infrastructure/llm/{openai_llm,qwen_llm,text_stream}.py`、`app/infrastructure/durable/runtime_activities.py`、`app/config/settings.py`、`.env.example` |
| 产品试穿 | `app/application/ports/tryon_provider.py`、`app/application/{paid_generation_admission,purchase/request_static_preview}.py`、`app/infrastructure/vision/fake_tryon_provider.py`、`app/infrastructure/durable/tryon_{activity,workflow,effects,upload}.py`、`app/infrastructure/workers/static_tryon_worker.py`、`app/infrastructure/persistence/repositories/outfit_visual_repo.py`、`app/infrastructure/storage/object_key.py`、`app/presentation/api/v1/routers/visual_preview.py` |
| DAG 与进程 | `app/application/durable/dag.py`、`app/infrastructure/durable/{workflow,dag_activities,dag_workflow}.py`、`app/jobs/durable_worker.py`、`docker-compose.durable.yml` |
| Tool | `app/application/durable/{tools,tool_catalog}.py`、`app/application/ask/{butler,tools}.py`、`app/infrastructure/durable/{runtime_effects,tool_gateway,outfit_plan_tool}.py`、`app/presentation/api/durable.py`、`alembic/versions/{0067_durable_plan_receipts,0068_durable_tool_calls}.py` |
| 模板、合同和向量 | `examples/durable_plugin/{adapter.py,README.md}`、`contracts/durable-profile/{tool-manifest.schema,frontend-tools}.json`、`contracts/fixtures/{http/exchanges,providers/tryon-contract,dag/nested-read,plugins/record-lookup,scenarios/verified-stream-error}.json`、`contracts/fixtures/scenarios/README.md`、`docs/openapi.{json,yaml}` |
| 验证与交接 | 上述七个测试文件、`.github/workflows/durable-recovery.yml`、`docs/architecture/adr/010-provider-execution-and-tool-recovery.md`、`docs/integration/{AGY_FRONTEND_HANDOFF,CLIENT_CONTRACT_MATRIX}.md`、`docs/implementation/{continuation-audit,runtime-map,data-plane}.md` |

## 上一轮完成度矩阵

“已有实现”表示有可定位的生产代码入口。涉及数据库、工作进程或客户端的运行结果以对应 CI、设备或部署证据为准。

| 范围 | 接手时已有实现 | 续接后的实现和审查结论 | 仍需验证或建设 |
|---|---|---|---|
| 官方协议与 Durable Profile | 上游 Schema、Proto、canonical corpus、独立 Envelope 和四种 Binding | 对照固定上游提交核验 478 个文件；收包兼容同主版本的未知可选字段和消息变体，出站严格校验。独立 OpenAPI、HTTP 交互样本与四语言 wire 检查覆盖 SDK 边界；2026-12-07 四语言 CI 对 98 份冻结二进制样本全部通过 | 全量跨语言 reducer 状态、RN Web/Expo/Android 和更多真实客户端故障恢复复测 |
| Thread、Run 与访问控制 | FastAPI、个人租户映射、Run 幂等、校验域 revision 的入口 | 同名重建由 Thread 代际和内部 Workflow ID 隔离；接纳、取消、订阅及归档重放均可防止复用陈旧指令。账号清除、封存和写入序列化 | 组织租户、设备级委托、生产角色配置与真实身份系统验收 |
| 账本与分发 | 32 个 Hash 分区、连续序号、逐事件 Outbox、按 Thread 领取和 Redis 唤醒 | PostgreSQL 读页核对顺序和摘要；重建后 Redis 通知按代际隔离；失效分发者不能推进新进度。恢复失败时保留队头及定向重投入口 | 峰值写入、热 Thread 压力、分发 SLO、报警与跨区域单写仲裁 |
| Snapshot、保留与删除 | 安全投影重建、归档 Manifest、不可变对象、限速清理和 Legal Hold | 删除前逐事件回放、核对本地 payload 和聚合引用；上传与账号清除竞争时登记精确对象版本。持有旧游标的客户端得到可恢复的错误 | 存储供应商与备份生命周期、孤立版本盘点、租户保留策略的定时作业和生产负载证据 |
| Temporal 与 job_runtime | WorkflowEnginePort、命令 Outbox、Ask Child Workflow、Activity、产品任务观察 | 先持久化 Tool 预留，区分未派发/结果未知/已完成；恢复已提交决定、版本化检查点与叙述进度；按两个权威来源比对 Run 索引；真实 Temporal、Redis、PostgreSQL 的 Durable Recovery CI 已通过 | 可配置 DAG、自动重开已终结子树、生产供应商状态查询与 Saga、Temporal 集群及灾备演练 |
| 领域事务 | Ask、业务数据、事件和 Outbox 可共享一次 PostgreSQL 事务；跨库 Inbox 已有 | 来源 Outbox 与业务写同事务，平台独立事务原子入账后确认来源。回执可用内部同步 Run 投递；四态转移、重复确认、旧 Run 取消及陈旧聚合均有处理 | 第二个真实产品、来源凭据配置、运维调度、真实端到端对账及用户可见保存结果 |
| Aidrobe、Tool 与进度 | Ask 入口、Butler 只读工具、衣物归属核验、导入 worker、静态试穿任务和原生卡片绑定均有代码 | 已确认的衣物实体进入权威投影和有依据的文字说明。Track B Provider token 流、微批边界、Activity 阶段、前端工具完整回执和跨设备中断在持久化路径中处理；Qwen 真实流式 Ask 已完成一次隔离验收 | Track A 旧 Ask 事务仍横跨模型调用；生产试穿供应商、内部 Tool 逐项审计与通用补偿、模型调用期间的事务拆分仍待实现 |
| 安全、可观测与运维 | 出站白名单、RLS、OpenTelemetry API、元数据检查器与回放 | 增补非表所有者访问物理分区、误投回执、重复身份、摘要和索引分歧用例。运维比对可在单个 Run 上只读执行 | KMS、字段级敏感数据保护、组织同意策略、成本分项凭证、图形化 Studio、评测、灾备、真实 SLO |
| 客户端 | 两端已有业务界面，客户端仓库由 AGY 负责 | 已按原生组件和实际协议写入 handoff、能力矩阵、D-21–D-30 与跨库同步 Run fixtures；iOS CI 和 canonical Ask Simulator UI 恢复已通过 | RN Web/Expo 与 Android 接入、完整 D-21–D-30 的逐帧 reducer/cursor 输出、断网切后台、跨设备并发及业务 UI 实测 |

## 上一轮模块与依赖

```mermaid
flowchart LR
    Schema["固定上游 Schema、Protobuf 与 Durable 合同"] --> API["FastAPI 接纳与订阅"]
    API --> PG["PostgreSQL 命令、事件与 Outbox"]
    PG --> Dispatch["分发 Worker 与 Redis 唤醒"]
    PG --> Temporal["Temporal Run、Child 与 Activity"]
    Temporal --> Ask["Aidrobe Ask、Tool 与领域事务"]
    Ask --> PG
    Source["独立领域数据库与来源 Outbox"] --> Inbox["Inbox 与同步 Run"]
    Inbox --> PG
    PG --> Projection["快照、归档与只读 Replay"]
    Projection --> Clients["AGY ThreadSession 与原生组件"]
    Dispatch --> Clients
```

路由入口在 app/presentation/api/durable.py，协议、输入、Tool 与公开事件策略在 app/application/durable/。事件、归档、工作流、跨库回执和运行状态比对在 app/infrastructure/durable/。现有产品任务只由原执行者派发，Durable 观察 Run 把已落库的阶段转成 Activity。Ask 节点使用服务端前态和 fencing token 裁决领取、结算、取消及迟到回写。单聚合写入支持独立 If-Match，已接纳请求在业务版本前进后仍可按原键重试。实际代码位置、命令与测试条件分别见 [运行时映射](runtime-map.md)、[数据面](data-plane.md) 和 [代际与对账 ADR](../architecture/adr/009-thread-generation-and-run-reconciliation.md)。

归档运维入口 app/jobs/durable_retention.py 每次处理一个租户、Thread 和代际。它读取 PG16 的 WAL、关系 I/O、直连副本重放差距和叶分区 vacuum 状态，还要求提供绑定分区与数据库实例的新鲜设备 IOPS 和膨胀采样。超载缩批或暂停，缺少所需观测时保留线上记录。区域接管目前只覆盖同一写主上的空闲 Thread。旧区域即使知道新 epoch 也无法通过账本写入条件，已入账的旧回执仍可去重确认。尚无跨区域复制或故障接管实测。

## 上一轮依赖、迁移和用户数据影响

- pyproject.toml 与 uv.lock 同时登记 Temporal Python SDK、Protobuf、JSON Schema、JSON Patch、OpenTelemetry API 和开发类型声明。分别用于持久调度、编码、结构校验、投影和遥测。冻结的官方描述符直接驱动编码解码，升级时需复核上游摘要及四语言语料。现有 Redis 与 PostgreSQL 依赖复用。锁文件的存在只说明解析结果，无安装、构建或供应链审计结论。
- 本次读取到的锁定版本为 temporalio 1.37.0、protobuf 7.36.2、jsonschema 4.26.0、jsonpatch 1.48、opentelemetry-api 1.45.3。官方协议提交与 Schema digest 独立固定。[上游冻结源](../../contracts/ag-ui/1.0/README.md)
- Dockerfile 将 contracts 放入运行镜像，FastAPI 从中读取 Schema 并提供独立合同。docker-compose.durable.yml 是可选开发覆盖，另启 Temporal、领域 Worker 和事件分发器。应用没有在 API 生命周期内代启这些服务。部署须对应配置命名空间、队列、数据库及家区域；跨库来源地址独立可选。未改 .env 或运行服务。
- 0062–0065 在接手时属于未提交草案。0062 的复合外键、分区 RLS、代际与归档表，以及 0065 的产品状态触发器，需要随整个迁移链实测。0066 为内部同步 Run 登记来源提交的延迟外键。来源库的 [Outbox DDL](domain-source-outbox.sql) 是独立安装材料。若有环境已用相同 revision 安装过早期草案，Alembic 不会重新执行编辑过的历史版本；该环境需要基于实际表和存量归档的前向迁移。当前工作区没有这样的环境证据。
- clear_user_data 和 user_purge_worker 现在纳入平台数据，并锁定用户以协调并发。被保全的 Thread 封存并隔离读写；归档对象删除有独立回执和保留期限。运行身份必须能读写相应范围。RLS 测试用普通角色和实际物理分区检验隔离；表所有者与后台运维身份的权限仍属于部署边界。

## 上一轮验证材料

| 场景 | 已交付的自动化材料 | 仍缺的证据 |
|---|---|---|
| D-01–06、D-08–09、D-12、D-17–19 | test_live_recovery.py、test_runtime_effects.py、test_ledger.py。包含真实进程在检查点或领域提交后退出、独立 Worker 接管、确认丢失、触达 Child 的取消、重建 Redis 之后从账本追赶。Provider 在测试中受控 | 针对当前工作区的 GitHub run，真实供应商超时/核对，以及断网真机恢复 |
| D-07、D-20、D-26–27 | 有多 Run 顺序、重复帧、游标持久化和已有/新建 Thread 的交接语料。后端用例检查从 0 补齐 | 端侧在 reducer 与游标提交之间崩溃、前后台切换、连续性恢复与单连接的实测 |
| D-10–11、D-13–16 | test_platform_http.py、test_ledger.py、test_runtime_effects.py。检查游标过期及快照、旧检查点、代际与 epoch、两端竞争及缺项 Resume、幂等指纹 | 多区域物理切换、组织租户授权与全部产品版本升级 |
| D-21–25 | test_runtime_stream.py、test_ledger.py、test_archive_erasures.py。覆盖超时 flush 与消息边界、并行批次回滚、阶段变更、归档校验与保全 | 真实 Provider 流量、压测数据库 WAL/IOPS、已配置副本与归档存储的保留/恢复演练 |
| D-28–30 | test_runtime_effects.py、test_platform_http.py、test_ledger.py 和 domain-sync-run.json。覆盖跨产品 Tool 键、独立数据库、投影四态与内部同步 Run | 第二个生产产品的实际接入，双端 reducer 与用户业务验收 |

常规 CI 文件为 .github/workflows/ci.yml，包含 pytest、ruff、mypy 和 Alembic upgrade → downgrade → upgrade。Durable Recovery workflow 提供独立 Temporal、Redis、PostgreSQL 及进程退出测试。Durable Bindings workflow 生成四种语言的绑定并检查 98 份上游二进制样本。静态合同检查覆盖 13 个 operation、28 组 HTTP 样例及 40 个 JSON 请求或响应体。五条跨端场景共 47 帧。最新证据：CI https://github.com/U2SG/aidrobe-BE/actions/runs/47817797511、Recovery https://github.com/U2SG/aidrobe-BE/actions/runs/47817797280、Wire https://github.com/U2SG/aidrobe-BE/actions/runs/47817797204；当前 PR 头为 3b724df。性能 SLO、多区域和生产供应商仍没有实测结论。

AGY 可从 [接入说明](../integration/AGY_FRONTEND_HANDOFF.md) 与 [客户端矩阵](../integration/CLIENT_CONTRACT_MATRIX.md) 开始实现，经同一套样本核对两端。产品上线验收仍需真实环境、CI 与客户端运行证据。

收尾静态核对使用 Python 3.12 解析工作区涉及的 57 个 Python 文件、387 个 JSON 文件以及项目 TOML。0061 → 0066 的 revision 链连续，13 个 OpenAPI 操作与路由装饰器逐项相符。冻结清单 478 条 SHA-256 匹配，标准和 Durable 两个黄金二进制帧的四字节长度与负载长度一致。工作区有 8 个 tracked 修改和 585 个未跟踪文件，暂存区为空。
