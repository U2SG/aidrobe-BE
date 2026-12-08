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

## 恢复边界

这轮交付的是**请求关联与故障诊断**，不是 Provider 结果查询或自动重放：

- OpenAI `X-Client-Request-Id` 是支持排障标识，不代表 API 提供按该 ID 取回原响应的接口。
- DashScope `X-DashScope-Custom-Data` 是审计日志中的业务关联字段，不是请求检索键或幂等键；DashScope 文档也明确它不能直接用于筛选。
- Qwen 与 OpenAI 当前适配器没有统一的 query-by-request-id / retrieve-original-response 能力。
- 如果 Provider 已接受模型请求但响应丢失，Durable 状态仍按未知副作用处理，不自动再次发起模型调用。拿到 Provider Request ID 后，运维人员可以用它到对应 Provider 日志中核对；若没有返回 ID，则只能结合 client/business correlation、时间范围、模型和状态人工调查。

因此，前一阶段的 `delivery_unknown` / `manual_review` 不会因为新增关联头而被错误地改成 `completed`，也不会因相关日志存在而自动重放。

## 测试覆盖

- `tests/unit/test_provider_request_context.py`：覆盖 DashScope 域名限制、OpenAI per-request ID 唯一性、嵌套上下文恢复和并发隔离。
- `tests/unit/test_llm_provider_correlation.py`：覆盖 Qwen 多轮工具请求共用 business correlation、逐轮 Provider request ID 记录，以及 OpenAI client request ID / request ID / response ID 的区分。
- `tests/durable/test_provider_stream.py`：覆盖 OpenAI 与 Qwen 流式请求的关联头，并验证 Durable narrative stream 使用原 Ask execution ID。
- 所有日志字段均不包含请求正文或模型响应内容。

## 本地验证

- Provider correlation、Qwen 工具循环、OpenAI 请求、超时诊断、Durable streaming 与相关恢复测试：100 passed，4 skipped。
- 全部 `tests/durable`：128 passed，11 skipped。
- Ruff：通过。
- Mypy：通过。

## 下一步

若要从人工诊断升级为自动恢复，需要分别验证 Provider 是否提供权威的请求状态查询或原响应取回能力，并为每个 Provider 定义可验证的终态证据、保留期限和幂等边界。在此之前继续保持未知结果不重放。
