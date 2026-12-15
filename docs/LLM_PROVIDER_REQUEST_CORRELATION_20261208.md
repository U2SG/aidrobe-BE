# Durable Ask：LLM Provider 请求关联与诊断（2026-12-08）

## 目标

为一次 Durable Ask 建立跨决策模型调用、工具循环多轮请求和实时叙述流的关联链。关联只使用不含用户内容的 UUID，不改变 Prompt、Response 或模型业务语义。

## 标识分层

- **Durable execution ID**：来自 `agent_tool_executions.tool_execution_id`，一次 Ask 全程稳定。
- **Provider client request ID**：仅在 OpenAI 请求中生成，每个 HTTP 请求独立 UUID。
- **Provider request ID**：Provider 响应头或响应体返回的请求定位 ID。
- **OpenAI response ID**：Responses API 响应体中的 `id`，与 HTTP request ID 分开记录。

同一个 Durable execution 可以触发多轮 Qwen Chat 调用，以及之后的叙述流调用；应用日志按 execution ID 聚合，每个 Provider request ID 仍独立记录。

## Provider 适配

### Qwen / DashScope Chat

- 仅当 Qwen Base URL 指向 DashScope Chat 兼容域名时，才发送 `X-DashScope-Custom-Data: <execution_id>`。
- 同一个 execution ID 在工具调用的多轮 Chat 请求中保持一致。
- 每轮分别记录响应头 `x-request-id`；响应头缺失时回退记录 Chat 响应体 `id`。
- 自定义业务标识用于 DashScope 审计日志关联，不是 Provider Request ID，也不是可直接查询的 idempotency key。

DashScope 官方文档说明：自定义业务标识写入审计日志 `extras.custom_data`，支持 OpenAI 兼容 Chat（含流式），不支持 OpenAI 兼容 Responses；业务标识本身不能作为日志筛选条件，定位时应优先使用 Request ID。详见 [模型日志与自定义业务标识](https://help.aliyun.com/zh/model-studio/model-log)。

### OpenAI Responses API

- 每次 HTTP 请求生成唯一 `X-Client-Request-Id`，不复用 Durable execution ID 充当 per-request ID。
- 成功响应记录 `x-request-id` 与响应体 `id`。
- 超时或连接异常时，即使没有收到响应头，也记录已生成的 `X-Client-Request-Id`，便于支持排查。

OpenAI 官方故障排查文档建议联系支持时提供 `x-request-id` 或 `X-Client-Request-Id`（若可用），并附上端点、模型和带时区的时间范围。详见 [Troubleshooting API Errors and Latency](https://help.openai.com/en/articles/1000499-troubleshooting-api-errors-and-latency)。

## 覆盖范围

1. `AidrobePlugin.decide()` 在调用 `answer_question()` 时，将 Durable execution ID 放入异步 ContextVar；不会把关联 ID 写入 Prompt 或请求体。
2. Qwen `ask()`、`ask_with_tools()` 每轮请求、`polish_reason()` 都使用同一 execution correlation，并记录各自 Provider request ID。
3. OpenAI `ask()` 与 `polish_reason()` 使用各自唯一的 client request ID，并记录响应 request ID / response ID。
4. OpenAI 与 Qwen 的实时流式请求同样携带 Provider 认可的关联头；流开始、HTTP 错误、流中断和意外 EOF 均记录不含用户内容的诊断字段。
5. Durable `RuntimeActivities._publish_narrative()` 从 Ask 的原始工具执行记录取回 execution ID，使决策阶段与后续实时叙述流共享同一条关联链。
6. ContextVar 按异步任务隔离，并在嵌套上下文退出后恢复；并发用户请求不会互相覆盖。

## 日志字段与隐私

结构化日志仅记录：Provider、模型、阶段/轮次、Durable execution ID、client request ID、Provider request ID、response ID、HTTP 状态、耗时、Token 用量和错误类型。

不记录 Prompt、用户问题、衣橱数据、工具参数、模型输出、API Key 或其他凭据。DashScope `X-DashScope-Custom-Data` 仅传递 UUID，避免将个人信息或业务敏感值写入 Provider 审计日志。

## 恢复边界与实现状态（2026-12-08）

用户已确认 OpenAI Durable Ask 显式保留 `store=true`，用于已知 Response ID 的恢复。OpenAI Responses API 提供 `GET /v1/responses/{response_id}` 取回原响应；`X-Client-Request-Id` 与 `response_id` 是不同标识。详见 [OpenAI Retrieve a model response](https://developers.openai.com/api/reference/resources/responses/methods/retrieve)。

### Provider Request Ledger

新增 `agent_provider_requests`（迁移 `0069_provider_request_ledger`），按租户 RLS 隔离，并关联 Run 与 `tool_execution_id`。Durable Ask 决策上下文中纳入记录的每次模型 HTTP attempt 单独记录（当前覆盖 OpenAI Ask 与 Qwen Ask / tool rounds）；实时叙述流继续使用 `store=false`，只保留关联诊断日志，不进入可恢复响应账本：

- Provider、请求模型、Provider 响应返回的实际模型 ID、操作阶段；
- request attempt UUID、client request ID、Provider request ID；
- Response ID、`stored`、HTTP 状态、Token 用量；
- `dispatching / response_received / failed / retrieved / consumed / unavailable` 状态及时间。

Ledger 使用独立短事务写入，不与 Ask 领域事务共用提交边界。因此模型响应已返回、后续领域事务回滚时，Response ID 仍可用于恢复。Ledger 不保存 Prompt、用户问题、工具参数或模型输出正文。

### OpenAI Ask 恢复

- `OpenAiLlm.ask()` 显式发送 `store=true`；实时叙述流继续使用 `store=false`，两者不混用。
- 成功响应后，持久化 Response ID、Provider Request ID、模型与 Token 用量。
- Activity 重试发现原 Tool Execution 仍为 `in_flight` 时，只查询已持久化的原始响应，不重新生成模型答案。
- 新增应用层 `LlmResponseRetrievalPort`。Runtime 按账本记录的原 Provider 选择检索能力，不根据当前正在使用的生成 Provider 重新解释旧 Response ID。
- 当前 OpenAI Adapter 通过 GET 取回原响应，并校验 Response ID、completed 状态、`store=true`、Provider 初次响应返回的实际模型 ID 和非空文本。请求模型别名与响应实际模型 ID 分开存储，避免把别名错误地当成快照 ID。
- 取回文本进入一次性本地 LLM Adapter，再运行原有 Aidrobe Ask 领域逻辑、衣物归属检查、结构化结果校验、Revision 检查和领域提交。恢复不绕过领域验证，也不再次调用模型。
- `retrieved` 在 GET 成功后独立持久化；若进程在取回后、领域提交前再次崩溃，下一次恢复可再次 GET 同一个 Response ID。只有领域提交成功后才将 Provider 请求标记为 `consumed`。

### 未知结果与 Provider 差异

- 请求已派发，但没有收到可持久化的 Response ID；
- Provider 响应未存储、已过期、无法访问或状态不完整；
- 取回内容无法通过原始模型、响应身份或领域验证；
- 当前 Provider 没有实现只读 Response Retrieval 能力。

以上情况继续保持 `effect_unknown / manual_review`，**不自动发起第二次模型请求**。

Qwen DashScope Chat 暂无等价的原始响应取回能力。其 Ask 与工具循环请求仍记录 Provider Request ID 和模型信息；无法安全恢复时保持未知状态。未来其他 Provider 只需实现同一 Retrieval Port 并注册，不需要重写 Durable Run、领域校验或提交协议。

## 测试覆盖

- `tests/unit/test_provider_request_context.py`：DashScope 域名限制、OpenAI per-request ID、嵌套上下文恢复和并发隔离。
- `tests/unit/test_llm_provider_correlation.py`：显式 `store=true`、Retrieve GET、Response ID / completed / store / model 身份校验、瞬时 HTTP 错误分类，以及 403 / 404 不可用分类。
- `tests/durable/test_provider_request_recovery.py`：PostgreSQL 故障注入，覆盖模型响应已落账但领域事务崩溃、取回后再次崩溃、重复 GET 同一 Response ID、实际响应模型快照 ID 与请求别名不同、真实 AidrobePlugin 领域校验、Qwen 在派发后未收到响应回执或已收到不可检索响应时均保持 unknown 且不重放、OpenAI 响应 404 后转入 manual_review 且绝不重新生成、并发重复 Activity 等待原执行完成，以及账户删除级联清理；断言 Provider 生成调用始终只有一次。
- `tests/durable/test_designer_session_continuity.py`：两个连续 Durable Run 使用同一 Thread / Ask Conversation，按 revision 1 → 2 → 3 继续 Designer Session；第二轮只追加雨天约束，验证原三件衣物引用不变、每轮均先更新 Brief 再搜索并验证完整 Outfit、只生成一个 Conversation 和两条 Ask Session，两个 Domain Commit 均 confirmed。
- `tests/durable/test_provider_stream.py`：OpenAI 与 Qwen 流式请求关联头及 Durable narrative stream 关联。
- 运维 inspector 增加 Provider request 记录，只展示 Provider / model / request IDs / Response ID / 状态 / Token 与时间，不展示 Prompt 或模型正文。
- Ledger 与日志均不包含 Prompt、工具参数或模型输出正文。

## 本地验证（本轮）

- Provider correlation、request context、OpenAI Retrieve 与 Durable response recovery：15 passed。
- 全部 Durable 测试：132 passed，11 skipped（分两组完整执行）。
- 旧 Ask API、最近对话上下文、引用撤销及 Ask Tool 事务兼容回归：57 passed。
- Ruff：通过。
- Mypy：通过。
- `git diff --check`：通过。
- Alembic 唯一 head：`0069_provider_request_ledger`。

## 真实 Qwen Durable Run 验收（2026-12-08）

在本机隔离环境（数据库 `aidrobe_durable_v21`、Qwen `qwen3.8-flash`、QWeather）完成两次相同衣橱与相同问题的配对验证。隔离环境使用 `APP_ENV=dev` 与 `LLM_ASK_UNLIMITED_DEV=true`；仅绕过开发 Ask 的每日 admission cap，Token 仍落账，其他额度桶及 test/prod 不受影响。

问题：`请只从我的衣橱里推荐一件适合日常通勤的上衣，简要说明理由，不要搭配整套。`

| 指标 | 工具范围修复前 | 修复后 |
|---|---:|---:|
| Run | `real-qwen-run-20261208-539e85e7` | `real-qwen-scope-run-20261208-b618f1df` |
| Provider 请求轮数 | 3 | 3 |
| Provider tokens | 10,103 | 7,371 |
| 工具定义 | 含 `validate_outfit` | 仅天气 / 衣橱读取 |
| 最终 Run | committed | committed |
| 领域效果 | completed / confirmed | completed / confirmed |

修复前的三轮均向模型提供了 `validate_outfit`。修复后实际日志确认三轮都没有暴露该工具；天气工具在成功读取后从下一轮定义中移除。最终 Ask 保存了一条经服务端校验的衣物引用。该配对样本观察到 Token 减少约 **27.0%**，请求轮数仍为 3；这是一组同 fixture 实测，不代表长期平均。

工具范围修复来自一个真实漏判：旧中文单件规则识别了“只推荐一件”，却未识别“只从我的衣橱里推荐一件”。已扩展确定性规则并加入回归测试，模糊、混合及设计会话仍保留完整 outfit 验证能力。

修复后从 Durable SSE 事件接收侧测得：

| 事件里程碑 | 修复前 | 修复后 |
|---|---:|---:|
| 首个 Activity | 510 ms | 369 ms |
| 首个结构化状态 | 5,528 ms | 4,575 ms |
| 首字 | 6,498 ms | 5,303 ms |
| Run terminal | 6,608 ms | 5,412 ms |

这些是本机客户端接收服务端事件的耗时，不等于 iOS 原生组件完成绘制的耗时。仍需在 iOS Simulator / 真机验收中单独测量组件呈现时间。

Qwen 的三轮请求均进入 Provider Ledger，成功 Run 后状态为 `consumed`，`stored=false` 且无 Response ID，符合当前 Qwen Chat 不支持原始响应 Retrieve 的能力边界。OpenAI 的真实账号 Retrieve 尚未在本隔离环境执行；当前隔离 Provider 配置没有 `OPENAI_API_KEY`，因此本阶段不伪造真实账号验收，继续由 adapter mock 与 Durable 故障注入覆盖。

**OpenAI 响应保留边界：** 根据 [OpenAI Data Controls](https://developers.openai.com/api/docs/guides/your-data)，Responses API 在标准配置下，`store=true` 的 application state 保留至少 30 天；组织级 Zero Data Retention 会强制把 `store` 当作 `false`，即使请求显式发送 `true`。因此不在本地根据创建时间硬编码一个“可取回截止时间”，而以首次响应的 `store` 字段和后续 Retrieve 的真实结果为准。Retrieve 返回 403 / 404 时按不可用处理，Run 进入 `effect_unknown / manual_review`，不重新生成；429 / 5xx 与网络超时仍可对同一 Response ID 安全重试 GET。对应的 adapter 与 Durable 故障路径已补充回归测试。

- 本轮单件识别、工具循环、天气与 Ask API 回归：129 passed。
- Ruff、Mypy、`git diff --check`：通过。

## 真实 iOS UI 实时流验收（2026-12-08）

在同一隔离数据库和 Qwen / QWeather 环境中，临时只对本地 API 与 Durable Worker 启用 `DURABLE_CANONICAL_ANSWER_STREAM_ENABLED=true`，验证真实 post-commit canonical answer stream。验收后已撤销临时 Compose override，默认 writer flag 恢复关闭；reader capability 保留。

- Simulator：iPhone 17 / iOS 27.2。
- XCTest：`RealDataSimulatorUITests.testLDurableCanonicalLiveStreamAndStructuredHydration`，1 passed。
- 题目使用新规则覆盖的自然表达“请只从我的衣橱里推荐一件……”，真实 Qwen Run 为 `B358D130-F448-4E1A-A6C4-98836C300567`，最终 `committed`。
- Provider：2 轮 / 4,363 tokens；Ledger 两条记录均 `consumed`。模型只获得 `get_weather`、`search_wardrobe` 两个只读工具，没有 `validate_outfit`；最终仅保存一条经验证的衣物引用。
- XCTest 成功捕获 `L02-live-message-before-structured-hydration`，证明正文流先于结构化 Ask Conversation hydration 到达界面；最终天气和衣物组件均通过断言。

**iOS AskTiming（从提交时的同一个 ContinuousClock 起算）**

| Milestone | 实测 |
|---|---:|
| 首个 Activity | 612 ms |
| 首个结构化组件 | 4,282 ms |
| 首字（canonical stream） | 4,549 ms |
| Run terminal | 4,775 ms |
| canonical hydration | 4,986 ms |
| canonical components presented | 5,001 ms |

首个结构化组件比首字早 267 ms；terminal 后 211 ms 完成 canonical hydration，再过 15 ms 完成 canonical components presented。没有使用固定等待来制造正文可见窗口。这里的“首字”是 iOS 实际观察到的首个归属当前 Run 的正文增量，不是 Provider TTFT 或首个像素。

Result Bundle 留存在 iOS 本机工作树：`aidrobe-ios-durable-agent/.build/ios-p1-scope-fix-live-stream-20261208.xcresult`。本次只使用临时 scheme / test plan，没有修改或提交 iOS 工作树中的既有代码与验收材料。

## 下一阶段

继续验证 OpenAI 真实账号下的 `store=true`、Response Retrieve 和保留期边界；Qwen 不支持原始响应检索的路径继续保持不重放。iOS 端本次已测得真实首 Activity、首字和结构化组件呈现时间，后续扩大到普通多轮与 Designer Session 场景。

MCP、Web 和第二个产品接入仍不在本阶段范围内。
