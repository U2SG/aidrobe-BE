# RN Web 与 SwiftUI 契约矩阵

AGY 负责客户端组件绑定与设备验收。已只读核对 RN checkout `f2e2a33` 和 iOS checkout `cd42fe0` 的 Ask 页面及衣物组件。下表给出接线位置和验收输入。设备上的持久化、真实响应和界面行为仍需 AGY 验证。

| 行为 | React Native / Expo / RN Web | Swift 6 / SwiftUI | 共同的验收观察 |
| --- | --- | --- | --- |
| 进入已有 Thread | 在 ThreadSession 中创建一个 fetch 流，页面聚焦时恢复，切页时中止 | Thread Actor 用 URLSession 启动 ThreadSubscription，切回前台刷新鉴权 | 一个活跃 Thread 一个订阅，POST Run 复用；D-26 |
| 新 Thread | 使用返回的 thread_id，同时 POST 和启动 GET | 同一 Actor 安排两项操作 | 即使首个事件早到，GET 从已应用 cursor 补齐；D-27 |
| 解码 | 增量 UTF-8 或二进制解析；流保留非标准 durable 行 | URLSession 字节流、SwiftProtobuf、4 字节大端长度 | 依据 Content-Type 选择 parser，保留 64 位正序号；wire/expected.json |
| 游标与离线 | BigInt / 十进制文本，IndexedDB 或设备事务存储 | Int64，事务化持久化快照与游标；Actor 串行 | 先去重与补洞、再提交 reducer+投影+cursor；离线不取消 Run |
| Snapshot Resync | 从 410 错误取 snapshot_url，安装投影、消息与未完 Run 状态 | 重认证后原子替换本地 store，再从 through_seq_id 续订 | 禁止使用过期的本地草稿充当权威状态或从服务器最高水位跳过尾部 |
| 进度 / Subagent | 进度条订阅 runId + messageId，树按 subagentRunId | 同语义映射到原生进度与详情视图，UI 发布于 MainActor | interleaved-runs.json；阶段立即可见、同阶段仅更新最新进度；D-24 |
| 推荐衣物 | `src/screens/discover/AskAidrobeScreen.tsx` 已用 `ItemRefsRow(snapshots, ids)`。把 `aidrobe.item_ids` 交给 `src/components/wardrobe/ItemRefsRow.tsx`，由它调用 ItemRefCard | `App/Sources/Features/Ask/AskModel.swift` 的 `garments(ids:snapshots:)` 组装 AskGarment。AskView.swift 以 AskEntryView、GarmentImage 显示，搭配详情复用 StylingCard / OutfitBoard | 服务端投影提供归属校验后的 ID，维持现有详情鉴权和签名图时效。iOS 的 AskProgressRail 标记问答导航，Worker Activity 应根据事件独立呈现 |
| 领域提交 | 按 domain_commit.id/status 呈现草稿同步中、已保存、核对中、失败 | 相同四态文案和操作限制，可用不同布局 | 等待新事件更新状态，失败和等待中均无自动重复写入；D-29、D-30 |
| 服务端发起的跨库同步 | 订阅收到 RUN_STARTED 时创建 Run 条目，消费同一 Thread 上的后续快照 | Actor 按收到的 run_id 创建状态，快照更新该提交的保存状态 | domain-sync-run.json；验证无本机 POST 时，confirmed 后的成功终态与 failed 后的 domain_commit_failed 都能到达 |
| Frontend Tool | 仅在成功终态列出 pendingToolCallIds 时分派注册动作 | 同意后经白名单原生动作路由；维护跨前后台回执记录 | frontend-tool.json；同一调用一次 UI 动作，后续 Run 携带 toolCallId 与 JSON 文本结果。收到 durable.frontend_tool.resolved 后清理原 Run 的待办 |
| Interrupt | 用服务端 responseSchema 呈现受支持字段，多设备冲突时重新同步 | 原生 sheet 展示同一 reason，过期或已处理时收起 | interrupt-resume.json；每次新 Run 完整回答上一 Run 的全部中断 |
| 取消 / 后台 | 显式 cancel 才请求服务器取消；断网展示重连中 | 切到后台保存 cursor，恢复前台后追赶；推送仅提醒 | 只有 RUN_FINISHED / RUN_ERROR 可以确定终态 |
| 原生呈现与权限 | 校验 Patch 后事务更新 store，不执行事件内的脚本或任意工具名 | 同样限制 patch 路径、设备权限和媒体来源 | 权威写入及数据可见性由后端裁决，页面局部动画保存在本地 |

## AGY 自查与回传

- 核实目标 RN Web、Expo 和 SwiftUI 的实际版本、二进制 / UTF-8 分块能力，以及 RN Web 认证头的注入方式。浏览器原生 EventSource 不暴露 durable 扩展行。
- 检查衣物卡是否只接受本地模型。需要桥接时由客户端根据服务器实体 ID 读取已有详情并转换。
- 每个已应用游标绑定账号、产品、Thread 及其 generation。验证注销、切账号、同名 Thread 删除重建、设备撤销和后台被杀。旧世代发送与取消应收到 410，先重新安装快照。
- 对 [四种传输向量](../../contracts/fixtures/wire/README.md) 和 [业务场景](../../contracts/fixtures/scenarios/README.md) 输出每帧应用游标及期望位置的投影。记录客户端 commit、平台、系统版本、真实 API 环境和覆盖的 D 编号。平台 CI 的字节解码向量与客户端页面验收分别记录。

| 本轮追加行为 | RN / Expo / RN Web 与 SwiftUI 共同断言 |
|---|---|
| Track B 中途失败 | 对照 verified-stream-error.json，从第 7 帧断开后重连，两端保留“已保存”的已显示前缀、清空 openMessages，Run 变为 failed，原 domain_commit 仍为 confirmed，不再 POST 写请求。 |
| 多层子调用 | 按 SUBAGENT_STARTED.parentSubagentRunId 组装树；终态按 subagentRunId 定位同一节点，支持并行兄弟先后独立结束。 |
