# Durable Agent OS v2.0

## 基于 AG-UI 1.0 的持久化、多端原生、可恢复、可审计 Agent 交互操作系统

- **版本**：v2.1（运行时实操细则强化版）
- **架构状态**：完整目标态（Full Target Architecture）
- **协议基线**：AG-UI 1.0 Frozen Specification
- **首个领域插件**：Aidrobe（Web + 原生 iOS + FastAPI）
- **目标形态**：多产品、多租户、多运行时、多端、多区域的 Agent 平台
- **设计原则**：不以团队规模、工期或“先做一个缩水版
  v1”为边界；直接定义完整系统，再按技术依赖关系组织构建。
- **本文件性质**：目标架构、协议约束、数据模型、运行时语义、接口契约、工程组件和验收标准。不是当前代码现状报告。

------------------------------------------------------------------------

# 0. 执行摘要

本项目不是“给 Aidrobe 接入 AG-UI”，也不是把现有 Agent 改造成某一种框架。

目标是建设一套独立于具体业务产品、Agent 框架和客户端 UI 技术的 **Durable
Agent OS**：

- AG-UI 1.0 是标准交互协议；
- Durable Kernel 是持久化执行与事件交付内核；
- Domain Plugin 是各产品的业务能力适配层；
- Web / iOS / Android / Desktop / CLI 是不同的原生客户端；
- MCP、A2A、模型服务、视觉服务和企业 API 是外部能力来源；
- Event Ledger、Workflow Engine、Checkpoint、Outbox 和 Observability
  共同保证长任务可恢复、可追踪、可审计。

Aidrobe 是第一个完整验证产品。未来 Startrips、Bytellar 或其他 Agent
产品接入时，只需实现领域插件和对应原生 UI，不应重新建设 Agent
交互、执行恢复、事件同步和观测基础设施。

## 0.1 十项不可妥协的架构决策

1.  **AG-UI 原生兼容，不分叉协议。** 官方 JSON Schema
    是标准事件结构的唯一来源。平台扩展必须独立命名、独立版本、独立媒体类型，不得把扩展字段伪装成
    AG-UI 1.0 标准字段。
2.  **执行生命周期与连接生命周期彻底解耦。** HTTP
    断开只代表客户端暂时离线，不代表 Agent 任务取消。
3.  **事件先持久化，再广播。** PostgreSQL Event Ledger
    是事件事实来源；Redis Streams 只承担低延迟分发，不承担最终事实存储。
4.  **运行时必须真正 Durable。** 不允许只靠 FastAPI 进程内
    `asyncio.Task`、内存队列或 `TaskGroup` 承担生产级任务恢复。
5.  **副作用按至少一次执行设计。** 通过幂等键、效果账本、外部 Provider
    幂等能力和结果核对避免重复业务效果；不宣称任意外部系统都能获得数学意义上的
    exactly-once。
6.  **领域数据与 Agent UI State 分离。** AG-UI Shared State
    是客户端投影，不是业务数据库，也不是授权写入口。
7.  **保留每个产品的原生 UI。** 协议统一不等于组件统一；Web 与 iOS
    可以展示相同业务语义，但使用各自最合适的组件。
8.  **现有 Agent 和 Tools 通过 Adapter 接入。**
    不以建设平台为理由强制拆分或重写现有 Agent。
9.  **安全策略位于服务端。** 客户端 Tool、模型输出、状态 Patch
    和所有外部输入均不可信。
10. **从第一天按多产品、多租户、多区域设计。**
    单产品部署只是平台的一种运行配置，不是架构边界。

## 0.2 AG-UI、Durable Kernel 与领域业务的边界

| 层                       | 负责什么                                                                    | 不负责什么                                          |
|--------------------------|-----------------------------------------------------------------------------|-----------------------------------------------------|
| AG-UI 1.0                | Agent 与应用之间的标准事件、Run Input、工具事件、状态事件、Interrupt/Resume | 数据库持久化、断点续传、业务权限、任务调度、UI 组件 |
| Durable Delivery Profile | 事件游标、回放、重连、事件序号、持久化投递                                  | 修改 AG-UI 事件语义                                 |
| Durable Execution Kernel | Run 生命周期、工作流恢复、Checkpoint、Tool 幂等、事件账本                   | 具体产品业务规则                                    |
| Domain Plugin            | 领域上下文、业务 Tools、规则校验、领域事务、领域投影                        | 通用连接管理、通用事件账本                          |
| Client SDK               | 协议解析、状态机、续传、去重、原生 UI 绑定                                  | 服务端权限裁决、领域数据最终写入                    |
| Product UI               | 原生业务组件、交互体验、用户确认                                            | 自行推断服务端执行成功或伪造权威状态                |

------------------------------------------------------------------------

# 1. 设计范围与术语

## 1.1 目标能力

最终系统必须完整支持：

- AG-UI 1.0 全量 31 种事件及其行为规范；
- HTTP + SSE 和官方 HTTP + Protobuf 标准 Binding；
- 平台级 Durable SSE 与 Durable Protobuf 扩展 Binding；
- Thread、Run、Subagent、Tool、Activity 的全链路身份与关联；
- 持久化事件账本、严格单调游标、事件回放、快照和增量恢复；
- 连接断开、客户端切后台、进程重启、Worker
  崩溃、节点迁移和区域故障恢复；
- Durable DAG / Workflow、子 Agent、并行 Tool、超时、重试、取消和补偿；
- Interrupt / Resume、人工审批、冲突处理和长时间挂起；
- 多端状态同步、跨设备镜像和并发编辑；
- 双轨结构化决策与自然语言流式解释；
- 领域插件、Tool Catalog、Capability Registry 和多产品复用；
- 多租户隔离、权限、审计、隐私、安全和合规；
- OpenTelemetry、事件回放、离线评测、成本归因和生产运维；
- 多区域部署、Thread Home Shard、故障转移和数据恢复。

## 1.2 规范用词

本文件中的 MUST、MUST NOT、SHOULD、SHOULD NOT、MAY
表示本平台设计要求。它们不改变 AG-UI 官方规范的含义。

所有 AG-UI 结构必须以固定版本的官方 Schema
和行为规范为准。本文件中的平台扩展仅在明确标注的 Durable Profile
范围内生效。

## 1.3 关键术语

- **Thread**：一个持久化对话和交互空间，可包含多个
  Run、多个客户端和多次恢复。
- **Run**：一次独立 Agent 执行。中断后恢复必须创建新的 Run，并通过 AG-UI
  `resume` 传递回答。
- **Subagent Invocation**：一个 Run 内部的一次子 Agent
  调用。每次调用有独立 `subagentRunId`。
- **Workflow**：Durable Runtime 中承载 Run 的持久化执行实例。
- **Node**：Workflow/DAG 中一个可恢复的执行节点。
- **Tool Execution**：一次工具调用的实际执行记录，与模型生成的 Tool Call
  事件分离。
- **Event**：符合 AG-UI 1.0 Schema 的标准事件。
- **Platform
  Envelope**：平台传输层附加的游标、区域、领域版本等元信息，不属于 AG-UI
  标准事件。
- **Domain
  Revision**：领域聚合根的乐观锁版本，例如一套搭配的版本。Revision
  属于具体聚合，不存在天然适用于整个 Thread 的单一业务 Revision。
- **Projection**：从权威业务数据和事件构建的、可发送给客户端的安全状态视图。
- **Checkpoint**：可用于恢复 Workflow 节点的持久化执行现场。
- **Effect
  Ledger**：记录外部副作用是否已经发生、是否确认、是否需要核对或补偿的账本。

------------------------------------------------------------------------

# 2. 完整目标态系统架构

## 2.1 总体架构

``` mermaid
flowchart TB
  subgraph Clients["A. 原生客户端层"]
    WEB["Web / PWA<br/>TypeScript SDK + Web UI"]
    IOS["iOS<br/>Swift 6 SDK + SwiftUI"]
    AND["Android<br/>Kotlin SDK + Compose"]
    DESK["Desktop / CLI / Future Clients"]
  end

  subgraph Edge["B. Global Edge & Identity"]
    EDGE["API Gateway / WAF / Rate Limit"]
    AUTH["Identity / Tenant / Device Auth"]
    ROUTER["Thread Home-Shard Router"]
  end

  subgraph Protocol["C. Protocol & Durable Delivery"]
    AGUI["AG-UI 1.0 Adapter<br/>Schema / Event / Run Input"]
    SSE["Durable SSE Binding"]
    PB["Durable Protobuf Binding"]
    CURSOR["Cursor / Replay / Catch-up"]
    PROJ["Projection & Sanitization"]
  end

  subgraph Kernel["D. Durable Agent OS Kernel"]
    CTRL["Run & Thread Control Plane"]
    WF["Durable Workflow Engine"]
    DAG["DAG / Subagent Orchestrator"]
    TOOL["Tool Execution Gateway"]
    HITL["Interrupt / Approval / Resume"]
    POLICY["Policy / Permission / Consent"]
  end

  subgraph Data["E. Durable Data Plane"]
    PG[("PostgreSQL<br/>Event Ledger + Domain Metadata")]
    OUTBOX["Transactional Outbox"]
    REDIS[("Redis Streams<br/>Hot Fanout Cache")]
    OBJ[("Object Storage<br/>Snapshots / Large Artifacts")]
    TEMPORAL["Workflow Persistence"]
    ANALYTICS[("Analytics / Evaluation Store")]
  end

  subgraph Plugin["F. Product Domain Plugins"]
    AID["Aidrobe Domain Plugin"]
    STAR["Startrips Domain Plugin"]
    BYT["Bytellar Domain Plugin"]
    FUTURE["Future Product Plugins"]
  end

  subgraph External["G. External Capability Plane"]
    MODELS["LLM Providers"]
    MCP["MCP Tools / Servers"]
    A2A["A2A Agents"]
    VISION["Image / Video / Vision Services"]
    API["Business APIs / Databases"]
  end

  WEB & IOS & AND & DESK <--> EDGE
  EDGE --> AUTH --> ROUTER
  ROUTER --> AGUI
  AGUI --> SSE & PB
  SSE & PB --> CURSOR
  CURSOR <--> REDIS
  CURSOR <--> PG
  AGUI --> PROJ
  PROJ --> Clients
  AGUI --> CTRL
  CTRL --> WF
  WF <--> TEMPORAL
  WF --> DAG
  DAG --> TOOL
  DAG --> HITL
  POLICY --> TOOL
  POLICY --> HITL
  CTRL --> PG
  DAG --> PG
  TOOL --> OUTBOX
  OUTBOX --> REDIS
  OUTBOX --> PG
  PG --> OBJ
  PG --> ANALYTICS
  DAG --> AID & STAR & BYT & FUTURE
  TOOL --> MODELS & MCP & A2A & VISION & API
```

## 2.2 分层职责

### A. 原生客户端层

客户端只负责：

- 用户输入和多模态采集；
- 订阅 Thread 事件；
- 维护最后确认的事件游标；
- 运行经过授权的 Frontend Tools；
- 渲染原生业务组件；
- 提交用户确认、审批、编辑和 Resume；
- 在连接恢复后追赶服务端状态。

客户端 MUST NOT 将本地临时状态伪装成已提交的领域数据。

### B. Global Edge & Identity

负责：

- 用户、租户、产品和设备身份认证；
- API Gateway、WAF、限流和反滥用；
- Thread Home-Shard 路由；
- 设备会话与连接管理；
- 访问令牌轮换；
- 跨区域请求路由。

### C. Protocol & Durable Delivery

负责：

- AG-UI 1.0 输入和事件的严格校验；
- 官方标准 Binding；
- Durable SSE / Durable Protobuf 扩展；
- 事件序号和游标；
- 事件重放、快照和追赶；
- Projection Sanitizer；
- 标准协议与平台扩展之间的转换。

### D. Durable Agent OS Kernel

负责：

- Thread / Run 状态机；
- 持久化 Workflow；
- DAG、Subagent 和 Tool 调度；
- Interrupt、Approval、Resume；
- Tool 权限和用户同意；
- 执行取消、重试、超时和补偿；
- 执行恢复与故障接管。

### E. Durable Data Plane

负责：

- 权威事件账本；
- Outbox；
- 业务执行元数据；
- Workflow 持久化；
- 快照、归档和大型产物存储；
- 低延迟事件扇出；
- 指标、日志、Trace 和评测数据。

### F. Product Domain Plugins

每个产品负责自己的：

- Agent Runtime 适配；
- 领域上下文；
- Tool Catalog；
- 业务规则；
- 权威数据读写；
- 领域状态投影；
- 领域特定的 UI 组件元数据。

### G. External Capability Plane

接入模型、MCP、A2A、视觉服务、外部 API 和数据库。所有外部调用必须经过
Tool Execution Gateway 或明确授权的 Provider Adapter。

------------------------------------------------------------------------

# 3. AG-UI 1.0：标准协议层

## 3.1 标准基线

AG-UI 1.0 是冻结的正式协议版本。其机器可读 JSON Schema
是事件结构的唯一来源，行为规范负责事件顺序、生命周期、错误处理、兼容性和处理规则。

平台必须固定：

- 官方仓库：`https://github.com/ag-ui-protocol/ag-ui`
- 官方规范：`https://docs.ag-ui.com/spec/1.0`
- 官方 Schema：`https://docs.ag-ui.com/spec/1.0/schema.json`
- 官方 HTTP +
  SSE：`https://docs.ag-ui.com/spec/1.0/basic/transports/http-sse`
- 官方 HTTP +
  Protobuf：`https://docs.ag-ui.com/spec/1.0/basic/transports/http-protobuf`

AG-UI 1.0 的 31 种事件、八个事件家族：

| 事件家族             | 事件                                                                                                                                                                        |
|----------------------|-----------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| Run / Step Lifecycle | `RUN_STARTED`、`RUN_FINISHED`、`RUN_ERROR`、`STEP_STARTED`、`STEP_FINISHED`                                                                                                 |
| Text Message         | `TEXT_MESSAGE_START`、`TEXT_MESSAGE_CONTENT`、`TEXT_MESSAGE_END`、`TEXT_MESSAGE_CHUNK`                                                                                      |
| Tool Call            | `TOOL_CALL_START`、`TOOL_CALL_ARGS`、`TOOL_CALL_END`、`TOOL_CALL_CHUNK`、`TOOL_CALL_RESULT`                                                                                 |
| State                | `STATE_SNAPSHOT`、`STATE_DELTA`、`MESSAGES_SNAPSHOT`                                                                                                                        |
| Reasoning            | `REASONING_START`、`REASONING_MESSAGE_START`、`REASONING_MESSAGE_CONTENT`、`REASONING_MESSAGE_END`、`REASONING_MESSAGE_CHUNK`、`REASONING_END`、`REASONING_ENCRYPTED_VALUE` |
| Activity             | `ACTIVITY_SNAPSHOT`、`ACTIVITY_DELTA`                                                                                                                                       |
| Subagent             | `SUBAGENT_STARTED`、`SUBAGENT_FINISHED`、`SUBAGENT_ERROR`                                                                                                                   |
| Passthrough          | `RAW`、`CUSTOM`                                                                                                                                                             |

不得自行删减官方 Schema
中的事件定义，也不得把平台私有事件塞入标准事件的未定义字段。

## 3.2 标准 Run Input

标准 `RunAgentInput` 的字段包括：

- `threadId`
- `runId`
- `protocolVersion`
- `parentRunId`
- `state`
- `messages`
- `tools`
- `context`
- `forwardedProps`
- `resume`

平台客户端和 Adapter 必须使用官方字段名、类型、必填规则和行为语义。

平台内部可以使用 snake_case，但在协议边界必须按官方 Schema 编码和解码。

## 3.3 标准与 Durable 扩展必须分开

平台提供两套接口：

### 标准 AG-UI Endpoint

`POST /agui/v1/agent`

用途：

- 第三方 AG-UI 客户端；
- 标准协议兼容性测试；
- 外部 Agent Runtime；
- 不需要平台 Durable Cursor 的简单集成。

行为：

- 接受标准 `RunAgentInput`；
- 返回标准 AG-UI 事件流；
- 支持官方 SSE 和官方 Protobuf Binding；
- 不向调用方承诺标准协议未定义的断点续传语义。

### Durable Platform API

`POST /platform/v1/threads/{thread_id}/runs`

用途：

- 平台自己的 Web / iOS / Android / Desktop SDK；
- 需要持久化 Run、事件游标、重连、恢复和多设备镜像的产品。

行为：

- 请求主体仍包含标准 `RunAgentInput`；
- 通过 HTTP Header 传递平台幂等键和领域版本前提；
- 接受后返回 `202 Accepted` 和平台 Run 描述；
- 客户端通过 Durable Events Endpoint 订阅事件；
- 所有事件负载仍然是标准 AG-UI 1.0 Event；
- 平台 Envelope 只增加传输和交付元数据。

不得把 `202 Accepted` 的平台异步 API 描述为官方标准 AG-UI SSE 行为。

## 3.4 官方 HTTP + SSE 的准确边界

官方 HTTP + SSE Binding：

- POST 请求体是 UTF-8 JSON 格式的 `RunAgentInput`；
- 每条 SSE `data` 负载是一个完整 AG-UI Event JSON 对象；
- Producer 使用 LF 换行；
- Consumer 必须忽略 `event:`、`id:`、`retry:` 等非 `data` 字段；
- 标准 Binding 不支持通过 `Last-Event-ID` 重新进入原 Stream；
- Stream 中途断开且没有终态事件，属于 Truncated Run，不能推断为成功。

因此，平台的 Durable SSE 可以在 SSE `id` 字段写入平台游标，但必须明确：

**这是平台 Durable SSE Profile 的扩展行为。标准 AG-UI Consumer
仍按官方规范忽略 `id`，只有 Durable SDK 才消费游标并实现恢复。**

示例：

``` text
id: 105
data: {"type":"RUN_STARTED","threadId":"thread-1","runId":"run-1"}

id: 106
data: {"type":"ACTIVITY_SNAPSHOT","activityType":"agent.progress","content":{"stage":"searching"}}

id: 107
data: {"type":"RUN_FINISHED","threadId":"thread-1","runId":"run-1"}
```

## 3.5 官方 HTTP + Protobuf 的准确边界

官方 Binding 的帧格式：

- 4 字节长度头；
- unsigned 32-bit；
- Big-endian；
- 后接一个由官方 Schema 生成的 Protobuf Event；
- 多帧直接相邻；
- Consumer 必须容忍帧被网络 Chunk 切开，也必须容忍一个 Chunk
  中包含多帧。

**禁止使用 Varint 长度前缀冒充官方 AG-UI Protobuf Binding。**

官方 Protobuf Schema 必须从 AG-UI 1.0 JSON Schema
派生，不能手工维护另一套不一致的事件定义。

## 3.6 Durable Protobuf 扩展 Binding

为了在原生 iOS 上同时传递标准事件和平台游标，定义独立媒体类型：

`application/vnd.durable-ag-ui.event+proto`

平台扩展 Envelope：

``` protobuf
syntax = "proto3";
package durable.agui.v1;

message DurableEventFrame {
  uint32 envelope_version = 1;
  string thread_id = 2;
  string run_id = 3;
  int64 seq_id = 4; // positive PostgreSQL BIGINT; monotonic within a Thread
  int64 occurred_at_unix_ms = 5;
  optional int64 primary_domain_revision = 6; // only when one primary aggregate applies
  string domain_commit_id = 7; // correlates multi-aggregate commits
  bytes agui_event_protobuf = 8;
  string schema_digest = 9;
}
```

约束：

1.  `agui_event_protobuf` 是官方 AG-UI 1.0 Protobuf Event
    的编码字节，不是 JSON 字符串。
2.  `DurableEventFrame` 是平台自定义 Envelope，不属于 AG-UI 官方 Wire
    Schema。
3.  Durable Protobuf 仍使用 4 字节 unsigned 32-bit Big-endian 帧长度。
4.  必须使用独立媒体类型，不得冒用 `application/vnd.ag-ui.event+proto`。
5.  `schema_digest` 用于校验双方使用的官方 Schema 构建版本。
6.  Envelope 版本与 AG-UI 协议版本分别管理。
7.  解码后必须将内层事件送入与 SSE 相同的 AG-UI 处理状态机。
8.  未知 Envelope 主版本必须拒绝；未知可选扩展字段按 Protobuf
    规则兼容处理。

## 3.7 标准协议与平台扩展字段

平台扩展采用独立命名空间。对于 `STATE_SNAPSHOT`，平台元数据放在
`snapshot` 对象内的保留命名空间中，不擅自在 AG-UI Event 顶层增加官方
Schema 未定义的 `metadata` 字段：

``` json
{
  "type": "STATE_SNAPSHOT",
  "snapshot": {
    "com.example.durable": {
      "projection_version": 3,
      "domain_commit": {
        "id": "commit-123",
        "status": "pending_sync",
        "domain_revisions": [
          {
            "aggregate_type": "outfit",
            "aggregate_id": "outfit-1",
            "revision": 13
          }
        ]
      }
    },
    "outfit": {
      "revision": 13,
      "item_ids": ["item-1", "item-2"]
    }
  }
}
```

`domain_commit.status` 使用平台统一枚举：

- `pending_sync`：领域库已持久化本地提交和 Domain
  Outbox，但平台事件投影尚未确认同步；客户端展示“草稿已生成，正在同步保存”，不得显示为最终已保存。
- `confirmed`：领域提交已由权威领域服务确认，并完成平台侧关联；客户端可以展示为已保存。
- `reconciling`：提交结果未知、回执丢失或跨库状态不一致，正在核对；客户端展示“正在确认保存状态”，不得重复执行写操作。
- `failed`：权威领域服务已确认提交失败或已执行明确回滚；客户端展示失败状态，不得继续显示为已保存。

允许状态迁移：

``` text
pending_sync ──► confirmed
      │
      ├────────► reconciling ──► confirmed
      │                 │
      └─────────────────┴──────► failed
```

`confirmed` 和 `failed` 是该 `domain_commit_id`
的终态；后续修改必须创建新的 Domain Commit，不得把旧 Commit
的状态静默回退。

该命名空间属于 `STATE_SNAPSHOT.snapshot` 的平台投影数据，不是新增 AG-UI
顶层字段；标准事件仍须通过官方 Schema 校验。Durable SDK 识别该命名空间，
其他只消费领域 Snapshot 的客户端可以忽略它。

约束：

- `com.example.durable` 在 `STATE_SNAPSHOT` 中属于 `snapshot`
  对象内部的保留投影命名空间，不是 AG-UI Event 顶层新增字段。
- 其他事件若需要携带平台传输元数据，只能使用官方 Schema
  明确允许的扩展位置，或使用 Durable
  Envelope；不得擅自增加标准事件未定义字段。
- 不得覆盖 AG-UI 保留的 `ag-ui` 命名空间。
- 不得将 `seq_id`、租户权限或认证凭证作为业务可写字段暴露给模型。
- 平台 Envelope 中的 `seq_id` 才是事件交付顺序的权威值。
- 领域版本用于业务冲突控制，不能替代事件游标。
- `domain_commit_status` 的变化必须通过新的权威 `STATE_SNAPSHOT`
  或合法的 `STATE_DELTA` 更新；客户端不得根据本地超时自行将
  `pending_sync` 推断为 `confirmed`。

## 3.8 Interrupt / Resume 必须遵循官方语义

AG-UI 1.0 的中断不是“Run 仍然挂起等待同一条 HTTP 请求继续”。

正确行为：

1.  Run 需要外部输入时，结束当前 Run。
2.  使用 `RUN_FINISHED`，其 `outcome` 为 `type: "interrupt"`。
3.  `interrupts` 至少包含一个 Interrupt 对象。
4.  每个 Interrupt 有唯一 `id`、`reason`，可包含
    `message`、`responseSchema`、`expiresAt` 等。
5.  用户回答后，客户端创建新的 Run。
6.  新 Run 的 `RunAgentInput.resume` 必须覆盖上一中断 Run 的全部
    Interrupt。
7.  每个 Resume Entry 使用 `resolved` 或 `cancelled` 状态。
8.  新 Run 保留同一 `threadId`、累积消息和中断后状态。
9.  中断 Run 和恢复 Run 是两个不同的 Run，成本和事件范围分别核算。

标准示例：

``` json
{
  "type": "RUN_FINISHED",
  "threadId": "thread-1",
  "runId": "run-1",
  "outcome": {
    "type": "interrupt",
    "interrupts": [
      {
        "id": "interrupt-1",
        "reason": "revision_conflict",
        "message": "另一台设备已经修改了这套搭配，请选择如何处理。",
        "responseSchema": {
          "type": "object",
          "properties": {
            "decision": {
              "type": "string",
              "enum": ["override", "merge", "keep_current"]
            }
          },
          "required": ["decision"]
        },
        "expiresAt": "2026-12-05T12:00:00Z"
      }
    ]
  }
}
```

恢复请求示例：

``` json
{
  "threadId": "thread-1",
  "runId": "run-2",
  "messages": [],
  "resume": [
    {
      "interruptId": "interrupt-1",
      "status": "resolved",
      "payload": {
        "decision": "merge"
      }
    }
  ]
}
```

服务端还必须检查：

- 当前用户是否有权回答该 Interrupt；
- Interrupt 是否属于当前 Thread；
- 是否已经被其他设备解决；
- 是否过期；
- Resume Entry 是否覆盖所有 Interrupt；
- Payload 是否符合 Response Schema；
- 业务规则是否仍然允许该决定。

AG-UI 定义协议表达；平台负责持久化、授权、过期、并发和恢复。

## 3.9 Frontend Tool 的真实执行语义

AG-UI 的一次 Run 过程中，Consumer 不向 Producer 发送任意中途消息。

Frontend Tool 的标准流程：

1.  Agent 发出 `TOOL_CALL_*`。
2.  Agent 在 Run 结束时通过成功 Outcome 的 `pendingToolCallIds`
    标明未得到结果的前端 Tool。
3.  客户端执行允许的 Frontend Tool。
4.  客户端在下一次 Run Input 的 `messages` 中携带对应 Tool Message。
5.  Agent 在新 Run 中继续。

因此：

- 不允许把前端工具的执行结果伪装成同一 Run 内的任意服务端回调。
- 如果需要真正的服务端审批，使用 Interrupt / Resume。
- 如果工具只是打开视图、滚动、聚焦或采集输入，才适合成为 Frontend Tool。
- 有业务副作用的操作必须由服务端授权并提交。

------------------------------------------------------------------------

# 4. Durable Identity、Run 与并发模型

## 4.1 标识体系

| 标识                | 作用域              | 生成方                         | 说明                           |
|---------------------|---------------------|--------------------------------|--------------------------------|
| `tenant_id`         | 租户                | Identity Service               | 所有数据隔离的第一维度         |
| `product_code`      | 产品                | Product Registry               | Aidrobe / Startrips / Bytellar |
| `thread_id`         | 对话空间            | 客户端申请、服务端登记         | 跨 Run 持续存在                |
| `run_id`            | 单次执行            | 客户端生成 UUIDv7 或服务端签发 | 必须唯一并由服务端校验         |
| `parent_run_id`     | 跨 Run 委派         | Runtime                        | 用于独立 Run 的父子关联        |
| `subagent_run_id`   | Subagent Invocation | Runtime                        | 每次子 Agent 调用独立 ID       |
| `seq_id`            | Thread 内事件       | Event Ledger                   | 严格单调递增                   |
| `domain_revision`   | 领域聚合            | 领域数据库                     | 乐观锁版本                     |
| `checkpoint_id`     | 检查点              | Workflow Runtime               | 恢复执行现场                   |
| `node_execution_id` | DAG 节点执行        | Workflow Runtime               | 追踪节点与重试                 |
| `tool_execution_id` | Tool 实际执行       | Tool Gateway                   | 区分模型意图与实际副作用       |
| `idempotency_key`   | 业务请求            | 客户端或调用方                 | 防止重复创建 Run               |
| `effect_key`        | 外部副作用          | Tool Gateway                   | 防止同一业务效果重复发生       |

`run_id`、`tool_call_id`、`tool_execution_id`、`effect_key` 不得混用。

AG-UI 的 `threadId`、`runId`、`interruptId`
等标识在协议中是字符串。平台自行创建的 ID 使用 UUIDv7
字符串，但数据库对协议透传标识使用 `TEXT`，不得因为内部偏好 UUID
就拒绝合法的第三方不透明字符串 ID。内部纯存储主键（如
`checkpoint_id`、`node_execution_id`、`tool_execution_id`）可以使用
UUID。

## 4.2 Thread 内事件序号

每个 Thread 拥有一个严格单调递增的 `seq_id`：

- 只在数据库事务提交成功时生效；
- 回滚事务不得留下已提交的序号空洞；
- 一个 Thread 的事件全序由 `seq_id` 决定；
- 不同 Thread 之间没有全局顺序保证；
- `run_id` 用于区分并行 Run；
- `subagentRunId` 用于区分子 Agent 事件归属。

事件序号只负责交付顺序，不表示业务状态版本。

## 4.3 Thread 并发策略

平台不把“一个 Thread 永远只能有一个 Run”作为协议限制。AG-UI 的事件流按
Run 表达，平台需要自己定义并发策略。

目标策略：

- 允许多个只读 Run 并行；
- 允许不同领域聚合上的独立写入并行；
- 对同一领域聚合的写操作使用 `expected_revision` 和领域锁；
- 对同一 Thread 中会改变共享上下文的交互，使用 Thread Mutation Lease
  或等价串行化策略；
- 并行 Run 的事件可以按 Thread `seq_id` 排序交付；
- 客户端必须按 `run_id` 分别维护 Run 状态；
- 任何 Run 都不能绕过领域 Revision 检查；
- 发生冲突时优先生成可解释的 Interrupt，而不是静默覆盖。

## 4.4 Thread Mutation Lease

对于会改变共享对话状态或领域投影的 Run：

- Lease 记录当前持有者 `run_id`；
- Lease 带有单调递增的 `fencing_token`；
- Worker 每次提交前校验 fencing token；
- Lease 过期后，新 Worker 可以接管；
- 旧 Worker 即使恢复，也不能用过期 token 提交数据；
- 只读操作不需要持有 Mutation Lease。

------------------------------------------------------------------------

# 5. Durable Execution Kernel

## 5.1 选择真正的持久化 Workflow Runtime

生产系统禁止仅依赖进程内任务：

``` python
asyncio.create_task(...)
asyncio.TaskGroup(...)
```

它们可以用于单个 Worker
内部的并发，却不能独立承担跨进程、跨部署和节点故障恢复。

目标架构采用 **Temporal 作为 Durable Workflow Orchestration
Substrate**，并通过 `WorkflowEnginePort` 抽象，避免领域插件直接依赖
Temporal SDK。

Temporal 承担：

- Workflow 状态持久化；
- Activity 调度；
- Child Workflow；
- 定时器；
- Retry Policy；
- Heartbeat；
- Signal；
- Cancellation；
- Worker 故障后的 Workflow Task 恢复；
- Workflow 历史管理与 Continue-As-New。

平台自己的 PostgreSQL 仍然保存：

- Thread / Run 业务索引；
- AG-UI 事件账本；
- 领域提交记录；
- Tool 幂等记录；
- Interrupt；
- 领域 Checkpoint；
- Outbox；
- 对外投影。

Temporal History 不替代 AG-UI Event Ledger；AG-UI Event Ledger 也不替代
Workflow Engine。

权威关系：

- Temporal Workflow History 是 Workflow 执行状态的权威来源。
- `agent_runs` 是平台查询索引和状态投影，必须可由 Workflow
  状态与事件对账修复。
- Event Ledger 是对外事件历史和客户端恢复的权威来源。
- 产品领域数据库是业务实体与领域 Revision 的权威来源。
- 任一读模型都不得反向覆盖其权威来源。

## 5.2 Workflow 映射

``` text
Thread
 ├── Run A (Temporal Workflow)
 │    ├── Node: Load Context
 │    ├── Node: Plan
 │    ├── Child Workflow: Subagent X
 │    ├── Child Workflow: Subagent Y
 │    ├── Activity: Tool A
 │    ├── Activity: Tool B
 │    ├── Node: Verify
 │    └── Node: Commit
 │
 ├── Run B (Resume from Run A)
 │    ├── Node: Validate Resume
 │    ├── Node: Rehydrate Checkpoint
 │    └── Node: Continue
 │
 └── Run C (Independent read-only task)
```

一个顶层 Run 对应一个 Durable Workflow Execution。Subagent 可以对应
Child Workflow，也可以在同一 Workflow
中作为受管理的子执行节点，取决于是否需要独立恢复、资源隔离和生命周期。

无论采用哪种内部结构，对外都必须映射到正确的 AG-UI `SUBAGENT_*` 事件。

## 5.3 Durable Node 状态机

每个 Node 至少支持：

- `pending`
- `scheduled`
- `running`
- `waiting_external`
- `retry_wait`
- `completed`
- `failed`
- `cancel_requested`
- `cancelled`
- `compensating`
- `compensated`
- `manual_review`

状态迁移必须由服务端状态机校验，不允许客户端直接提交任意状态跳转。

每个 Node 记录：

- 稳定 Node ID；
- 所属 Run；
- Node Type 和版本；
- 输入摘要及引用；
- 输出摘要及引用；
- 执行次数；
- 当前状态；
- Worker / Activity 信息；
- 开始、结束和心跳时间；
- Retry Policy；
- Checkpoint；
- Trace ID；
- 幂等策略。

## 5.4 Checkpoint 设计

Checkpoint 必须保存足以在新 Worker 上恢复的最小完整执行现场：

- Workflow / Run / Node 身份；
- 当前 DAG 节点及依赖状态；
- 已完成节点的输出引用；
- 未完成节点的执行计划；
- 已完成 Tool Execution ID；
- 领域上下文版本；
- 模型、Prompt、Tool 和 Plugin 版本；
- 当前 Interrupt；
- 取消状态；
- 状态 Schema 版本；
- Checkpoint 游标；
- 数据校验摘要。

大型图片、视频、模型响应和二进制内容不得直接塞入 PostgreSQL JSONB 或
Temporal History，使用对象存储引用。

Checkpoint 必须版本化，提供 Migration
Function，能够处理应用升级后旧检查点的恢复。

## 5.5 故障恢复语义

| 故障                    | 必须行为                                       |
|-------------------------|------------------------------------------------|
| SSE / Protobuf 连接断开 | Run 继续；客户端按游标追赶                     |
| 客户端进程退出          | Run 继续；新进程重新认证并恢复                 |
| FastAPI Worker 崩溃     | Workflow Engine 重新调度未完成执行             |
| Agent Worker 崩溃       | 从最后安全检查点恢复                           |
| Tool Activity 超时      | 按 Tool Retry Policy 决定重试、核对或转人工    |
| 数据库短暂不可用        | 不得宣称提交成功；安全重试                     |
| Outbox Dispatcher 崩溃  | 未确认的 Outbox 重新分发，客户端按序号去重     |
| Redis 数据丢失          | 从 Event Ledger 重新构建实时流                 |
| 模型 Provider 超时      | 按模型调用策略重试或失败，不重复提交领域副作用 |
| 区域故障                | Thread Home Shard 通过 fencing epoch 接管      |
| 业务提交后响应丢失      | 使用相同幂等键查询已提交结果，不再次执行副作用 |

## 5.6 Exactly-once 的准确承诺

平台不宣称所有外部系统的副作用都能获得 exactly-once。

采用以下语义：

- Workflow / Activity 任务投递：at-least-once；
- Event Ledger 写入：事务内原子提交；
- Redis 发布：at-least-once；
- 客户端事件处理：基于 `(thread_id, seq_id)` 幂等；
- 领域数据库提交：事务、Revision 和幂等键保障；
- 外部 Tool 副作用：Provider
  幂等键优先；不支持时执行结果核对、状态查询或补偿；
- 对无法确认结果的外部副作用：进入 `manual_review`，不得盲目重放。

------------------------------------------------------------------------

# 6. Durable Event Ledger 与数据库架构

## 6.1 数据事实来源

| 数据               | 权威来源                                            |
|--------------------|-----------------------------------------------------|
| Agent Run 执行状态 | Durable Workflow + Run Metadata                     |
| Thread 事件顺序    | PostgreSQL Event Ledger                             |
| 业务实体和领域状态 | 产品领域数据库                                      |
| Tool 实际副作用    | Tool Execution / Effect Ledger + 外部 Provider 状态 |
| 客户端投影         | Projection Snapshot + Event Replay                  |
| 实时扇出           | Redis Streams（非权威）                             |
| 大型媒体与产物     | Object Storage                                      |
| Workflow 执行历史  | Temporal                                            |
| Trace / Metrics    | OpenTelemetry Backend                               |

## 6.2 PostgreSQL 分区策略

原方案按 `created_at` RANGE 分区，却使用
`(thread_id, seq_id, created_at)` 作为主键。这会使数据库无法直接以
`(thread_id, seq_id)` 保证跨时间分区唯一，也使只按 Thread 和 Seq
查询的追赶路径无法自然利用时间分区。

目标方案：

- Event Ledger 按 `HASH(thread_id)` 分区；
- 主键使用 `(tenant_id, thread_id, seq_id)`；
- Thread Cursor 与 Event Append 在同一事务中更新；
- 按 `created_at` 建索引；
- 通过归档、快照和分批清理管理保留周期；
- 如果未来需要时间分区，必须额外设计全局唯一性索引/目录，不能直接改成时间分区后假设原主键仍然有效。

## 6.3 核心表

以下 DDL 是目标模型基线。生产迁移还必须补齐具体外键、检查约束、索引、RLS
Policy、分区创建和迁移脚本。

### 6.3.1 Thread

``` sql
CREATE TABLE agent_threads (
    tenant_id              UUID NOT NULL,
    thread_id              TEXT NOT NULL,
    product_code           VARCHAR(64) NOT NULL,
    owner_id               UUID NOT NULL,
    home_region            VARCHAR(32) NOT NULL,
    latest_seq_id          BIGINT NOT NULL DEFAULT 0,
    lease_epoch            BIGINT NOT NULL DEFAULT 0,
    status                 VARCHAR(24) NOT NULL DEFAULT 'active',
    created_at             TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at             TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, thread_id)
);

CREATE INDEX idx_agent_threads_owner
    ON agent_threads (tenant_id, owner_id, updated_at DESC);

CREATE INDEX idx_agent_threads_product
    ON agent_threads (tenant_id, product_code, updated_at DESC);
```

Thread 级共享上下文写操作使用独立 Lease；跨 Thread
修改同一领域聚合时，还必须使用 Aggregate Lease 或领域数据库原生锁：

``` sql
CREATE TABLE agent_thread_mutation_leases (
    tenant_id          UUID NOT NULL,
    thread_id          TEXT NOT NULL,
    owner_run_id       TEXT NOT NULL,
    fencing_token      BIGINT NOT NULL,
    lease_expires_at   TIMESTAMPTZ NOT NULL,
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, thread_id)
);

CREATE TABLE agent_aggregate_leases (
    tenant_id          UUID NOT NULL,
    product_code       VARCHAR(64) NOT NULL,
    aggregate_type     VARCHAR(96) NOT NULL,
    aggregate_id       VARCHAR(200) NOT NULL,
    owner_run_id       TEXT NOT NULL,
    fencing_token      BIGINT NOT NULL,
    lease_expires_at   TIMESTAMPTZ NOT NULL,
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (
        tenant_id, product_code, aggregate_type, aggregate_id
    )
);
```

### 6.3.2 Run

``` sql
CREATE TABLE agent_runs (
    tenant_id              UUID NOT NULL,
    run_id                 TEXT NOT NULL,
    thread_id              TEXT NOT NULL,
    principal_id           UUID NOT NULL,
    parent_run_id          TEXT NULL,
    resumed_from_run_id    TEXT NULL,
    idempotency_key        VARCHAR(160) NOT NULL,
    request_fingerprint    CHAR(64) NOT NULL,
    workflow_id            VARCHAR(255) NOT NULL,
    workflow_run_ref       VARCHAR(255) NULL,
    status                 VARCHAR(32) NOT NULL,
    outcome_code           VARCHAR(64) NULL,
    domain_preconditions   JSONB NOT NULL DEFAULT '[]'::jsonb,
    start_seq_id           BIGINT NULL,
    end_seq_id             BIGINT NULL,
    prompt_tokens          BIGINT NOT NULL DEFAULT 0,
    completion_tokens      BIGINT NOT NULL DEFAULT 0,
    total_cost_microunits  BIGINT NOT NULL DEFAULT 0,
    created_at             TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at             TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at            TIMESTAMPTZ NULL,
    PRIMARY KEY (tenant_id, run_id),
    UNIQUE (tenant_id, thread_id, principal_id, idempotency_key),
    FOREIGN KEY (tenant_id, thread_id)
        REFERENCES agent_threads (tenant_id, thread_id)
);

CREATE INDEX idx_agent_runs_thread
    ON agent_runs (tenant_id, thread_id, created_at DESC);

CREATE INDEX idx_agent_runs_status
    ON agent_runs (tenant_id, status, updated_at);
```

协议 ID 在 AG-UI 中是 opaque string。以下表将 `thread_id` / `run_id`
存为 `TEXT`，平台自行生成的值仍使用 UUIDv7 字符串。这样标准 AG-UI
适配器不会因数据库 UUID 列而缩窄官方协议允许的 ID 形态。

### 6.3.3 Event Ledger

``` sql
CREATE TABLE agent_event_log (
    tenant_id          UUID NOT NULL,
    thread_id          TEXT NOT NULL,
    seq_id             BIGINT NOT NULL,
    run_id             TEXT NOT NULL,
    subagent_run_id    VARCHAR(128) NULL,
    event_type         VARCHAR(48) NOT NULL,
    protocol_version   VARCHAR(16) NOT NULL DEFAULT '1.0',
    domain_commit_id   UUID NULL,
    payload            JSONB NOT NULL,
    payload_sha256     BYTEA NOT NULL,
    classification     VARCHAR(24) NOT NULL DEFAULT 'internal',
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, thread_id, seq_id),
    FOREIGN KEY (tenant_id, run_id)
        REFERENCES agent_runs (tenant_id, run_id)
) PARTITION BY HASH (thread_id);
```

创建固定 Hash 分区，例如 32 个：

``` sql
CREATE TABLE agent_event_log_p00
    PARTITION OF agent_event_log
    FOR VALUES WITH (MODULUS 32, REMAINDER 0);

-- 按相同方式创建 remainder 1..31。
```

索引：

``` sql
CREATE INDEX idx_event_log_run
    ON agent_event_log (tenant_id, run_id, seq_id);

CREATE INDEX idx_event_log_created
    ON agent_event_log (created_at);

CREATE INDEX idx_event_log_type
    ON agent_event_log (tenant_id, event_type, created_at);
```

一个业务提交可能同时修改多个领域聚合，因此 Event 不应假设只有一个全局
`domain_revision`。使用 `domain_commit_id`
关联一次领域提交，并通过下表记录该提交影响的聚合及各自版本：

``` sql
CREATE TABLE agent_event_domain_refs (
    tenant_id          UUID NOT NULL,
    thread_id          TEXT NOT NULL,
    seq_id             BIGINT NOT NULL,
    domain_commit_id   UUID NOT NULL,
    product_code       VARCHAR(64) NOT NULL,
    aggregate_type     VARCHAR(96) NOT NULL,
    aggregate_id       VARCHAR(200) NOT NULL,
    revision            BIGINT NOT NULL,
    PRIMARY KEY (
        tenant_id, thread_id, seq_id,
        aggregate_type, aggregate_id
    ),
    FOREIGN KEY (tenant_id, thread_id, seq_id)
        REFERENCES agent_event_log (tenant_id, thread_id, seq_id)
);

CREATE INDEX idx_event_domain_refs_aggregate
    ON agent_event_domain_refs (
        tenant_id, product_code, aggregate_type, aggregate_id, revision
    );
```

事件唯一性由 `(tenant_id, thread_id, seq_id)`
保证。不要依赖跨分区不支持的单列唯一约束。

`payload_sha256` 必须基于固定的 Canonical JSON
序列化规则计算，不能直接对不同字段顺序的普通 JSON 字符串求 Hash。Event
Payload 保存标准 AG-UI Event；平台私有投递信息保存在 Durable Envelope /
Outbox，不得污染标准事件结构。

### 6.3.4 Transactional Outbox

``` sql
CREATE TABLE agent_event_outbox (
    tenant_id          UUID NOT NULL,
    thread_id          TEXT NOT NULL,
    seq_id             BIGINT NOT NULL,
    dispatch_status    VARCHAR(24) NOT NULL DEFAULT 'pending',
    attempts           INT NOT NULL DEFAULT 0,
    next_attempt_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    locked_by          VARCHAR(128) NULL,
    locked_until       TIMESTAMPTZ NULL,
    dispatched_at      TIMESTAMPTZ NULL,
    last_error         TEXT NULL,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, thread_id, seq_id),
    FOREIGN KEY (tenant_id, thread_id, seq_id)
        REFERENCES agent_event_log (tenant_id, thread_id, seq_id)
);

CREATE INDEX idx_event_outbox_pending
    ON agent_event_outbox (next_attempt_at, created_at)
    WHERE dispatch_status IN ('pending', 'retry');
```

为保证同一 Thread 的实时扇出顺序，维护独立分发游标和租约：

``` sql
CREATE TABLE agent_thread_dispatch_state (
    tenant_id              UUID NOT NULL,
    thread_id              TEXT NOT NULL,
    last_dispatched_seq    BIGINT NOT NULL DEFAULT 0,
    lease_owner            VARCHAR(128) NULL,
    lease_until            TIMESTAMPTZ NULL,
    fencing_token          BIGINT NOT NULL DEFAULT 0,
    updated_at             TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, thread_id)
);
```

### 6.3.5 Workflow Command Outbox

``` sql
CREATE TABLE agent_command_outbox (
    command_id         UUID PRIMARY KEY,
    tenant_id          UUID NOT NULL,
    thread_id          TEXT NOT NULL,
    run_id             TEXT NOT NULL,
    command_type       VARCHAR(32) NOT NULL,
    payload            JSONB NOT NULL,
    status             VARCHAR(24) NOT NULL DEFAULT 'pending',
    attempts           INT NOT NULL DEFAULT 0,
    next_attempt_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    dispatched_at      TIMESTAMPTZ NULL,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX idx_command_outbox_pending
    ON agent_command_outbox (next_attempt_at, created_at)
    WHERE status IN ('pending', 'retry');
```

它解决数据库事务与 Temporal Workflow
启动之间的双写问题。数据库事务提交后，即使 API 进程立即崩溃，Dispatcher
也可以安全地启动 Workflow。

### 6.3.6 Durable Node 与 Checkpoint

``` sql
CREATE TABLE agent_run_nodes (
    tenant_id            UUID NOT NULL,
    run_id               TEXT NOT NULL,
    node_execution_id    UUID NOT NULL,
    node_key             VARCHAR(160) NOT NULL,
    node_version         VARCHAR(64) NOT NULL,
    status               VARCHAR(32) NOT NULL,
    attempt              INT NOT NULL DEFAULT 0,
    input_ref            TEXT NULL,
    output_ref           TEXT NULL,
    checkpoint_id        UUID NULL,
    fencing_token        BIGINT NOT NULL DEFAULT 0,
    started_at           TIMESTAMPTZ NULL,
    completed_at         TIMESTAMPTZ NULL,
    last_error           TEXT NULL,
    PRIMARY KEY (tenant_id, node_execution_id),
    UNIQUE (tenant_id, run_id, node_key)
);

CREATE TABLE agent_checkpoints (
    tenant_id            UUID NOT NULL,
    checkpoint_id        UUID NOT NULL,
    run_id               TEXT NOT NULL,
    node_execution_id    UUID NULL,
    through_seq_id       BIGINT NOT NULL,
    state_ref            TEXT NOT NULL,
    schema_version       VARCHAR(64) NOT NULL,
    code_version         VARCHAR(64) NOT NULL,
    state_sha256         BYTEA NOT NULL,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, checkpoint_id)
);

CREATE INDEX idx_checkpoints_run
    ON agent_checkpoints (tenant_id, run_id, created_at DESC);
```

### 6.3.7 Tool Execution / Effect Ledger

``` sql
CREATE TABLE agent_tool_executions (
    tenant_id              UUID NOT NULL,
    tool_execution_id      UUID NOT NULL,
    run_id                 TEXT NOT NULL,
    tool_call_id           VARCHAR(160) NOT NULL,
    product_code           VARCHAR(64) NOT NULL,
    tool_name              VARCHAR(200) NOT NULL,
    tool_version           VARCHAR(64) NOT NULL,
    idempotency_key        VARCHAR(200) NOT NULL,
    arguments_sha256       BYTEA NOT NULL,
    side_effect_class      VARCHAR(32) NOT NULL,
    status                 VARCHAR(32) NOT NULL,
    provider_request_id    VARCHAR(255) NULL,
    result_ref             TEXT NULL,
    result_sha256          BYTEA NULL,
    attempt                INT NOT NULL DEFAULT 0,
    started_at             TIMESTAMPTZ NULL,
    completed_at           TIMESTAMPTZ NULL,
    reconciliation_status  VARCHAR(32) NULL,
    last_error              TEXT NULL,
    PRIMARY KEY (tenant_id, tool_execution_id),
    UNIQUE (tenant_id, run_id, tool_call_id),
    UNIQUE (tenant_id, product_code, tool_name, idempotency_key)
);

CREATE INDEX idx_tool_exec_run
    ON agent_tool_executions (tenant_id, run_id, status);

CREATE INDEX idx_tool_exec_idempotency_scope
    ON agent_tool_executions (
        tenant_id, product_code, tool_name, idempotency_key
    );
```

幂等键语义：

- 唯一作用域固定为
  `(tenant_id, product_code, tool_name, idempotency_key)`。
- 同一作用域、相同参数指纹：返回既有执行记录和结果，不再次产生副作用。
- 同一作用域、不同参数指纹：返回
  `idempotency_conflict`，不得复用旧结果或继续执行。
- 不同产品或不同 Tool 可以合法使用相同的业务单号，不发生跨工具误冲突。
- Provider 幂等键由平台从 `tool_execution_id` / `effect_key`
  派生，不直接复用用户可控的业务单号。

### 6.3.8 Interrupt

``` sql
CREATE TABLE agent_interrupts (
    tenant_id            UUID NOT NULL,
    interrupt_id         TEXT NOT NULL,
    thread_id            TEXT NOT NULL,
    run_id               TEXT NOT NULL,
    user_id              UUID NOT NULL,
    reason               VARCHAR(96) NOT NULL,
    response_schema      JSONB NOT NULL,
    context_ref          TEXT NULL,
    status               VARCHAR(24) NOT NULL DEFAULT 'pending',
    resolution_payload   JSONB NULL,
    resolved_by          UUID NULL,
    resolved_at          TIMESTAMPTZ NULL,
    expires_at           TIMESTAMPTZ NOT NULL,
    resume_run_id        TEXT NULL,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, interrupt_id),
    UNIQUE (tenant_id, run_id, interrupt_id)
);

CREATE INDEX idx_interrupts_pending
    ON agent_interrupts (tenant_id, thread_id, expires_at)
    WHERE status = 'pending';
```

### 6.3.9 Thread Projection Snapshot

``` sql
CREATE TABLE agent_thread_snapshots (
    tenant_id            UUID NOT NULL,
    thread_id            TEXT NOT NULL,
    through_seq_id       BIGINT NOT NULL,
    projection_version   VARCHAR(64) NOT NULL,
    domain_watermarks    JSONB NOT NULL DEFAULT '{}'::jsonb,
    state_projection     JSONB NOT NULL,
    messages_projection  JSONB NOT NULL,
    projection_sha256    BYTEA NOT NULL,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, thread_id, through_seq_id)
);
```

## 6.4 原子事件写入与批量序号分配

事件序号分配、Event Ledger 写入和 Outbox 写入必须在同一个 PostgreSQL
事务中完成。EventLedger API 必须同时提供单事件 `append()` 和批量
`append_batch()`；高频事件生产者必须优先使用批量接口。

### 6.4.1 连续序号批量分配

一次事务可以为同一 Thread 的 N 条有序事件分配连续序号。事务只对
`agent_threads` 对应行加锁一次：

``` sql
BEGIN;

-- :event_count = 本批事件数 N，必须大于 0。
UPDATE agent_threads
SET latest_seq_id = latest_seq_id + :event_count,
    updated_at = now()
WHERE tenant_id = :tenant_id
  AND thread_id = :thread_id
RETURNING
    latest_seq_id - :event_count + 1 AS first_seq_id,
    latest_seq_id AS last_seq_id;

-- 应用层按本批原始事件顺序分配：
-- seq_id[i] = first_seq_id + i，i 从 0 到 N-1。
-- 使用一次多行 INSERT 写入 N 条 Event。
INSERT INTO agent_event_log (
    tenant_id, thread_id, seq_id, run_id,
    event_type, protocol_version, domain_commit_id,
    payload, payload_sha256, classification
)
VALUES
    (..., :first_seq_id,     ...),
    (..., :first_seq_id + 1, ...),
    (..., :first_seq_id + 2, ...);

-- 与 Event 一一对应，批量写入 Outbox。
INSERT INTO agent_event_outbox (
    tenant_id, thread_id, seq_id
)
VALUES
    (:tenant_id, :thread_id, :first_seq_id),
    (:tenant_id, :thread_id, :first_seq_id + 1),
    (:tenant_id, :thread_id, :first_seq_id + 2);

COMMIT;
```

实现约束：

- `append_batch()` 接收一个 Thread 内按逻辑顺序排列的事件列表；不得跨
  Thread 分配同一序号区间。
- 一个批次内的序号连续且严格递增；不同批次通过 Thread Cursor
  行锁线性化。
- Event、Cursor 和 Outbox
  在同一事务提交；任意一步失败，整个批次回滚，不留下已提交的序号空洞。
- Outbox 的每一条记录对应一个 Event
  序号；不得只为整个批次创建一条无法定位单事件的 Outbox 记录。
- 批量 INSERT 必须保持输入列表的事件顺序；并发生产者由 Thread Event
  Sequencer 形成确定的追加顺序。
- 批量大小同时受事件数量、序列化字节数和最大等待时间约束，避免大批次造成长事务。
- Track B 文本微批通常合并为一条 `TEXT_MESSAGE_CONTENT`，此时本批
  `N = 1`；如果同一窗口内还产生其他可安全追加的事件，`append_batch()`
  可以为 N 条事件一次性分配连续序号。

### 6.4.2 Track B 文本流微批合并

模型 Provider 产生的 token 不等于必须逐 token 写入 Event Ledger。Track B
使用 **50–100ms 微批窗口**：

1.  按 `thread_id + run_id + message_id` 建立独立文本缓冲区。
2.  将窗口内连续 token 原样拼接为一个文本片段，生成一条标准
    `TEXT_MESSAGE_CONTENT` 事件。
3.  每个缓冲区默认 50ms flush；在负载较高时可配置到
    100ms，但不得无限等待。
4.  遇到 `TEXT_MESSAGE_START`、`TEXT_MESSAGE_END`、Run 终态、错误、
    Interrupt、Tool / Step 边界或取消信号时，先 flush
    当前文本，再发出边界事件。
5.  不得跨 Message、Run、Role 或语义边界合并。
6.  不得丢弃 token、改变文本顺序或把未完成文本标记为完整消息。
7.  事件游标按实际发出的 AG-UI Event 分配，而不是按模型 token 分配。
8.  首个非空片段也遵守最大 100ms 等待上限；TTFT 指标必须包含该合并窗口。

这样把 40–60 token/s 的逐 token 数据流转换成约 10–20 次/秒的文本事件上限
（具体取决于窗口和到达节奏），显著减少每 Thread 的数据库提交、WAL
和行锁频率， 同时保持连续流式体验。

### 6.4.3 Event Append 的批处理边界

可以在同一批次中合并同一 Thread 的多个独立事件，但必须保持原始因果顺序。
仅允许合并“可安全合并的同类增量”，不得合并或重排：

- Run / Step 生命周期事件；
- Tool Call 的 Start / Args / End / Result；
- Interrupt / Resume 相关事件；
- 领域提交和权威 Snapshot；
- Activity 阶段切换和终态；
- 任何具有审计意义或副作用结果的事件。

如果批次中存在多个 Run，仍然使用 Thread 全局序号，但每条事件保留自己的
`run_id`。

如果事务回滚，Cursor、Event 和 Outbox 一起回滚。

**领域数据与 Event Ledger 的事务边界必须明确：**

- 如果领域表与平台表位于同一个 PostgreSQL Database / Transaction
  Boundary，领域数据、Domain Commit、Event Ledger 和 Outbox
  可以在同一事务内原子提交。Aidrobe 的关键决策路径优先采用这一模式。
- 如果产品领域数据位于独立数据库，不能宣称跨数据库
  ACID。领域库必须在自己的业务事务中写入 Domain Outbox；平台通过幂等
  Ingestion 将 Domain Commit 写入 Event
  Ledger，并在投影中明确标记提交同步状态。
- 跨数据库模式采用 Saga / Outbox / Inbox /
  Reconciliation，允许短暂最终一致，但不得把尚未确认的领域提交展示成已完成。
- `domain_commit_id` 是跨服务关联键，不是跨数据库事务本身。

同一事件如涉及多个聚合，`agent_event_domain_refs` 记录每个聚合的独立
Revision；Snapshot 使用 `domain_watermarks`
保存所覆盖的聚合版本集合。不要把单个 `domain_revision` 当作 Thread
全局版本。

不要在 `StreamingResponse` 的生成器中持有长时间 PostgreSQL 事务或连接。

## 6.5 Outbox 分发语义

Outbox Dispatcher：

1.  使用短事务领取待发送记录；
2.  以 Thread 为顺序分发单元；
3.  使用 `agent_thread_dispatch_state` 的 Lease / Fencing
    Token，保证同一 Thread 同时只有一个有效分发者；
4.  只按 `last_dispatched_seq + 1` 推进，不跳过尚未分发的事件；
5.  发布到 Redis Streams；
6.  记录分发状态和最后已确认序号；
7.  崩溃后允许重复发布；
8.  消费端按 `(tenant_id, thread_id, seq_id)` 去重；
9.  Redis 丢失时从 Event Ledger 重新构建；
10. 对持续失败的记录进入死信队列并告警。

**事件账本提交成功是事件存在的唯一依据；Redis
发布成功不是事件提交成功的依据。**

## 6.6 Catch-up → Live 无丢帧算法

客户端携带 `after_seq = N` 重连：

1.  校验 Thread、Tenant 和用户权限。
2.  先建立 Redis Stream 订阅，并将实时到达事件放入缓冲区。
3.  从 PostgreSQL 读取当前已提交的高水位 `H`。
4.  从 Event Ledger 查询 `N < seq_id <= H`，按序推送。
5.  将缓冲区中 `seq_id > H` 的事件排序并去重后推送。
6.  进入实时消费。
7.  客户端 SequenceGuard 检查是否连续。
8.  发现缺口时重新查询 Event Ledger 补齐。
9.  Redis Stream 被裁剪或丢失时自动回退到数据库。
10. 当客户端游标早于在线保留范围时，发送 `cursor_expired`
    平台错误并提供最新快照和后续事件。

客户端绝不能只依赖 Redis Stream 的保留长度来判断事件是否存在。

## 6.7 快照、压缩和归档

平台必须支持：

- Thread State Snapshot；
- Messages Snapshot；
- Activity Snapshot；
- Domain Projection Snapshot；
- Run Checkpoint；
- 历史事件归档；
- 快照校验和；
- 从快照游标之后重放事件；
- 快照失效时从权威领域数据重新构建。

Event Ledger
可以按租户策略归档到对象存储。归档必须保留顺序、校验摘要和可重放能力。

### 6.7.1 Hash 分区下的归档、删除与膨胀控制

当前 Event Ledger 按 `HASH(thread_id)` 分区，以保证 Thread
内事件唯一性和 Catch-up 查询效率。该策略不支持通过 `DROP TABLE`
直接按时间清理过期数据； 不得把 Hash 分区误当作时间分区。

归档与删除必须遵循以下流程：

1.  按 Tenant、Thread、连续 `seq_id` 区间和保留策略生成归档批次。
2.  将事件写入对象存储中的不可变归档对象，保留原始事件、协议版本、
    序号、时间、Payload Hash 和归档 Manifest。
3.  完成对象存储读回、Hash 校验、序号连续性检查和抽样 Replay 验证。
4.  只有归档 Manifest 被标记为 `verified` 后，才允许清理对应在线记录。
5.  在线删除采用小批次、限速、可暂停的分批 `DELETE`
    实现；每批使用短事务， 避免长事务持有大量行锁。
6.  删除任务在低峰期运行，按 WAL 产生速率、复制延迟、数据库 IOPS、
    Autovacuum Lag 和分区膨胀动态调节批次大小与间隔。
7.  删除后对受影响分区执行适当的 `VACUUM (ANALYZE)`；不得在生产热表上
    无计划执行阻塞性的 `VACUUM FULL`。
8.  支持租户级 Legal Hold、用户删除请求、归档删除和备份生命周期联动。
9.  归档对象被删除或校验失败时，不得继续清理唯一在线副本。

建议每个分区配置 `created_at` 相关索引或 BRIN 辅助索引，并建立分区级
WAL、Bloat、Dead Tuple、Vacuum 和归档积压监控。

### 6.7.2 Activity Delta 节流与账本噪音治理

Event Ledger 只记录有用户体验或审计价值的 Activity 状态变化，不把 Worker
内部心跳或轮询噪音永久写入事件账本。

规则：

- Activity 创建和结束必须发出 Snapshot / 终态事件。
- 阶段跃迁（例如 `queued → segmenting → blending → qa_passed → ready`）
  必须立即发出，不得被节流合并掉。
- 同一阶段内的百分比、计数和进度描述采用可配置节流窗口；默认目标为
  250–1000ms 内最多发出一次 `ACTIVITY_DELTA`。
- 窗口内只保留最新进度值，但必须保留阶段跃迁、错误、取消和终态。
- 无变化的重复进度不发事件。
- 高频 Worker Heartbeat 留在 Workflow / Worker Telemetry，不进入 AG-UI
  Event Ledger。
- 客户端动画可以平滑插值，但不得把插值值回写成服务端权威进度。

当 Activity 更新频率高于客户端消费能力时，服务端应合并中间进度，而不是
无限积压不可见的历史百分比变化。

### 6.7.3 在线保留与归档恢复

当客户端游标超出在线事件保留范围时，不得静默返回不完整数据，必须显式触发
Snapshot Resync。归档事件仍必须支持授权后的按序读取和历史 Replay；
在线清理不等于历史永久丢失。

------------------------------------------------------------------------

# 7. 双轨零幻觉交互引擎

## 7.1 目标

把“结构化业务决策”和“自然语言解释”拆成两个有明确依赖关系的轨道：

- **Track A：Verified Decision
  Track**，负责获取证据、生成候选、规则校验、提交权威业务状态；
- **Track B：Grounded Narrative Track**，只基于 Track A
  已提交的权威结果生成流式解释。

Track B 不得先于 Track A 对外输出可能被误认为最终业务结果的内容。

## 7.2 Track A

``` mermaid
flowchart LR
  A["User Intent"] --> B["Context Collection"]
  B --> C["Parallel Tools / Subagents"]
  C --> D["Candidate Generation"]
  D --> E["Deterministic Domain Validation"]
  E --> F{"Valid?"}
  F -->|No| G["Retry / Clarify / Interrupt"]
  F -->|Yes| H["Domain Transaction"]
  H --> I["Revision Check + Lock"]
  I --> J["Commit + Event Outbox"]
  J --> K["Authoritative STATE_SNAPSHOT"]
```

Track A 的职责：

1.  解析用户意图；
2.  并行读取衣橱、天气、历史偏好、行程等上下文；
3.  生成结构化候选；
4.  对候选进行确定性校验；
5.  验证所有 `item_id`、归属权、可用性、排除条件和业务约束；
6.  校验领域 Revision；
7.  在短事务中提交；
8.  在同一事务内写入事件和 Outbox；
9.  发布权威 `STATE_SNAPSHOT`。

### 7.2.1 VerifiedDecision

``` python
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

class DomainCommitStatus(StrEnum):
    PENDING_SYNC = "pending_sync"
    CONFIRMED = "confirmed"
    RECONCILING = "reconciling"
    FAILED = "failed"

@dataclass(frozen=True)
class VerifiedDecision:
    decision_id: str
    domain_revisions: list[dict[str, Any]]
    verified_entities: list[dict[str, Any]]
    authoritative_snapshot: dict[str, Any]
    evidence_refs: list[str]
    explanation_context_ref: str
    domain_commit_id: str
    domain_commit_status: DomainCommitStatus
```

`VerifiedDecision` 必须携带 `domain_commit_status`。Track B
可以基于已在领域库 提交、但仍处于 `pending_sync`
的结果生成草稿解释；此时不得向用户声称“已保存”。 `reconciling`
时只允许展示核对状态，不允许基于不确定结果继续提交冲突写操作。 只有
`confirmed` 才能展示为平台已确认保存；`failed` 必须展示失败并触发相应
Run / Domain Error 处理。

## 7.3 Track B

Track B：

- 只读取已经提交的 `VerifiedDecision`；
- 只能引用其中的真实实体 ID 和已验证属性；
- 不允许生成新的业务实体；
- 不能改变已提交的业务数据；
- 通过 `TEXT_MESSAGE_START / CONTENT / END` 流式输出；
- 如果发现解释与事实不一致，必须停止输出并生成纠错事件或新 Run；
- 对重要事实保留 Evidence Reference，供审计和评测使用。

“零幻觉”严格定义为：

- **结构化业务卡片中的实体必须来自服务端已验证数据；**
- **任何业务写入必须经过领域校验；**
- **自然语言解释仍然需要证据约束和质量验证，不宣称大语言模型文本在数学意义上绝对零幻觉。**

## 7.4 领域冲突

如果 `expected_revision` 与数据库最新 Revision 不一致：

1.  不覆盖新数据；
2.  生成 Diff；
3.  保存 Checkpoint；
4.  持久化 Interrupt；
5.  通过 `RUN_FINISHED(outcome.interrupt)` 结束当前 Run；
6.  两端展示相同的冲突语义；
7.  用户选择覆盖、合并或保留；
8.  新 Run 通过 Resume 恢复；
9.  服务端再次执行权限、Revision 和领域规则校验。

## 7.5 试穿、图片生成和导入 Worker

所有长耗时外部工作必须接入 Durable Execution：

- 任务接收；
- Provider 请求；
- Worker 心跳；
- 处理阶段；
- 结果上传；
- 质量检测；
- 失败重试；
- 人工复核；
- 最终产物提交。

进度通过 `ACTIVITY_SNAPSHOT` / `ACTIVITY_DELTA` 表达。

客户端正常情况下不再依赖固定间隔轮询。轮询仅作为连接或 Provider
异常时的兜底路径。

------------------------------------------------------------------------

# 8. Domain Plugin：领域插件体系

## 8.1 插件原则

Domain Plugin 必须复用平台内核，但不需要采用同一种 Agent Framework。

一个产品可以使用：

- 自研 Agent Runtime；
- LangGraph；
- Pydantic AI；
- Mastra；
- 其他可适配 Runtime；
- 传统业务服务与模型调用组合。

平台不强制业务 Agent 的内部拓扑。

## 8.2 Plugin Contract

``` python
from typing import Protocol, Any

class AgentDomainPlugin(Protocol):
    product_code: str
    plugin_version: str

    async def authorize_and_load_context(
        self,
        principal: Any,
        thread_id: str,
        run_input: dict[str, Any],
    ) -> Any:
        ...

    async def execute(
        self,
        context: Any,
        runtime: Any,
        tool_gateway: Any,
    ) -> Any:
        ...

    async def validate_decision(
        self,
        context: Any,
        candidate: Any,
    ) -> Any:
        ...

    async def commit_decision(
        self,
        context: Any,
        verified_decision: Any,
        domain_preconditions: list[dict[str, Any]],
    ) -> Any:
        ...

    async def build_projection(
        self,
        context: Any,
        committed_result: Any,
    ) -> dict[str, Any]:
        ...

    def sanitize_event(
        self,
        event_type: str,
        payload: dict[str, Any],
        principal: Any,
    ) -> dict[str, Any]:
        ...
```

## 8.3 Aidrobe Domain Plugin

Aidrobe 是第一个领域插件，但不应把现有系统推倒重写。

必须保留并适配：

- 已有 Agent Runtime；
- 已有设计师 Agent；
- 已有 Tools Catalog；
- 已有 Tool 参数与业务校验；
- 已有 Styling / Wardrobe 领域服务；
- 已有 Web 衣物组件；
- 已有 SwiftUI 原生衣物组件；
- 已有媒体导入和视觉处理流程；
- 已有用户偏好与历史上下文。

特别明确：

**Agent 已经可以直接展示应用已有的衣物组件，这不是 AG-UI
接入后才需要实现的能力。**

本平台需要解决的是：

- 现有组件如何绑定权威状态；
- 多端如何消费同一套 Agent 事件；
- 事件如何在断网和重启后恢复；
- Tool 执行如何持久化和审计；
- 领域提交如何与事件发布保持一致；
- 现有 Agent 如何低侵入地获得 Durable Runtime 能力。

## 8.4 Aidrobe 领域能力映射

| 领域能力           | 平台接入方式                                   |
|--------------------|------------------------------------------------|
| 衣橱查询           | Server Tool Adapter                            |
| 天气与环境         | External Tool Adapter                          |
| 穿搭推荐           | 现有 Agent Runtime Adapter                     |
| 衣物存在性与所有权 | Deterministic Domain Validator                 |
| 搭配锁定和保存     | Domain Transaction + Revision                  |
| 设计师 Agent       | Agent Runtime Adapter                          |
| 试穿               | Durable Workflow Activity                      |
| 图片导入           | Durable Workflow Activity                      |
| 原生衣物组件       | Web / SwiftUI Presentation Adapter             |
| 用户选择和审批     | Frontend Tool 或 Interrupt / Resume            |
| 搭配状态           | Authoritative Domain State + Client Projection |

## 8.5 Subagent 设计

四个专业 Agent 可以作为一种目标组织方式，但不是平台接入的强制条件。

如果 Aidrobe 当前 Agent 已经能够完成规划、工具调度、验证和解释，就通过
Adapter 将其能力映射到 Durable Kernel。

只有在并行度、隔离性、可恢复性或职责边界有明确收益时，才拆分独立
Subagent。

平台必须支持任意数量、任意层级的 Subagent Invocation，并正确发出：

- `SUBAGENT_STARTED`
- `SUBAGENT_FINISHED`
- `SUBAGENT_ERROR`

同时保留父子归属和嵌套关系。

------------------------------------------------------------------------

# 9. Tool OS：工具注册、执行和权限系统

## 9.1 Tool Catalog

所有 Tools 注册到统一 Catalog，但执行位置和权限不同。

每个 Tool Manifest 至少包含：

``` json
{
  "name": "wardrobe.search",
  "version": "2.1.0",
  "description": "Search wardrobe items owned by the current user.",
  "execution_target": "server",
  "input_schema": {},
  "output_schema": {},
  "permission_scopes": ["wardrobe:read"],
  "side_effect_class": "read_only",
  "idempotency_policy": "not_required",
  "timeout_ms": 8000,
  "retry_policy": {
    "max_attempts": 3,
    "strategy": "exponential_backoff"
  },
  "data_classification": "personal",
  "audit_policy": "metadata_and_result_digest"
}
```

## 9.2 Tool 分类

| 类型                   | 执行位置                | 示例                    |
|------------------------|-------------------------|-------------------------|
| Server Read Tool       | 服务端                  | 搜索衣橱、查询天气      |
| Server Write Tool      | 服务端                  | 保存搭配、修改实体      |
| External Provider Tool | 服务端 Provider Adapter | 试穿、图片生成          |
| Frontend UI Tool       | 用户设备                | 打开视图、滚动、聚焦    |
| Frontend Input Tool    | 用户设备                | 相机、相册、表单采集    |
| Agent Tool             | Agent Runtime           | 委派 Subagent、计划任务 |
| Human Approval         | 用户确认                | 批准副作用、解决冲突    |

## 9.3 权限等级

- `read_only`
- `write_reversible`
- `write_irreversible`
- `external_communication`
- `financial_or_sensitive`
- `device_local`

每个 Tool 都必须声明权限、数据分类、副作用类型、幂等方式和审批要求。

## 9.4 Tool 执行流程

``` mermaid
sequenceDiagram
  participant A as Agent
  participant G as Tool Gateway
  participant P as Policy Engine
  participant L as Effect Ledger
  participant X as Tool Provider
  participant E as Event Ledger

  A->>G: Tool Call
  G->>P: Validate identity / scope / consent
  P-->>G: Allow / Deny / Require Approval
  alt Require Approval
    G->>E: Persist Interrupt
  else Allow
    G->>L: Reserve idempotency key
    L-->>G: New / Existing execution
    G->>X: Execute with provider idempotency key
    X-->>G: Result / Unknown outcome
    G->>L: Persist effect state
    G->>E: Persist TOOL_CALL_RESULT
  end
```

## 9.5 幂等与副作用

每个副作用 Tool 必须有：

- 稳定 `tool_execution_id`；
- 独立 `effect_key`；
- 参数指纹；
- Provider Request ID；
- 状态核对方法；
- Retry Policy；
- Compensation Handler（如适用）。

外部 Provider
不支持幂等键时，必须定义可查询状态、结果核对或人工复核策略。

禁止在“请求超时但结果未知”时直接无条件重试扣费、发消息、创建订单或修改外部数据。

## 9.6 Frontend Tool 白名单

Aidrobe 示例：

| Tool                      | 允许行为           | 限制                   |
|---------------------------|--------------------|------------------------|
| `ui.focus_garment_slot`   | 滚动和高亮指定部位 | 不写业务数据           |
| `ui.open_tryon_viewer`    | 打开原生试穿视图   | 只读已授权 Asset       |
| `ui.launch_camera_import` | 打开相机或相册     | 上传走服务端鉴权       |
| `ui.show_conflict_diff`   | 展示版本冲突 Diff  | 决策必须回到服务端验证 |

前端 Tool 的名称和参数 Schema 可以随 Run
发送，但客户端不能因此获得服务端权限。

------------------------------------------------------------------------

# 10. State Architecture：四种状态必须分离

## 10.1 四类状态

| 状态                   | 所有者                          | 是否权威           | 是否持久化 |
|------------------------|---------------------------------|--------------------|------------|
| Domain State           | 产品领域数据库                  | 是                 | 是         |
| Durable Run State      | Workflow Runtime / Run Metadata | 对执行生命周期权威 | 是         |
| Agent Projection State | Projection Service              | 对客户端展示权威   | 是，可重建 |
| Ephemeral UI State     | Web / iOS 本地                  | 否                 | 通常否     |

## 10.2 AG-UI State 的定位

AG-UI `STATE_SNAPSHOT` 和 `STATE_DELTA` 用于同步 Agent
与应用之间的状态投影。

它们不是：

- 领域数据库写 API；
- 权限校验；
- 跨设备并发锁；
- 业务 Revision；
- 数据库事务；
- Tool 执行确认。

客户端发送的 State、JSON Patch 或 Tool Result 都是不可信输入。

## 10.3 Projection 更新规则

- `STATE_SNAPSHOT` 替换指定投影；
- `STATE_DELTA` 按 RFC 6902 JSON Patch 原子应用；
- Patch 应用前验证目标版本和 Schema；
- 任一 Patch 操作失败，整组 Patch 回滚；
- 缺少基础快照或发现游标缺口时，拉取新 Snapshot；
- 客户端只更新本地投影，不直接写权威领域表；
- Domain Revision 由领域服务在事务内生成；
- 需要业务修改时调用 Server Tool / Domain Command。

------------------------------------------------------------------------

# 11. 多端原生 SDK

## 11.1 SDK 总体策略

以官方 AG-UI Schema 为协议源，平台只补充 Durable Profile 的代码。

- TypeScript：优先复用官方 `@ag-ui/client` 的标准协议能力，外层增加
  Durable Transport、Cursor 和平台状态机。
- Python：使用官方 `ag-ui-protocol` 作为标准协议基础，平台增加 Runtime
  Adapter、Event Ledger 和 Durable Workflow。
- Swift：建设原生 `AgentKernelKit`，根据官方 Schema / Protobuf
  生成模型和编码代码，不依赖未验证完整性的社区实现作为唯一协议来源。
- Kotlin：建设 Android 原生 SDK，复用同一 Schema 和 Durable Profile。
- 其他语言：通过 Schema、Protobuf 和 TCK 生成或验证。

不得在文档中预设社区 Swift SDK
的固定事件覆盖数量；必须在构建时对照当前版本和测试语料实测。

SDK 的 Thread Subscription 是长生命周期对象，与单次 Run 解耦。已有
Thread 进入前台即启动订阅；发送消息只创建
Run，不新建事件连接。订阅游标表示最后
一个已成功应用的事件，而不是最后一个收到的网络帧。

## 11.2 TypeScript SDK

核心模块：

``` text
agent-client-ts/
├── protocol/
│   ├── agui-v1-generated/
│   ├── schema-validator/
│   └── compatibility-boundary/
├── transport/
│   ├── standard-sse/
│   ├── durable-sse/
│   ├── standard-protobuf/
│   └── durable-protobuf/
├── durable/
│   ├── cursor-store/
│   ├── reconnect-controller/
│   ├── sequence-guard/
│   └── replay-manager/
├── state/
│   ├── event-reducer/
│   ├── json-patch/
│   └── projection-store/
├── tools/
│   ├── frontend-tool-registry/
│   └── tool-result-bridge/
└── observability/
    └── client-telemetry/
```

## 11.3 Swift 6 AgentKernelKit

核心结构：

``` text
AgentKernelKit/
├── Protocol/
│   ├── AGUIV1Generated/
│   ├── DurableEnvelope/
│   └── SchemaValidation/
├── Transport/
│   ├── SSETransport/
│   ├── ProtobufTransport/
│   └── ReconnectController/
├── Runtime/
│   ├── AgentThreadEngine.swift
│   ├── RunStateMachine.swift
│   ├── SequenceGuard.swift
│   └── InterruptStore.swift
├── State/
│   ├── ProjectionStore.swift
│   └── JSONPatchApplier.swift
├── Tools/
│   ├── FrontendToolRegistry.swift
│   └── ToolResultBridge.swift
└── Observability/
    └── ClientTelemetry.swift
```

并发模型：

- 核心 Thread Engine 使用 Swift Actor；
- UI Store 使用 `@MainActor`；
- 所有跨 Actor 数据满足 `Sendable`；
- 事件解析、游标更新和状态归并不得直接在 View 内实现；
- 组件只订阅 Projection Store；
- 原生衣物组件继续使用 SwiftUI；
- SDK 不强迫 iOS 采用 Web 组件或声明式跨端 UI Schema。

iOS 生命周期：

- 在本地安全存储最后确认的 Cursor；
- App 进入后台时允许当前系统连接按平台能力自然挂起；
- 不假设 iOS 后台可无限保持任意 SSE / Protobuf 长连接；
- App 回到前台后重新认证并执行 Catch-up；
- 可选通过 APNs 通知任务完成或需要审批；
- 后台推送不作为事件完整性的依据；
- 最终状态始终通过 Event Ledger / Snapshot 对齐。

## 11.4 Thread 级常驻事件流与发送时序

客户端不得在每次用户发送消息后，才开始建立事件订阅连接。对已经存在的
Thread，事件流应在用户进入 Thread 时提前建立。

### 已有 Thread 的标准时序

``` mermaid
sequenceDiagram
  participant UI as Web / iOS UI
  participant SDK as Durable Client SDK
  participant GW as Durable Gateway
  participant DB as Event Ledger
  participant RT as Agent Runtime

  UI->>SDK: Open existing Thread
  SDK->>SDK: Load last applied after_seq
  SDK->>GW: GET /threads/{id}/events?after_seq=N
  GW->>DB: Catch-up events after N
  DB-->>GW: Ordered event range
  GW-->>SDK: Catch-up then Live stream
  Note over SDK,GW: Thread visible期间保持 Thread-scoped stream

  UI->>SDK: User sends message
  SDK->>GW: POST /threads/{id}/runs
  GW->>RT: Accept / enqueue Run
  RT-->>GW: First Activity / Event
  GW-->>SDK: Push over already-open stream
  SDK-->>UI: Update native UI
```

必须遵守：

1.  用户进入已有 Thread 时，SDK 立即读取本地最后一个**已成功应用**的
    `after_seq`，并启动 Thread 级事件流。
2.  Thread 级流覆盖该 Thread 下所有 Run、Subagent、Tool 和 Activity；
    不为每条消息或每个 Run 重复建立独立连接。
3.  用户点击发送时，直接 POST 新 Run；不要等待第二次 GET 建连。
4.  Run 的事件通过已经建立的 Thread 流抵达，客户端再按 `run_id` 分发到
    对应 Run State Machine。
5.  Cursor 只在事件已通过 SequenceGuard、Reducer 和 Projection Store
    成功应用后持久化；仅收到网络字节不能推进已确认 Cursor。
6.  同一设备前台只需为当前活跃 Thread 保持一个主要订阅；切换 Thread 时
    先持久化当前 Cursor，再切换订阅。
7.  iOS 进入后台时不假设长连接能够持续；保存
    Cursor，前台恢复后重新认证并
    Catch-up。后台推送只作提醒，不替代事件账本。

### 新 Thread 的建连

新 Thread 尚无可预先订阅的 Thread ID。客户端创建 Thread 后可以并行启动
事件订阅和 POST Run；即使 Run 事件先于订阅到达，Event Ledger 的 Catch-up
也必须保证无丢失。

如需要进一步压缩首次 Activity 延迟，Gateway 可以提供 Durable Profile
订阅就绪确认：只有当服务端已注册实时订阅并完成 Catch-up 起始游标确认后，
才返回订阅就绪响应。该握手属于平台扩展，不是 AG-UI 标准事件。

### 延迟预算口径

`First Activity P95 < 250ms` 只对**已经建立并处于 Live 状态的 Thread
流** 定义，从 Run 被接受到客户端收到首个真实 Activity 事件计时。
首次创建 Thread 的冷启动建连时间单独统计，不得混入或隐藏在该指标中。

## 11.5 原生 UI Adapter

客户端 SDK 输出稳定的业务语义和状态，不负责统一 UI。

例如：

``` text
AG-UI Event
   ↓
Durable Client Engine
   ↓
Typed Projection
   ↓
Product Presentation Adapter
   ├── Web: StylingCard / ItemRefCard
   └── iOS: OutfitBoard / AskView
```

同一事件可以映射到不同端的原生组件，只要求业务语义一致，不要求像素、布局和组件树完全相同。

------------------------------------------------------------------------

# 12. 多产品与插件市场

## 12.1 产品注册

每个产品在 Product Registry 中声明：

- `product_code`
- 插件版本；
- 支持的 AG-UI 版本；
- 支持的 Durable Profile 版本；
- Tool Catalog；
- Capability；
- Projection Schema；
- Permission Policy；
- Client SDK 最低版本；
- 数据分类与保留策略；
- Home Shard Policy。

## 12.2 未来产品接入

目标产品：

- Aidrobe：衣橱、穿搭、试穿和生活助理；
- Startrips：旅程、媒体、地图、路线和多模态旅程 Agent；
- Bytellar：文档抽取、实体识别、身份裁决、知识图谱和人工审核；
- 未来任意 Agent 产品。

新产品不应重新实现：

- Run 生命周期；
- Event Ledger；
- Outbox；
- Cursor；
- Durable Workflow；
- Interrupt / Resume；
- Tool 幂等；
- 多端同步；
- 鉴权和审计；
- 事件回放；
- SDK 协议解析；
- TCK。

产品只需实现领域插件、业务 Tools、权限映射和原生 UI。

## 12.3 MCP / A2A / AG-UI 协同

| 技术             | 平台中的职责                                 |
|------------------|----------------------------------------------|
| MCP              | 连接外部 Tools、数据和能力                   |
| A2A              | Agent 与独立 Agent 系统协作                  |
| AG-UI            | Agent 与用户应用交互                         |
| Durable Agent OS | 持久化执行、权限、恢复、状态、审计和多端交付 |

AG-UI 不负责 Agent 的规划、工具执行或多 Agent 调度；Durable Kernel
负责这些平台能力。

------------------------------------------------------------------------

# 13. 安全、隐私和信任边界

## 13.1 零信任原则

以下内容全部视为不可信输入：

- 模型生成的 Tool Arguments；
- 用户消息和上传文件；
- 前端 Tool Result；
- 前端传回的 State；
- JSON Patch；
- MCP Server 响应；
- A2A Agent 响应；
- Provider Webhook；
- `RAW` / `CUSTOM` Payload；
- 外部 URL 和媒体引用。

## 13.2 权限模型

每个操作必须综合：

- Tenant；
- User；
- Device；
- Product；
- Thread；
- Run；
- Tool Scope；
- Domain Resource；
- Data Classification；
- Consent；
- Policy Version。

授权结果必须由服务端生成和验证。

## 13.3 数据保护

- 数据传输全程 TLS；
- 数据库和对象存储静态加密；
- 按租户或安全域使用密钥隔离；
- PII、地理位置、采购记录、完整 Prompt
  和系统指令不得进入普通客户端事件投影；
- 大型媒体使用短时效、最小权限签名 URL；
- 原始 Tool 参数和结果按数据分类加密保存；
- 审计记录与用户可见事件分离；
- 具备数据删除、保留期限、法律保全和备份生命周期策略。

## 13.4 Reasoning 事件

Reasoning Event 不等于必须展示模型内部完整思维链。

平台只允许发送经过策略批准的可展示活动摘要或安全元数据。Provider 的
`REASONING_ENCRYPTED_VALUE`
必须按不透明敏感数据处理，不能被解密展示或写入普通日志。

## 13.5 Tool 安全

- Tool 白名单；
- 参数 Schema 校验；
- 业务语义校验；
- 用户授权；
- 副作用分类；
- 速率限制；
- 超时和资源限制；
- 审计；
- 幂等；
- 敏感操作人工确认；
- 防 SSRF；
- 防 Prompt Injection；
- 输出脱敏；
- 防止 Markdown / HTML / SVG 可执行内容注入。

## 13.6 租户隔离

所有持久化记录必须有 Tenant Scope，服务端查询必须强制过滤。

PostgreSQL RLS 作为纵深防御，不能替代应用层显式 Tenant 授权。

事件订阅、Snapshot、Resume、Tool Execution、对象存储签名 URL
和导出功能都必须验证租户边界。

------------------------------------------------------------------------

# 14. Observability、时间旅行和 Agent 评测

## 14.1 全链路 Trace

统一 Trace Context：

``` text
HTTP Request
  └── Thread
       └── Run
            ├── Workflow
            │    ├── Node
            │    ├── Subagent
            │    └── Tool Execution
            ├── Model Call
            ├── Domain Transaction
            └── Event Append
                 └── Outbox Dispatch
                      └── Client Delivery
```

每个阶段记录：

- Trace ID；
- Span ID；
- Tenant / Product / Thread / Run；
- Subagent / Tool Execution；
- 模型和 Provider；
- Prompt / Tool / Plugin 版本；
- 输入输出摘要；
- Token 和成本；
- 重试；
- 等待时间；
- 事件序号；
- 数据库提交时间；
- 首个 Activity 时间；
- 首张已验证业务卡片时间；
- Narrative TTFT；
- 客户端收到和确认的游标。

## 14.2 时间旅行控制台

基于 Event Ledger 构建 Agent Studio：

- Thread 时间线；
- Run DAG；
- Subagent 树；
- Tool 调用时间轴；
- Activity 甘特图；
- 模型调用和成本；
- 领域 Revision；
- Track A 提交点；
- Track B 文本流；
- Interrupt / Resume；
- 事件帧级回放；
- 客户端投影重建；
- 多设备接收差异；
- 故障注入结果；
- Fixture 导出。

## 14.3 Replay 的边界

必须区分：

1.  **Event Replay**：从历史事件重建客户端投影，确定性要求最高。
2.  **Workflow Recovery**：恢复未完成执行，按 Durable Workflow
    语义运行。
3.  **Model Re-run**：重新调用模型，不保证输出完全相同。
4.  **Tool Re-run**：必须通过 Effect Ledger 和幂等策略，不能简单重复。
5.  **Domain Replay**：只在隔离环境中验证，不得默认重放生产副作用。

## 14.4 评测体系

每个产品维护：

- Golden Conversation；
- Golden Event Trace；
- Tool Call Fixture；
- Domain Validation Fixture；
- Interrupt / Resume Fixture；
- Cross-device Fixture；
- Chaos Fixture；
- Model Quality Dataset；
- Cost / Latency Dataset。

Agent 版本升级必须经过离线评测和必要的影子流量验证。

------------------------------------------------------------------------

# 15. 多区域与高可用架构

## 15.1 Thread Home Shard

每个 Thread 分配唯一 Home Shard：

- Home Shard 是该 Thread Event Ledger 的单写入区域；
- 全局 Edge 可以在任何区域接收请求；
- 请求路由到 Thread Home Shard；
- 多端订阅可以从本地 Edge 接入；
- 事件写入保持单写者顺序；
- 不允许两个区域同时对同一 Thread 发放有效写入 Lease。

## 15.2 Fencing Epoch

每次主区域接管增加 `lease_epoch`：

- 新 Worker 必须持有最新 Epoch；
- 所有领域提交必须校验 Epoch；
- 旧区域恢复后不得用旧 Epoch 写入；
- 事件账本的主写入权必须有唯一仲裁；
- 区域故障切换必须避免 Split Brain。

## 15.3 区域复制

目标：

- PostgreSQL 具备跨区域复制和故障转移；
- 对已确认提交的关键事务采用满足 RPO 目标的复制策略；
- Redis 仅做热数据和可重建缓存；
- Object Storage 采用跨区域复制；
- Temporal 集群和 Worker
  支持区域故障接管；必须设计并演练具体的多集群复制 /
  故障转移拓扑，不能假设单个默认 Temporal Cluster
  自动具备跨区域主动-主动能力；
- Home Shard 路由具备健康检查和自动切换；
- 客户端在区域切换后继续使用 Thread Cursor 恢复。

具体数据库产品和部署拓扑可以根据基础设施选择，但不能牺牲单 Thread
的单写者一致性。

------------------------------------------------------------------------

# 16. API 契约

## 16.1 核心 API

| API                                         | 方法 | 作用                           |
|---------------------------------------------|------|--------------------------------|
| `/agui/v1/agent`                            | POST | 标准 AG-UI Run                 |
| `/platform/v1/threads`                      | POST | 创建 Thread                    |
| `/platform/v1/threads/{id}`                 | GET  | Thread 元数据                  |
| `/platform/v1/threads/{id}/runs`            | POST | 创建 Durable Run               |
| `/platform/v1/threads/{id}/events`          | GET  | 从游标订阅事件                 |
| `/platform/v1/threads/{id}/snapshot`        | GET  | 获取权威 Projection Snapshot   |
| `/platform/v1/runs/{id}`                    | GET  | 查询 Run 状态                  |
| `/platform/v1/runs/{id}/cancel`             | POST | 请求取消 Run                   |
| `/platform/v1/runs/{id}/checkpoints`        | GET  | 查询安全检查点                 |
| `/platform/v1/interrupts/{id}`              | GET  | 查询待处理 Interrupt           |
| `/platform/v1/threads/{id}/runs`            | POST | 通过标准 `resume` 创建后续 Run |
| `/platform/v1/tools`                        | GET  | 查询当前产品可用 Tool Catalog  |
| `/platform/v1/products/{code}/capabilities` | GET  | 查询产品能力                   |
| `/platform/v1/threads/{id}/replay`          | POST | 创建只读事件回放会话           |

平台 Durable API 的 Body 是 `DurableRunRequest` 包装类型：`input` 是标准
AG-UI `RunAgentInput`，`execution` 是平台扩展。不要将包装类型发送到标准
`/agui/v1/agent` Endpoint。

## 16.2 创建 Durable Run

请求：

``` http
POST /platform/v1/threads/{thread_id}/runs
Authorization: Bearer <token>
Idempotency-Key: <stable-key>
Content-Type: application/json
Accept: application/vnd.durable-ag-ui.event+proto
```

``` json
{
  "input": {
    "threadId": "thread-1",
    "runId": "run-1",
    "protocolVersion": "1.0",
    "messages": [
      {
        "id": "message-1",
        "role": "user",
        "content": "帮我调整这套搭配"
      }
    ],
    "state": {}
  },
  "execution": {
    "domain_preconditions": [
      {
        "aggregate_type": "outfit",
        "aggregate_id": "outfit-1",
        "expected_revision": 12
      }
    ]
  }
}
```

单一聚合可以使用 `If-Match`；多聚合命令必须在 `domain_preconditions`
中逐项声明预期版本。标准 `/agui/v1/agent` 仍直接接收不带包装层的
`RunAgentInput`。

响应：

``` json
{
  "thread_id": "thread-1",
  "run_id": "run-1",
  "status": "accepted",
  "events_url": "/platform/v1/threads/thread-1/events",
  "snapshot_url": "/platform/v1/threads/thread-1/snapshot",
  "accepted_seq_id": 201,
  "protocol_version": "1.0",
  "delivery_profile": "durable/1"
}
```

相同 Idempotency Key + 相同请求指纹：返回原
Run，不再次触发模型或业务副作用。

相同 Idempotency Key + 不同请求指纹：返回明确冲突错误。

## 16.3 事件订阅

``` http
GET /platform/v1/threads/{thread_id}/events?after_seq=201
Accept: text/event-stream
X-AGUI-Delivery-Profile: durable/1
```

平台可以提供：

- Durable SSE；
- Durable Protobuf；
- 只读 Replay；
- 指定 Run 的事件过滤；
- 多设备订阅。

所有过滤都不能破坏 Thread 内的 Cursor 连续性。客户端过滤 Run
时仍然需要知道游标前进到哪里。

## 16.4 取消

断开 HTTP 不取消 Run。

显式取消：

``` http
POST /platform/v1/runs/{run_id}/cancel
```

取消是协作式的：

- 请求取消；
- Workflow 收到取消信号；
- 正在执行的 Activity 在安全点响应；
- 已发生的外部副作用不因取消而自动回滚；
- 需要补偿的动作进入 Saga Compensation；
- 最终发出符合 AG-UI 语义的取消终态。

## 16.5 错误语义

- Run 开始前被拒绝：HTTP 4xx / 5xx，不产生已开始 Run；
- Run 开始后失败：事件流以 `RUN_ERROR` 表达；
- 正常完成：`RUN_FINISHED`；
- 等待用户输入：`RUN_FINISHED` + interrupt outcome；
- 主动取消：`RUN_FINISHED` + cancelled outcome；
- 连接异常断开：客户端状态为 unknown / reconnecting，不能推断成功；
- Cursor 过期：平台错误 + Snapshot Resync 指引；
- Schema 不兼容：明确返回协议兼容错误，不静默丢弃关键业务数据。

------------------------------------------------------------------------

# 17. 工程仓库结构

``` text
durable-agent-os/
├── contracts/
│   ├── ag-ui/
│   │   ├── 1.0/
│   │   │   ├── schema.json
│   │   │   ├── schema.sha256
│   │   │   └── canonical-fixtures/
│   │   └── compatibility/
│   ├── durable-profile/
│   │   ├── envelope.proto
│   │   ├── delivery-profile.schema.json
│   │   └── api.openapi.yaml
│   └── codegen/
│
├── kernel/
│   ├── protocol-adapter/
│   ├── thread-control/
│   ├── run-control/
│   ├── workflow-engine-port/
│   ├── temporal-runtime/
│   ├── dag-orchestrator/
│   ├── subagent-manager/
│   ├── tool-gateway/
│   ├── policy-engine/
│   ├── interrupt-manager/
│   ├── checkpoint-manager/
│   ├── projection-service/
│   ├── event-ledger/
│   ├── outbox-dispatcher/
│   ├── durable-delivery/
│   ├── snapshot-archive/
│   └── tenant-security/
│
├── transports/
│   ├── standard-sse/
│   ├── standard-protobuf/
│   ├── durable-sse/
│   └── durable-protobuf/
│
├── sdk/
│   ├── typescript/
│   ├── swift/
│   ├── kotlin/
│   ├── python/
│   └── dotnet/
│
├── plugins/
│   ├── aidrobe/
│   ├── startrips/
│   ├── bytellar/
│   └── plugin-template/
│
├── clients/
│   ├── web/
│   ├── ios/
│   ├── android/
│   └── agent-studio/
│
├── ops/
│   ├── replay-console/
│   ├── run-inspector/
│   ├── tool-audit/
│   ├── cost-dashboard/
│   └── evaluation-studio/
│
├── infra/
│   ├── postgres/
│   ├── redis/
│   ├── temporal/
│   ├── object-storage/
│   ├── observability/
│   ├── deployment/
│   └── disaster-recovery/
│
└── tests/
    ├── protocol-tck/
    ├── cross-language/
    ├── durable-recovery/
    ├── tool-idempotency/
    ├── multi-device/
    ├── security/
    ├── chaos/
    ├── load/
    └── domain-fixtures/
```

------------------------------------------------------------------------

# 18. 直接构建完整目标态所需的工程工作流

本节不是把系统降级为分阶段缩水版。它列出完整系统必须形成的工程工作流及依赖关系。所有工作流最终都属于同一个目标架构。

## 18.1 契约与代码生成工作流

必须交付：

- 固定官方 AG-UI 1.0 Schema；
- Schema Digest；
- Durable Envelope Protobuf；
- OpenAPI；
- Python / TypeScript / Swift / Kotlin 生成代码；
- 官方 Schema 兼容性检查；
- 跨语言编码字节测试；
- 事件语义测试；
- 版本升级策略。

## 18.2 Event Ledger 工作流

必须交付：

- Thread Cursor；
- 原子 Event Append；
- Hash 分区；
- Event Outbox；
- Outbox Dispatcher；
- Redis Streams Fanout；
- Catch-up → Live；
- Sequence Guard；
- Snapshot；
- Archive；
- Cursor Expiration；
- Replay；
- 区域故障恢复。

## 18.3 Durable Workflow 工作流

必须交付：

- Temporal Cluster；
- Workflow Registry；
- Durable Run Workflow；
- Node State Machine；
- Child Workflow / Subagent；
- Activity Worker；
- Retry / Timeout；
- Heartbeat；
- Cancellation；
- Checkpoint；
- Workflow Migration；
- Continue-As-New；
- Worker 故障恢复；
- Effect Reconciliation；
- Saga Compensation。

## 18.4 Tool OS 工作流

必须交付：

- Tool Catalog；
- Tool Manifest Schema；
- Tool Registry；
- Permission Engine；
- Consent Policy；
- Server Tool Adapter；
- Frontend Tool Adapter；
- MCP Adapter；
- A2A Adapter；
- Provider Adapter；
- Tool Execution Ledger；
- Idempotency；
- Retry；
- Reconciliation；
- Audit。

## 18.5 Client SDK 工作流

必须交付：

- 标准 AG-UI 事件状态机；
- Durable Envelope Decoder；
- SSE / Protobuf Parser；
- Cursor Store；
- Reconnect Controller；
- Replay Manager；
- JSON Patch Engine；
- Snapshot Resync；
- Interrupt Store；
- Frontend Tool Bridge；
- Native UI Adapter；
- Client Telemetry。

## 18.6 Domain Plugin 工作流

必须交付：

- Product Registry；
- Plugin Contract；
- Domain Adapter；
- Context Loader；
- Tool Catalog Binding；
- Domain Validator；
- Domain Transaction；
- Projection Builder；
- Sanitizer；
- Plugin Version Migration。

Aidrobe 必须首先完成完整接入，并用真实用户业务流程验证，不得以静态 Demo
代替。

## 18.7 安全与治理工作流

必须交付：

- Tenant Isolation；
- Device Identity；
- RBAC / ABAC；
- Tool Permission；
- Consent；
- Secrets Management；
- KMS；
- PII Classification；
- Projection Sanitizer；
- Audit Trail；
- Retention；
- Data Deletion；
- Rate Limit；
- Abuse Detection；
- Supply Chain Security；
- Threat Model；
- Penetration Test。

## 18.8 Observability 工作流

必须交付：

- OpenTelemetry；
- Run / Workflow / Node / Tool Trace；
- Event Delivery Metrics；
- Cost Attribution；
- Replay Console；
- Evaluation Studio；
- Golden Fixtures；
- Incident Export；
- Production SLO Dashboard；
- Alerting；
- Audit Search。

## 18.9 Multi-region 工作流

必须交付：

- Home Shard Router；
- Regional Edge；
- Thread Ownership；
- Fencing Epoch；
- Database Replication；
- Workflow Failover；
- Object Storage Replication；
- Region Health；
- Disaster Recovery；
- Failover Drill；
- Split-brain Prevention。

## 18.10 依赖关系

``` mermaid
flowchart TD
  A["AG-UI Schema + Durable Contract"] --> B["Protocol Adapter + Codegen"]
  A --> C["Event Ledger Schema"]
  C --> D["Atomic Append + Outbox"]
  D --> E["Redis Fanout + Replay"]
  C --> F["Snapshot + Archive"]
  D --> G["Durable Workflow Integration"]
  G --> H["Run / Node / Checkpoint / Recovery"]
  H --> I["Tool OS + Effect Ledger"]
  B --> J["TS / Swift / Kotlin SDK"]
  E --> J
  F --> J
  I --> K["Domain Plugin Adapter"]
  J --> L["Native Product Clients"]
  K --> M["Aidrobe Full Integration"]
  M --> N["Cross-device / Chaos / Load Tests"]
  N --> O["Agent Studio + Production Operations"]
  O --> P["Multi-product + Multi-region"]
```

------------------------------------------------------------------------

# 19. 测试与一致性验证

## 19.1 AG-UI Protocol TCK

必须覆盖：

- 31 种事件结构；
- 事件字段必填和可选语义；
- Run 生命周期；
- Tool Call 序列；
- State Snapshot / Delta；
- Activity Snapshot / Delta；
- Interrupt / Resume；
- Subagent Attribution；
- Reasoning；
- Multimodal Content；
- Metadata；
- Unknown / Compatibility 行为；
- SSE；
- 官方 Protobuf；
- Durable SSE；
- Durable Protobuf。

## 19.2 跨语言一致性

Python、TypeScript、Swift、Kotlin 必须对相同 Fixture 得到相同的：

- Event Decode；
- Envelope Decode；
- Run State；
- Message State；
- Tool State；
- Activity State；
- Interrupt State；
- Projection State；
- Cursor Position。

对官方 Protobuf Canonical Fixture 做字节级验证；对 JSON
事件做结构与语义验证。

## 19.3 Durable Recovery TCK

| 编号 | 场景                                    | 验收                                                                 |
|------|-----------------------------------------|----------------------------------------------------------------------|
| D-01 | Run 接受后 API 进程立即崩溃             | Command Outbox 启动 Workflow                                         |
| D-02 | Workflow Worker 执行中崩溃              | Workflow 自动恢复                                                    |
| D-03 | Tool 已执行但结果写入前崩溃             | 根据 Effect Ledger 核对，不盲目重复副作用                            |
| D-04 | 数据库提交后 HTTP 响应丢失              | 相同幂等键返回原 Run                                                 |
| D-05 | Event 写入后 Redis 发布前崩溃           | Outbox 重发                                                          |
| D-06 | Redis 发布成功但标记失败                | 重复事件被客户端去重                                                 |
| D-07 | 客户端收到事件后立即崩溃                | 重启后从已确认 Cursor 恢复                                           |
| D-08 | Catch-up 与 Live 交界处持续有新事件     | 无丢失、无乱序，重复可去重                                           |
| D-09 | Redis Stream 被裁剪                     | Event Ledger 补齐                                                    |
| D-10 | Cursor 超出在线保留范围                 | 明确 Snapshot Resync                                                 |
| D-11 | Checkpoint Schema 升级                  | 迁移或明确拒绝，不能静默损坏                                         |
| D-12 | Temporal Activity 超时                  | 按 Tool 幂等策略处理                                                 |
| D-13 | 区域切换后旧 Worker 恢复                | Fencing Token 阻止旧写入                                             |
| D-14 | 同一 Interrupt 被两台设备同时回答       | 只有一个原子解决成功                                                 |
| D-15 | Resume 漏掉一个 Interrupt               | Run 开始前拒绝                                                       |
| D-16 | 同 Idempotency Key 不同参数             | 返回冲突，不执行                                                     |
| D-17 | 用户主动取消                            | 安全点取消并记录终态                                                 |
| D-18 | 客户端只断网不取消                      | 后台 Run 继续执行                                                    |
| D-19 | Tool Provider 返回未知结果              | 进入核对或人工复核                                                   |
| D-20 | 事件重复、乱序和缺帧混合                | SDK 能自动恢复到权威投影                                             |
| D-21 | Track B 以 40–60 token/s 连续输出       | 50–100ms 微批后文本完整、顺序不变，DB Commit 频率显著低于 token 频率 |
| D-22 | 一个批次包含 N 条混合事件               | 一次事务分配连续 N 个序号，Event 与 Outbox 一一对应                  |
| D-23 | 同一 Thread 多个生产者并发追加          | 批次之间严格线性化，不重号、不乱序、不留下已提交空洞                 |
| D-24 | 高频 Activity 进度和 Worker Heartbeat   | 阶段跃迁不丢，进度按节流策略合并，内部心跳不进入 Event Ledger        |
| D-25 | Hash 分区历史归档与删除                 | 归档校验后限速删除，WAL、复制延迟和 Autovacuum 保持在阈值内          |
| D-26 | 已有 Thread 页面进入后立即发送          | POST Run 复用已建立的 Thread Stream，不额外等待事件连接 RTT          |
| D-27 | 新 Thread 的 POST 先于 GET 订阅完成     | Catch-up 补齐所有事件，不丢首个 Activity                             |
| D-28 | 两个产品使用相同 Tool idempotency key   | 不同 product/tool scope 不冲突；相同 scope 不同参数指纹被拒绝        |
| D-29 | 跨库 Domain Commit 处于 pending_sync    | Snapshot 显示草稿同步中，不显示已保存                                |
| D-30 | Domain Commit 进入 reconciling / failed | SDK 显示核对或失败状态，不静默升级为 confirmed                       |

## 19.4 Aidrobe 业务验收

- 已有衣物组件正常展示；
- Agent 继续调用已有业务 Tools；
- Track A 只能提交已校验的衣物实体；
- Track B 只基于权威决策解释；
- 两端收到相同领域 Revision；
- iOS 断网后恢复；
- Web 与 iOS 同时编辑时不发生静默覆盖；
- Interrupt 可跨设备解决；
- 试穿和导入 Worker 进度真实推送；
- 任何失败都能定位到 Run / Node / Tool；
- Replay 可以还原客户端看到的精确投影；
- 恢复操作不重复触发已完成的业务副作用。

## 19.5 混沌测试

必须持续注入：

- 网络断开；
- DNS 故障；
- Redis 重启；
- PostgreSQL 主从切换；
- Worker 被杀；
- Temporal Worker 滚动升级；
- Provider 超时；
- Provider 重复回调；
- API 连接池耗尽；
- Outbox 堆积；
- 客户端切后台；
- 多设备同时提交；
- Token 过期；
- Schema 版本不匹配；
- 对象存储暂时不可用；
- 跨区域链路抖动。

------------------------------------------------------------------------

# 20. 目标 SLO 与工程指标

以下是完整目标态的设计目标，不是未经压测的当前性能承诺。必须通过指定工作负载、模型
Provider、区域和客户端设备实测。

| 指标                                  | 目标                                                        |
|---------------------------------------|-------------------------------------------------------------|
| Run 接受响应                          | P95 \< 150ms（不包含模型执行）                              |
| 首个真实 Activity                     | P95 \< 250ms（Run 被接受后，且 Thread Stream 已处于 Live）  |
| Track B 文本事件合并                  | 默认 50ms、最大 100ms 微批窗口；内容完整且顺序不变          |
| Event Ledger 写入放大                 | 对连续文本输出，数据库事务数按合并窗口而非模型 token 数增长 |
| Event Ledger Commit → Live Fanout     | P95 \< 100ms，P99 \< 300ms                                  |
| 1,000 条积压事件 Catch-up             | P95 \< 500ms（基准环境）                                    |
| 已提交事件丢失                        | 0                                                           |
| 客户端重复事件                        | 允许传输层重复，应用层重复效果为 0                          |
| 幂等 Tool 重复业务效果                | 对具备幂等/核对能力的 Tool 为 0                             |
| 已验证衣物卡片首现                    | 目标 P95 \< 3s（指定 Aidrobe 基准任务）                     |
| Track B 首字延迟                      | 目标 P95 \< 500ms（权威决策提交后，指定 Provider 基准）     |
| TS / Swift / Kotlin Projection 一致性 | Golden Fixture 100% 一致                                    |
| Thread 单写者一致性                   | 不允许 Split Brain                                          |
| 服务可用性                            | 目标 99.95% 月度                                            |
| 已确认关键事务 RPO                    | 目标 0（依赖同步复制与区域策略）                            |
| 区域故障 RTO                          | 目标 \< 60s（需演练验证）                                   |
| 审计可追踪性                          | 所有副作用 Tool 100% 可关联到 Run / Tool Execution          |

不允许在演示页面中将模拟计时器写成真实
SLO。所有数字必须有压测报告、测量定义和运行环境。

------------------------------------------------------------------------

# 21. 风险与必须持续验证的假设

| 风险                                | 影响                 | 处理原则                                       |
|-------------------------------------|----------------------|------------------------------------------------|
| AG-UI 官方 Schema 演进              | SDK 与平台兼容性     | 固定 Schema Digest，独立做版本升级             |
| Durable Profile 过度扩展            | 形成第二套私有协议   | 只扩展交付元数据，不重定义 AG-UI 事件          |
| Temporal 与 PostgreSQL 双系统一致性 | Run 状态与事件不一致 | Workflow Command Outbox + 状态对账             |
| 外部副作用不可幂等                  | 重复执行或结果未知   | Effect Ledger + Reconciliation + Manual Review |
| Event Ledger 规模增长               | 存储和查询成本       | Hash 分区、Snapshot、Archive、Retention        |
| Thread 热点                         | Cursor 行锁争用      | Thread Shard、批量事件追加、隔离高频 Activity  |
| 多端 Projection 不一致              | UI 状态漂移          | 单一 Schema、Reducer TCK、Snapshot 自愈        |
| 多区域写冲突                        | Split Brain          | Home Shard + Fencing Epoch                     |
| Reasoning / RAW 泄漏                | 敏感信息暴露         | 默认不出站、严格白名单和数据分级               |
| Agent 结构过度拆分                  | 复杂度和延迟增加     | 领域适配优先，拆分必须有可测收益               |
| 自研 SDK 维护成本                   | 长期协议漂移         | 官方 Schema 生成、TCK 和兼容性测试             |

------------------------------------------------------------------------

# 22. 最终验收定义

只有以下全部成立，才可以称为 Durable Agent OS 完整目标态：

1.  AG-UI 1.0 标准协议结构和行为完全符合官方规范。
2.  标准 SSE 和标准 Protobuf Binding 与 Durable 扩展严格区分。
3.  Durable SSE / Protobuf 能在断线后按游标恢复。
4.  Event Ledger 是唯一事件事实来源，Redis 丢失不影响恢复。
5.  业务提交、事件账本和 Outbox 保持事务一致。
6.  Workflow 不依赖单个 API / Worker 进程的内存生命周期。
7.  Worker 崩溃后能够从安全检查点恢复。
8.  外部副作用具有明确的幂等、核对或补偿策略。
9.  Interrupt / Resume 完全符合 AG-UI 1.0 语义。
10. Thread 并发和领域 Revision 冲突得到明确控制。
11. Domain State、Run State、Projection State 和 UI State 完全分离。
12. Web、iOS、Android 使用统一事件语义和各自原生 UI。
13. Aidrobe 现有 Agent、Tools 和衣物组件被保留并成功接入。
14. 未来产品可以通过 Domain Plugin 复用内核。
15. 所有副作用 Tool 可审计、可追踪、可核对。
16. 多租户和多区域边界经过安全与故障演练。
17. 时间旅行控制台可以重建历史客户端投影。
18. 跨语言 TCK、Durable Recovery TCK、Security TCK 和 Chaos TCK
    全部通过。
19. 生产 SLO 有真实测量证据。
20. 第二个独立产品成功复用同一平台，证明它是平台而非 Aidrobe 专用后端。

------------------------------------------------------------------------

# 23. 最终架构结论

要构建的不是一个 AG-UI SDK，也不是一个更复杂的聊天系统。

它是一套 Agent 时代的交互与执行操作系统：

- AG-UI 定义 Agent 如何与应用交互；
- Durable Kernel 定义 Agent 如何长期运行；
- Event Ledger 定义系统如何记住发生过什么；
- Workflow Engine 定义系统如何在故障后继续工作；
- Tool OS 定义 Agent 如何安全地使用能力；
- Domain Plugin 定义 Agent 能为具体产品做什么；
- Native SDK 定义每个终端如何呈现体验；
- Observability 定义系统如何解释、审计和改进自身；
- Multi-region Infrastructure 定义系统如何持续服务。

最终用户感知到的不是“换了一种协议”，而是：

- Agent 一开始工作，用户就能看到真实进度；
- 已验证的业务结果可以立即呈现；
- 复杂任务可以持续运行；
- 用户随时离开、断网或换设备，回来仍能继续；
- 用户可以在任意设备审批和修改；
- Agent 可以并行调度工具和子 Agent；
- 业务数据不会因为模型输出或客户端状态而被污染；
- 整个执行过程可以追踪、回放、审计和评测；
- 同一套底座可以承载多个完全不同的 Agent 产品。

**最终目标：让 Agent 不再只是一次 HTTP
请求里的模型调用，而成为可以长期运行、持续协作、可恢复、可治理、可审计的应用执行主体。**

------------------------------------------------------------------------

# 附录 A：官方协议参考

以下链接是协议事实的核验基准。实现时必须以固定版本的官方 Schema
和规范正文为准。

1.  AG-UI Repository：<https://github.com/ag-ui-protocol/ag-ui>
2.  AG-UI 1.0 Specification：<https://docs.ag-ui.com/spec/1.0>
3.  AG-UI 1.0 JSON Schema：<https://docs.ag-ui.com/spec/1.0/schema.json>
4.  HTTP + SSE
    Binding：<https://docs.ag-ui.com/spec/1.0/basic/transports/http-sse>
5.  HTTP + Protobuf
    Binding：<https://docs.ag-ui.com/spec/1.0/basic/transports/http-protobuf>
6.  Event Patterns：<https://docs.ag-ui.com/spec/1.0/basic/patterns>
7.  Interrupts and
    Resume：<https://docs.ag-ui.com/spec/1.0/basic/patterns/interrupt-resume>
8.  AG-UI 1.0 Migration Guide：<https://docs.ag-ui.com/migrating-to-1-0>

# 附录 B：原 v1.0 设计在 v2.0 中的修订记录

| 原设计                                     | v2.0 修订                                                                           |
|--------------------------------------------|-------------------------------------------------------------------------------------|
| Varint Protobuf 长度前缀                   | 官方 Binding 改为 4 字节 unsigned 32-bit Big-endian；平台 Envelope 使用独立媒体类型 |
| `payload_json` 作为官方 Protobuf 事件负载  | 官方事件 Protobuf 由官方 Schema 生成；Durable Envelope 嵌入其编码字节               |
| 将 `Last-Event-ID` 描述为 AG-UI 标准能力   | 明确它是 Durable SSE Profile 扩展，标准 AG-UI Consumer 忽略该字段                   |
| 将 Interrupt 描述为字符串 outcome          | 使用官方 `RUN_FINISHED.outcome.type = interrupt` 和 `interrupts[]`                  |
| 将 Resume 视为同一个 Run 恢复              | 明确恢复时创建新 Run，通过 `RunAgentInput.resume` 连接前一中断 Run                  |
| Event Log 按 created_at 分区并使用复合主键 | 改为 Thread Hash 分区，保证 `(tenant_id, thread_id, seq_id)` 唯一                   |
| 协议 ID 被数据库 UUID 列限制               | `thread_id` / `run_id` 使用 TEXT 保留 AG-UI opaque string 语义                      |
| Thread 保存单一 latest_domain_revision     | 改为聚合级 Domain Revision / Domain Preconditions / Domain Commit References        |
| Protobuf Envelope 使用 uint64 游标         | 与 PostgreSQL BIGINT 对齐，使用正数 int64 游标                                      |
| 只描述 Outbox 领取，未定义同 Thread 顺序   | 增加 Thread Dispatch Lease、Fencing Token 和 last_dispatched_seq                    |
| `append_and_publish()` 同时写库和推 Redis  | 改为事务内 Event + Outbox，异步至少一次分发                                         |
| 仅靠 asyncio TaskGroup 恢复执行            | 引入 Durable Workflow Engine；进程内并发不承担持久化语义                            |
| 把断网续传等同于任务恢复                   | 分离 Delivery Recovery、Workflow Recovery 和 Tool Effect Recovery                   |
| 宣称外部副作用绝不重复                     | 明确 at-least-once + 幂等 + 核对 + 补偿，不承诺任意 Provider exactly-once           |
| 业务 State 与 Agent Shared State 混合      | 分离 Domain State、Run State、Projection State、Ephemeral UI State                  |
| 强制 Aidrobe 拆成四个 Agent                | 改为现有 Agent Runtime Adapter 优先，Subagent 拆分按收益决定                        |
| 固定声称 Swift SDK 覆盖 21/31 事件         | 改为按当前官方 Schema 和 TCK 实测，不预设社区包覆盖数量                             |
| 断言 iOS 后台可持续保持流式连接            | 改为持久化 Cursor、前台恢复、可选 APNs 通知，不依赖后台长连接保证                   |
| 用模拟演示数字代表性能承诺                 | 所有 SLO 必须通过真实负载和生产测量验证                                             |
| 仅按 Aidrobe 单产品设计                    | 升级为 Tenant / Product / Plugin / Home Shard 多产品平台                            |

------------------------------------------------------------------------

**文档结束。**

------------------------------------------------------------------------

# 附录 C：v2.1 高频运行时细则修订记录

| 主题                  | v2.1 明确的工程约束                                                              |
|-----------------------|----------------------------------------------------------------------------------|
| Track B 高频文本      | 增加 50–100ms 微批合并；token 完整保留，按实际事件分配序号                       |
| Event Ledger 批量追加 | 单事务为 N 条事件分配连续序号，批量写 Event 和 Outbox                            |
| Hash 分区长期维护     | 归档校验后限速分批删除，监控 WAL、IOPS、复制延迟和 Autovacuum                    |
| Activity Delta        | 阶段跃迁立即发出；同阶段进度 250–1000ms 节流；内部 Heartbeat 不进入账本          |
| 移动端事件流          | 已有 Thread 进入时提前建立 Thread 级常驻订阅，发送消息复用连接                   |
| 新 Thread 首次建连    | 并行建连与 POST；Catch-up 保证无丢帧，可选等待订阅就绪                           |
| Tool 幂等唯一性       | 唯一键改为 Tenant + Product + Tool + Idempotency Key                             |
| Domain Commit 状态    | `pending_sync` / `confirmed` / `reconciling` / `failed` 进入统一平台投影命名空间 |
| SDK 状态展示          | 双端使用相同状态枚举，明确区分草稿同步中、已确认、核对中和失败                   |

v2.1 不改变 v2.0
的完整目标态和平台边界，只把四项高频运行时约束落实为明确的数据结构、算法、客户端时序和验收用例。
