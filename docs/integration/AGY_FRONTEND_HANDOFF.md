# AGY · Durable Agent OS v2.1 接入

RN Web / Expo 和 SwiftUI 可以先用仓内 fixtures 开发 ThreadSession、解码器与投影 Store。当前交付为后端隔离分支的未提交代码，尚无本版 CI、部署或真机结果。契约示例是输入语料。接通服务时先读 capabilities 并记录实际后端版本、配置和两端提交。

## 取契约

| 读取内容 | 用途 |
|---|---|
| [平台 OpenAPI 3.1](../../contracts/durable-profile/api.openapi.yaml) | 全部 13 个 operation 的请求、响应与媒体类型。JSON 表示法也是合法 YAML。服务中下载路径为 `/contracts/durable-profile/api.openapi.yaml`；保留相对目录以解析引用。 |
| [AG-UI 1.0 Schema](../../contracts/ag-ui/1.0/schema.json) 和 [digest](../../contracts/ag-ui/1.0/schema.sha256) | 标准 RunAgentInput、Event 与 31 种事件。固定 SHA-256 为 `4b5c93226838a0e72d88e6c5df20633c686c49fcb75d9be2815c6cbf9e48e71a`。 |
| [Durable Envelope](../../contracts/durable-profile/envelope.proto) 和 [归一化交付记录](../../contracts/durable-profile/delivery-profile.schema.json) | Envelope 版本 1，交付 profile 为 `durable/1`。复用相同的官方内层事件。 |
| [投影](../../contracts/projections/aidrobe.schema.json)、[领域提交](../../contracts/projections/domain_commit_status.schema.json)、[前端工具](../../contracts/durable-profile/frontend-tools.json) | 强类型卡片、四态与工具回执。 |
| [HTTP 交换样例](../../contracts/fixtures/http/exchanges.json)、[wire bytes](../../contracts/fixtures/wire/README.md)、[逐帧场景和期望](../../contracts/fixtures/scenarios/README.md) | 每个 operation 均有样例。样例对应独立前置状态，部分示例展示关闭 Ask 的能力发现。 |
| [双端矩阵](CLIENT_CONTRACT_MATRIX.md) | 原生组件接线、平台生命周期、AGY 需核对的符号与验收证据。 |

## 建立 ThreadSession

1. 使用原有 Bearer token 鉴权，token 轮换后重新发起 GET。现有 Aidrobe 使用个人租户。服务端由登录主体确定 tenant、owner、product。用户切换、清空数据或注销时隔离或清除本地缓存。开发环境的 `X-User-Id` 只供既有开发鉴权入口。
2. `POST /platform/v1/threads`，JSON 为 `{}` 或 `{"thread_id":"thread-1","product_code":"aidrobe"}`，201 返回 Thread 元数据。客户端自选稳定 ID 可安全重试同名创建。使用服务端签发时保留响应中的 UUIDv7。
3. 已有 Thread 页面进入前台时，ThreadSession 先读取最后**成功应用**的 cursor，启动唯一的 ThreadSubscription。GET `/platform/v1/threads/{thread_id}/events?after_seq=N`。长连接涵盖所有 Run。点击发送直接 POST Run。首建 Thread 后 POST 与 GET 可并行；丢失首次 HTTP 响应时复用原幂等键。
4. POST `/platform/v1/threads/{thread_id}/runs`。发送 `Authorization`、`Content-Type: application/json`、稳定的 `Idempotency-Key`（1–160 个可打印 ASCII 字符）。body 是 `{"input":RunAgentInput,"execution":{...}}`。返回 202 裸 JSON，含 `events_url`、`snapshot_url`、`run_id` 和十进制字符串 `accepted_seq_id`。这个序号表示已落账的 RUN_STARTED；安装客户端状态仍从本地 applied cursor 继续。重复键同参数返回同一接受结果；不同请求返回 409。
5. iOS 切后台持久化已应用 cursor，允许系统挂起连接。回前台重认证并 catch-up。RN 页面卸载、切 Thread 或取消网络请求仅关闭订阅；用户主动停止时 POST `/platform/v1/runs/{run_id}/cancel`。202 后继续消费到终态。

ID 当作不透明字符串保留。API 响应内的 URL 可直接使用。自行拼接 path segment 时，匹配 `[A-Za-z0-9_-][A-Za-z0-9._-]*` 的 ID 直接使用，其余编码为 `~` 加 UTF-8 的无 padding base64url。域 ID 长度限制为 512 UTF-8 字节。JSON body 内始终使用原始 ID。

Thread 创建、查询、snapshot 和 replay 的 JSON 中都有 `thread_generation`（UUID）。每个本地快照持久化账号、产品、thread_id、thread_generation、applied cursor。已有 generation 的订阅、分页 replay、POST Run、cancel 请求都发送 `X-Durable-Thread-Generation`。订阅 200 的同名响应头标识本次连接的世代。收到 410 时关闭旧流，按 snapshot_url 读取快照。若世代已变，丢弃旧世代的待发操作和设备调用。原子安装投影和 generation，再从 snapshot.through_seq_id 订阅。旧版存储有非零 cursor 却缺少 generation 时，进入 Thread 应先安装快照。同名 Thread 被删除后重建可能再次出现相同序号。

## 四种流与重连

| 接口 | 请求和响应 |
|---|---|
| 标准 SSE | `POST /agui/v1/agent` 的 body 为裸 RunAgentInput。Accept 明写 `text/event-stream`。200，LF 分隔，每个 data 为完整事件。忽略其余 SSE 字段。只有 RUN_FINISHED / RUN_ERROR 决定终态。截断时可用新 runId 重新发起。 |
| 标准 Protobuf | 同一 JSON POST，Accept 包含 `application/vnd.ag-ui.event+proto` 时按官方规则协商，并准备接受 SSE。每帧 4 字节无符号大端长度 + 官方 ag_ui.Event bytes。 |
| Durable SSE | Thread GET，Accept 为 `text/event-stream`，发送 `X-AGUI-Delivery-Profile: durable/1`。每块的 `id:` 是 seq，`durable:` 是一行 JSON 元信息，`data:` 是标准 Event；空行结束，忽略心跳注释。原生浏览器 EventSource 丢弃自定义行，RN Web 使用可读 fetch body。跨 origin 时沿用服务端已有 CORS 设置。 |
| Durable Protobuf | 同一 GET 的 Accept 为 `application/vnd.durable-ag-ui.event+proto`。4 字节大端长度 + 平台 DurableEventFrame；解析 field 8 的官方事件字节，再进入同一 Reducer。按实际 Content-Type 选 parser。 |

SSE 要用增量 UTF-8 解码器，完整拼接 data 行后再 JSON decode。二进制维护 header/body 两种读帧状态，处理半头、半帧、单 chunk 多帧和 EOF；按 16 MiB 的接收保护上限拒绝过长帧。先核对 envelope_version、digest、Thread 和事件自带归属，再按 frame.run_id 路由。standard 与 durable 的二进制媒体类型分别协商。BigInt / Int64 存储 seq；JSON 及 SSE 游标使用十进制文本（覆盖大于 2^53 的 fixture）。

SequenceGuard 以账号、产品、Thread 及其 generation 隔离。先校验连接世代。seq ≤ applied 时去重。seq = applied + 1 时依次完成事件校验、Reducer、投影校验，然后在同一本地事务保存新状态与 cursor。seq 超前时保留有界缓冲，重新从 applied 打开流补洞。cursor 与 view 分开存储但不支持原子更新的平台可将两者封装为一个可替换的版本记录。失败时保留旧状态及 cursor。重连指数退避加 jitter。401 按原有 token 刷新流程处理。

GET 可用 `Last-Event-ID` 替代 query，两个游标同时提供时必须一致。410 `cursor_expired` 的 `data.snapshot_url` 指向 GET snapshot。一次性安装 `state_projection`、`messages_projection`、`runtime_projection`、`through_seq_id`，然后从该 cursor 追赶。服务端可返回比 latest_seq_id 更早的可恢复前缀。只读分页回放用 POST replay 的 `after_seq`、`limit`（1–256），从第一页固定 `through_seq`，后页使用 `next_after_seq`。在线保留范围外默认走快照恢复。历史查阅可显式传 allow_archive=true；一次返回一段已验证归档，凭 has_more 继续。归档不可用返回 503，期间重新鉴权。

服务端逐页校验在线账本。校验失败时，replay 或 snapshot 返回 HTTP 503、`code="ledger_unavailable"`。快照重建不可用对应 `snapshot_unavailable`，归档读取失败对应 `archive_unavailable`。已经收到 200 响应头的 SSE 或 Protobuf 流可能直接 EOF。保留最后已应用的游标，将未收到终态的 Run 标为连接中断。若重连后反复在相同位置截断，用只读 replay 查询该页的结构化错误，并退避重试。收到 503 时维持现有投影与游标，避免因重连重复提交业务命令。[HTTP 503 样例](../../contracts/fixtures/http/exchanges.json)

## Ask、领域提交与 Activity

Ask 使用最后一个用户文本消息，长度 1–2000 字符；累积历史与 resume 同属标准 input。服务器只从当前会话允许的领域上下文读取衣物。首次 Ask 尚未绑定 ask_conversation，发送时省略版本前提。已有对话的单聚合编辑可只发 `If-Match: "12"`，服务端在当前账号与 Thread 下解析绑定。ETag 只接受一组双引号包裹的无前导零十进制整数，范围 0～9007199254740991。也可用权威投影里的 aggregate_id 与 revision 构造 `execution.domain_preconditions`。两种形式一起发送时，聚合和版本都须一致。

带 If-Match 的新请求若缺少绑定或版本已过期，返回 412 `precondition_mismatch`。先读取当前投影，再由用户决定如何处理差异。已接受后丢失响应，使用原 Idempotency-Key、runId 和相同前提重发，服务端返回原 202。只传 body 与只传 header 的等价版本前提可互换。接受后发生的新竞争仍由领域事务校验并产生冲突 Interrupt。资源观察 Run 省略二者。带 revision 的设计操作仍依赖设计师会话开关。[单聚合编辑及错误请求样例](../../contracts/fixtures/http/exchanges.json)

`STATE_SNAPSHOT.snapshot` 替换投影，`STATE_DELTA.delta` 是 RFC 6902 操作组。应用到副本，在目标路径、基础版本、状态转移和 schema 校验成功后原子替换。拒绝对象原型相关路径、越界索引、未识别的可写路径；失败重新拉 snapshot。领域状态由 domain API 提交。本地衣物卡按 `aidrobe.item_ids` 绑定可访问的实体，使用原有资源接口重新获取展示数据。图片签名按原域接口的时效处理。Run 由 run_id 分组，Subagent 由 subagentRunId 关联，工具按 toolCallId，Activity 按 run_id、activityType 和 messageId。增量文本按 messageId 追加。

| domain_commit.status | 显示与动作 |
|---|---|
| pending_sync | 草稿已生成，正在同步保存。 |
| confirmed | 服务端已确认保存。 |
| reconciling | 正在确认保存状态；抑制重复写入。 |
| failed | 保存失败；保留可审查失败状态。 |

状态来自 `snapshot["com.example.durable"].domain_commit`。同一提交的 confirmed、failed 终结该 ID。不同 aggregate 的 revision 独立；设备时间、TCP 收包或等待超时都不能推进业务状态。同库 Ask 的成功提交可以直接产生 confirmed。

跨库提交由受信任的领域服务触发同步。ThreadSubscription 可能先收到一个本机没有 POST 过的 `RUN_STARTED`，两端都要按其 run_id 建立 Run 视图。随后收到的 `STATE_SNAPSHOT` 沿用上述投影，按 domain_commit.id 跟踪保存状态。`confirmed` 快照之后是 `RUN_FINISHED(outcome.type="success")`，`failed` 快照之后是 `RUN_ERROR(code="domain_commit_failed")`。断线时从原 applied cursor 追赶，客户端无需发起同步请求。逐帧预期涵盖成功和核对后失败两条路径。[领域同步 Run 向量](../../contracts/fixtures/scenarios/domain-sync-run.json)

观察现有导入或试穿任务时，在 Durable Run 的 `execution.observe` 传 `{"kind":"import","resource_id":"<task UUID>"}` 或 `{"kind":"tryon","resource_id":"<asset UUID>"}`，input.messages 为 []，省略 tools、resume、领域写前提。服务端验证 owner 和资源类型，并捕获从接受起的已提交阶段。Activity 的 content 含 resource_id 与 stage。导入可经历 queued / processing / waiting_confirm / completed / failed；waiting_confirm 表示识别已完成、由原界面确认衣物。试穿可经历 queued / processing / quality_check / ready / rejected_by_quality_gate / failed。只有源系统实际提交过的阶段才发出。资源被删除产生 resource_deleted；取消此 Run 只结束观察。生产试穿 Provider 仍需单独接入。

## Frontend Tool 与跨设备 Interrupt

从 GET tools 和本机 registry 的交集注册可用动作。当前只广播已验证衣物的 `ui.focus_garment_slot`。Run input.tools 按官方格式给出 name、description、parameters。收到 TOOL_CALL_START / ARGS / END 时组装参数；在 RUN_FINISHED 的 success.pendingToolCallIds 中确认后才执行。核对 item_id 格式、实体归属、组件可见性，记录已处理 call ID，设备不可执行时可回 acknowledged=false。结果放进后续新 Run 的 messages 尾部：

```json
{"id":"result-1","role":"tool","toolCallId":"call-1","content":"{\"acknowledged\":true}"}
```

后续 Run 需一次覆盖该 Thread 当前全部待答 calls，设备执行失败时发送带 `error` 和 `content` 的标准 Tool Message。新 Run 的 CUSTOM `durable.frontend_tool.resolved` 给出 `receipts[]`，每项含 previous_run_id 和 tool_call_id。可选 status 为 declined 或 failed，省略表示 completed。设备动作以世代及 call ID 去重。focus 动作采用清单的 8 秒执行预算，失败时上报结果。已消费的同内容回执可保留在累积历史。最后一条消息为 user 表示提交新问题，为 tool 表示仅回执。有 resume 时按 resume 处理。三种结果见[设备回执向量](../../contracts/fixtures/scenarios/frontend-tool.json)。

发生 revision_conflict 时，原 Run 的终态 `RUN_FINISHED.outcome.type="interrupt"` 带 interrupts。按 Thread 终态 seq 确定最近的 interrupted Run。用 GET interrupt 检查 status、expires_at、response_schema。当前实现支持 keep_current 和 retry_current。新建同 Thread 不同 runId，保留历史消息与状态，input.resume 为该 Run 的每个 ID 各提供一条 resolved + payload 或 cancelled。已过期条目只能 cancelled，客户端提交前检查整组覆盖情况。新 Run 使用新 Idempotency-Key，网络重试保留该键。遇 409 刷新状态。新 Run 的 CUSTOM `durable.interrupt.resolved` 通知其他设备关闭提示。只有后续权威事件可宣布保存。

## 错误、兼容与验收

标准客户端声明自己支持的 protocolVersion，producer 在 RUN_STARTED 声明自身版本 1.0。遇到同 major 新 minor 或暂时无法解析的声明，继续用已知字段处理。已知字段类型错误须停止。输入兼容向量覆盖嵌套的新内容类型、开放 JSON 与坏类型。标准流按官方 processing model 依次执行兼容转换、middleware、过滤未知项、chunk 展开和生命周期校验。Durable 客户端另行检查外层版本和 digest，不能识别其交付格式时保留游标。[输入兼容向量](../../contracts/fixtures/http/input-compatibility.json) · [官方处理模型](https://docs.ag-ui.com/spec/1.0/basic/processing) · [官方版本规则](https://docs.ag-ui.com/spec/1.0/basic/versioning)

平台拒绝返回裸 `{code,message,data}`，data 为对象；既有边缘限流或通用 500 仍可能为数字 code、null data。按 HTTP 状态先分流。400/415/422 修复请求，401 刷新登录，404 资源或权限不可见，406 修正 profile / binding，409 处理幂等或游标/并发冲突，410 安装快照，412 核对单聚合前提，413 缩小请求，421 由可信 gateway 路由至 home region，429 退避，503 等待能力可用。已开始 Run 的执行错误消费 RUN_ERROR。交付连接中断独立标为 reconnecting。服务端支持的 schema 版本与客户端固定 digest 不匹配时停止应用并提示升级。

AGY 从 [D-21–D-30 输入](../../contracts/fixtures/scenarios/recovery-cases.json) 依序对照两端输出，记录实际应用 cursor、消息全文、阶段、pending calls、中断状态和每次 projection。D-21/22/23/24/25/28 同时需要后端故障注入或 DB 观测；D-26/27 需真机或浏览器记录连接数和事件序列；D-29/30 检查文案与业务写入次数。已有 live Thread 的 first-activity、冷建连、Track B 首字分别计时。完成跨端验收所需的客户端 commit、系统版本、配置、CI 链接和实测结果请写入共用验收记录。

## 已确认决定后的文字流

`STATE_SNAPSHOT` 中的 confirmed 回执一到就可显示保存成功。随后按同一个 messageId 依次追加零个或多个 `TEXT_MESSAGE_CONTENT.delta`。一片可能含多个字，重连后从已应用的 Thread 游标继续；不要用文字长度推断网络游标。若该消息收到 END，随后 Run 报 `narrative_provider_error` 或 `narrative_mismatch`，保留已核实卡片与已显示的前缀，单独提示说明未能完成。已保存的决定无需重发。使用严格校验器的客户端需同步新版 tool-manifest.schema.json，以接受新增的 product_code；缓存按账号和产品隔离。`aidrobe.ask` 的 2.1.1 manifest 标为 write_irreversible。试穿创建可能因生产 Provider 尚未接入而返回 503，观察进度及取消观察的语义继续沿用原合同。[逐帧失败向量](../../contracts/fixtures/scenarios/verified-stream-error.json)
