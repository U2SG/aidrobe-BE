# OpenAI Responses API × Durable Provider Retrieval 验收

**日期：** 2026-12-08（北京时间）
**结论：** 部分 PASS；已验证一条真实 Durable Ask 的 stored response 与精确只读 retrieval，同时发现并修正了一个本地 JSON-mode 请求缺陷（修正尚未进入运行镜像）。

## 隔离边界

- Compose project：`aidrobe-durable-v21`
- API：`127.0.0.1:18081`（仅 loopback）
- PostgreSQL：`aidrobe_durable_v21`，role `durable_dev`
- migration：`0069_provider_request_ledger`
- 容器、network、volume 均保持 `aidrobe-durable-v21` 前缀；没有连接主项目数据库或生产环境
- 只从主项目 `.env` 读取 `OPENAI_API_KEY`，写入 mode 0600 的临时 env 文件；没有复制主项目 DATABASE_URL、JWT 或 storage credentials
- OpenAI 验收期间只切换隔离 API / durable-worker；完成后已恢复 Qwen 配置，并删除临时 env / Compose overlay
- 当前隔离环境已恢复：`LLM_PROVIDER=qwen`；API health 正常

OpenAI 适配器目前实现普通 `LlmPort.ask`，不是 `ToolCallingLlm`。因此本次把 `ENABLE_ASK_TOOLS=false`，只验证不依赖工具调用的 Durable Ask、provider request ledger 与 stored-response retrieval；不把本次结果外推为 OpenAI Designer Session / 工具调用验收。

## 实际运行结果

使用 disposable dev principal，在同一个隔离 Durable Thread 上提交了两个不同 Run：

| Run | 结果 | 说明 |
|---|---|---|
| `openai-live-smoke-20261208-2245` | FAILED / effect_unknown | 正常中文问题触发 OpenAI JSON-mode 400；没有 response_id，未重试该 Run |
| `openai-live-smoke-20261208-2245-json` | PASS / committed | 输入显式包含 JSON 指令，Responses API 返回 stored response，Durable Run 完成 |

第二个 Run 的 `agent_provider_requests` 记录：

| 字段 | 实际值 |
|---|---|
| provider / operation | `openai / ask` |
| configured model | `gpt-5.2` |
| response model | `gpt-5.2-2025-12-11` |
| status | `consumed` |
| HTTP status | `200` |
| stored | `true` |
| tokens | `1115` |
| response ID | `resp_…e28a`（完整 ID 保留在隔离 DB ledger） |
| Durable effect | `completed / confirmed` |

### 精确 response retrieval

从隔离 API 容器调用现有 `OpenAiLlm.retrieve_response(response_id, expected_model=...)`，传入 ledger 中第二个 Run 的确切 response ID 与 response model。

结果：

- PASS：返回同一 response identity
- provider response status 为 `completed`
- `store=true`
- response model 与 ledger 完全一致
- output 非空
- retrieval tokens：1115
- retrieval 前后 `agent_provider_requests` 行数仍为 2；没有创建新的 provider generation / request

本次手工 retrieval 是对 adapter 的只读核验，不是模拟 Temporal crash recovery；因此 ledger 的 `retrieved_at` 保持为空、request status 仍为 `consumed`。实际 recovery 状态迁移由已有 deterministic tests 覆盖。

## 首轮失败的根因

第一次真实 Durable Ask 的 provider ledger 为：

- `status=failed`
- `error_type=HTTPStatusError`
- `stored=false`
- 无 `response_id`
- Run 被安全地标记为 `effect_unknown / manual_review`，没有重放同一 Run

独立 provider diagnostic 确认 HTTP 400：

`invalid_request_error`，`param=input`。OpenAI Responses API 的 `text.format.type=json_object` 要求 **input 消息本身包含字面词 “json”**；仅把结构化输出约束放在 instructions 中不满足该校验。

第二个 Run 的用户输入显式包含 JSON 指令后，provider 请求成功。这证明 stored response 与 retrieval 链路可用，但也暴露出当前适配器在普通中文问题上的真实集成缺陷。

## 已准备的本地修正

本地 backend worktree 已修改：

- `app/infrastructure/llm/openai_llm.py`：`json_mode=True` 且用户问题未包含 `json` 时，在 input 前加一条简短的 JSON 格式指令；保留 `store=true` 和原问题内容。
- `tests/unit/test_llm_provider_correlation.py`：扩展 `test_openai_ask_explicitly_requests_stored_response`，断言 JSON mode 的实际 input 包含 `json`。

**该修正尚未进入当前运行容器，也尚未通过 CI。** Backend `AGENTS.md` 要求 pytest / Ruff / Mypy / builds 由 GitHub CI 执行，本轮没有在本机绕过该规则运行 backend 测试或构建。

## 下一步验收

1. 将 JSON-mode 修正纳入 PR #236 并由 GitHub CI 验证。
2. 在隔离环境部署 CI 通过的版本，再用不含 “json” 的普通中文问题重跑 Durable Ask。
3. 确认该请求直接成功，`stored=true`、`response_id`、`response_model` 与 token usage 写入 ledger。
4. 对该请求的确切 response ID 执行 recovery-path 验收；如需 crash injection，只使用已有隔离测试机制，不添加生产 failure-injection 开关。
5. 再决定 OpenAI 是否具备接管完整 Designer Session / tool-calling 工作流的能力；当前适配器尚未实现 `ToolCallingLlm`。

没有 push、merge、deploy 到生产，也没有删除测试 ledger 证据。
