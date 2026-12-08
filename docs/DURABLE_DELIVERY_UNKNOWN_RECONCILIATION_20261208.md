# Durable Tool Gateway — delivery_unknown 与安全恢复（2026-12-08）

## 决策

外部操作已经派发、但调用方没有收到可验证结果时，不能把超时解释成失败，也不能立即重放。执行生命周期与外部证据状态分开记录：

- `agent_tool_executions.status='in_flight'` 保留执行仍未结案的生命周期状态。
- `reconciliation_status='delivery_unknown'` 明确表示 Provider 目前无法证明操作已完成或未完成。
- `ToolGateway.invoke()` 对该状态只调用 Provider `query()`；不会直接再次调用 `apply()`。
- `ToolGateway.receipt()` 与 Gateway 返回值将该组合呈现为 `delivery_unknown`，运维 inspector 同时显示 `status=in_flight` 与 `reconciliation=delivery_unknown`。
- `manual_review` 留给不可安全自动恢复的情况，例如非幂等 Provider 在派发窗口结束后仍只返回 absent、输出回执无效，或补偿被确定拒绝。

本次不增加数据库状态枚举，也不新增迁移；复用既有 `status` 与 `reconciliation_status` 两列，避免建立第二套执行账本。

## 恢复规则

| Provider 证据 | 当前派发窗口 | 幂等能力 | 处理 |
|---|---|---|---|
| `applied` + 有效回执 | 任意 | 任意 | `completed / confirmed`，持久化结果引用和摘要 |
| `rejected` | 任意 | 任意 | `failed / provider_rejected`，不重试 |
| `pending` | 未过期 | 任意 | 保持 `in_flight`，不能让早到的查询覆盖正在执行的请求 |
| `absent` | 未过期 | 任意 | 保持原派发状态；空查询不是否定回执 |
| `absent` | 已过期 | 支持 | 若仍有 attempt 预算，回到 `reserved`；重试复用相同 execution/idempotency key |
| `absent` | 已过期 | 不支持或预算耗尽 | `manual_review / provider_absent`，禁止重放 |
| `unknown` | 任意 | 任意 | `in_flight / delivery_unknown`；只继续 query，不重新 apply |
| 无效输出回执 | 任意 | 任意 | `manual_review / invalid_receipt` |

补偿使用相同的未知交付原则：
- 补偿回执未知时记录 `in_flight / compensation_unknown`，外部显示 `delivery_unknown`，恢复时只查询补偿结果。
- 确认补偿成功后进入 `compensated`。
- Provider 明确拒绝补偿（例如计划已被改期、重新激活或已穿着）时进入 `manual_review / compensation_rejected`，不再重复发送补偿。

## 并发与幂等保证

1. Provider request ID 绑定稳定的 `tool_execution_id`，同一业务键跨重试沿用同一身份。
2. `attempt` 是 fencing 条件；较早 attempt 的迟到结果不能覆盖较新 attempt 已确认的结果。
3. `absent` 只有在原始 dispatch timeout 结束后才可作为重试依据。
4. 只有 Provider 明确声明相同 execution ID 的重复提交具有幂等性，才允许在 authoritative absent 后重试。
5. 跨 Run 的相同业务键仍绑定原 effect；后续 Run 只能观察回执，不能驱动原 Provider 操作。
6. 账本结果与 Provider 回执分开核验；不把 `manual_review`、`delivery_unknown` 或 `provider_pending` 伪装成成功。

## 故障注入覆盖

`tests/durable/test_tool_gateway.py` 当前覆盖：

- 初始派发后早到的 absent 查询不能覆盖 live dispatch。
- dispatch intent 已提交、进程在调用 Provider 前退出：恢复先 query；过期后只有幂等 Provider 才可用相同 execution ID 重试。
- Provider 已接受操作但 ACK 丢失：query 找到 applied 回执，直接完成，不重复 apply。
- query 返回 unknown：进入 `delivery_unknown`；后续 query 找到 applied 后完成，Provider apply 次数保持一次。
- 非幂等 Provider 在过期后仍返回 absent：转 `manual_review`，不重放。
- 较早 attempt 的迟到结果不能覆盖新 attempt 的 confirmed 结果。
- 补偿 ACK 丢失：进入 `delivery_unknown`；后续 query 确认 compensated，不重复 undo。
- 计划已变更或已经穿着：补偿被明确拒绝并保持人工审核，不误报为未知交付。

运维 inspector 也加入了 `delivery_unknown`、`compensation_unknown`、`compensation_rejected` 及 Provider 证据状态的 allowlist，避免把新状态降级成 `other`。

## 边界与未完成项

- Aidrobe 的 `aidrobe.ask` 仍是独立的模型调用路径。已补充 Durable execution correlation、Qwen DashScope business correlation、OpenAI per-request client ID 及 Provider request ID 结构化日志；但 Qwen/OpenAI LLM Port 仍没有统一的 provider-side query-by-request-id / retrieve-response 契约。如果模型服务端已接受请求但响应丢失，该路径仍按未知副作用保留为人工审核，不会盲目再次调用。详见 `docs/LLM_PROVIDER_REQUEST_CORRELATION_20261208.md`。不能把 ToolGateway 的 Provider 查询能力错误地套用到普通 LLM 请求上。
- Durable Domain Outbox 的跨数据库投递仍沿用稳定 receipt ID + Inbox 去重 + authoritative source re-read；本轮没有改变其 redrive 规则。
- 本轮没有生产部署、数据库迁移或对现有业务工具增加新权限。

## 本地验证

- `tests/durable/test_tool_gateway.py`：10 passed。
- 全部 `tests/durable`：128 passed，11 skipped（测试环境条件跳过）。
- 定向 recovery / tool gateway / outfit plan / runtime effects / live recovery / ledger 回归：40 passed，4 skipped。
- Ruff：通过。
- Mypy：通过。
- Inspector 回归验证 delivery_unknown 在运维报告中按原值呈现。

下一步应把同一套故障注入扩展到真实 Provider 集成环境，并为可查询的 LLM Provider 评估稳定请求 ID 与结果检索能力；在 Provider 无法提供权威查询时，继续保持不重放原则。
