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

## 2026-12-09 · 原生 ToolCalling 与 CI 更新

本节更新优先于上文 2026-12-08 的“下一步验收”计划。后续代码已推送到 PR #236：

- `bde2792`：新增共享 `tool_loop.py`，Qwen 与 OpenAI 共用轮次限制、工具执行、预算、验证与最终 JSON 校验；Qwen adapter 委托共享循环。
- `bde2792`：新增 `ResponsesRoundCodec`，将内部工具回合映射为 Responses API 的 `function_call` / `function_call_output`，通过 `previous_response_id` 续接同一 Ask turn；关闭并行工具调用，校验 call ID 唯一、pending call 完整回传及 `store=true`。
- `bde2792`：新增 Responses 原生工具循环测试，覆盖多轮 brief/search/verify、重复 call ID、未提供工具、JSON repair 与未存储响应拒绝。
- `bde2792`：Durable Recovery 不再把存在 `tool_round` 记录的 provider chain 当作单次 Ask 文本恢复，避免只恢复最终文字却重放或遗漏此前的本地设计副作用。
- `0e76c65`：新增 opt-in 真实 Provider 验收测试：
  - `test_live_openai_plain_chinese_recovers_actual_stored_response`：在 provider 已返回 stored response、但本地丢失确认的场景下，强制实际 GET 原始 response ID 并恢复同一 Run。
  - `test_live_designer_provider_comparison[qwen/openai]`：使用同样的合成衣橱和两轮设计约束，对照两种 Provider 的完整穿搭引用、revision、工具调用轮次、Token 与耗时。
- 默认 pytest 只会 skip 真实付费 Provider 测试；必须显式设置 `AIDROBE_LIVE_PROVIDER_ACCEPTANCE=1`，并显式注入 `OPENAI_API_KEY` / `QWEN_API_KEY`。测试不读取项目 `.env` 作为密钥回退来源。

### GitHub CI

PR #236 最新提交 `0e76c65`：

| 检查 | 结果 |
| --- | --- |
| PostgreSQL / Testcontainers | 通过，2,562 passed / 14 skipped |
| Ruff / Mypy | 通过 |
| Durable Recovery | 通过 |
| Alembic round-trip | 通过 |
| OpenAPI contract | 通过 |
| Import pipeline | 通过 |
| Recommendation eval | 通过 |

PR #49 最新提交 `f2886bb` 的 iOS CI 也已通过；本地 AidrobeKit 149/149、App-hosted tests 24/24，真实 Qwen Designer Session UI 1/1 通过。

### 2026-12-09 状态更正

本节原先记录的“等待 OpenAI 凭据”已由下方 2026-12-09 实际验收完成并取代。OpenAI 已完成真实 ToolCalling、stored-response crash recovery、Qwen 对照和 iOS App 端到端验收；临时凭据与 runner 已清理，隔离服务已恢复 Qwen。

## 2026-12-09 · OpenAI live crash recovery、ToolCalling 与 Qwen 对照（真实 Provider）

**结论：** 三项 opt-in live acceptance 全部 PASS；随后 iOS App 通过真实 OpenAI 隔离 API / Worker 再完成一轮 UI 验收。

### 安全注入与隔离

- OpenAI Key 由用户提供的 RTF 文件提取到 mode `0600` 临时文件；没有打印密钥、写入仓库或复制主项目 `.env`。
- 仅 `aidrobe-durable-v21-api` 与 `aidrobe-durable-v21-durable-worker` 使用 OpenAI overlay。
- API/Worker 均为 `LLM_PROVIDER=openai`、`OPENAI_LLM_MODEL=gpt-5.2`、`ENABLE_ASK_TOOLS=true`。
- OpenAI API authentication：HTTP 200；configured model 可用。
- DB 仍为 `aidrobe_durable_v21`，role `durable_dev`，migration `0069_provider_request_ledger`；未连接主项目数据库或生产环境。
- Live acceptance 在临时 test-runner 容器中运行，testcontainers 创建独立 disposable Postgres。没有把真实 Provider 测试指向隔离开发 DB 或生产库。
- 结束后隔离 API/Worker 已恢复 Qwen，OpenAI Key 临时文件、OpenAI overlay、live-test overlay、runner 容器和 runner image 均已清理。当前 API health 正常，`OPENAI_API_KEY_PRESENT=false`，`QWEN_API_KEY_PRESENT=true`。

### 三项真实 Provider 测试

容器内命令：`uv run pytest -q -s tests/durable/test_live_provider_acceptance.py`

结果：**3 passed in 54.38s**，容器 exit code 0。

| 场景 | 结果 | 关键证据 |
|---|---|---|
| OpenAI 普通中文 Durable Ask + lost-ack recovery | PASS | 一次 generation，stored response 实际 GET 恢复，1,183 tokens，1,388 ms |
| Qwen Designer 两轮对照 | PASS | 两轮完整三件衣物引用、锁定上衣保留、revision 1→3 |
| OpenAI Designer 两轮对照 | PASS | 两轮完整三件衣物引用、锁定上衣保留、revision 1→3 |

#### OpenAI Stored Response 崩溃恢复

测试在 OpenAI 返回并写入 stored response 后，主动丢失本地确认，再由 Durable decide retry 走真实 `OpenAiLlm.retrieve_response`：

- response model：`gpt-5.2-2025-12-11`
- generation requests：1（没有重新生成）
- tokens：1,183
- exact response ID：同一条 ledger receipt
- recovery GET：成功，1,388 ms
- ledger：从 `response_received` 变为 `consumed`，`retrieved_at` 写入
- 同一 Run 最终 `completed / committed`

#### 相同合成衣橱与提示下的双模型对照

| Provider / Turn | Duration | Provider requests | Input tokens | Output tokens | Total tokens | Verified |
|---|---:|---:|---:|---:|---:|---|
| Qwen 3.8 Flash · 1 | 4,793 ms | 3 | 8,911 | 343 | 9,254 | PASS |
| Qwen 3.8 Flash · 2 | 6,628 ms | 4 | 12,242 | 500 | 12,742 | PASS |
| OpenAI GPT-5.2 · 1 | 13,919 ms | 4 | 10,974 | 409 | 11,383 | PASS |
| OpenAI GPT-5.2 · 2 | 13,459 ms | 3 | 9,156 | 381 | 9,537 | PASS |

两轮合计：

- Qwen：7 requests，21,153 input + 843 output = 21,996 tokens，平均 5.71 s / turn。
- OpenAI：7 requests，20,130 input + 790 output = 20,920 tokens，平均 13.69 s / turn。
- 两种 Provider 都在两个 turn 中验证出完全相同的 3 个合成衣物 ID，锁定上衣不变，最终 `needs_outfit_update=false`，revision 1→3。

### 价格估算（非账单实收）

按本次 provider usage 与官方当前公开标准价估算，不计缓存折扣、促销、税费或其他费用：

- OpenAI GPT-5.2：Input $1.75 / 1M，Output $14 / 1M。
- Qwen3.8-Flash：US Virginia 的 Global scope Input $0.113 / 1M、Output $0.382 / 1M；US scope Input $0.15 / 1M、Output $0.47 / 1M。

| 两轮设计任务估算 | 成本 |
|---|---:|
| OpenAI GPT-5.2 | $0.0463 |
| Qwen3.8-Flash · Global rate | $0.00271 |
| Qwen3.8-Flash · US rate | $0.00357 |

按 Qwen US / Global 两种定价口径，OpenAI 本次成本约为 Qwen 的 **13.0–17.1 倍**。真实 Qwen 账单应以实际 DashScope deployment scope 与缓存命中为准。OpenAI 平均耗时约为 Qwen 的 **2.40 倍**；两者 token 数相近，Qwen 的成本和速度优势在本次样本中明显。

官方价格来源：
- OpenAI GPT-5.2：<https://developers.openai.com/api/docs/models/gpt-5.2>
- Alibaba Cloud Qwen3.8-Flash（含 US Virginia Global / US 价格）：<https://www.alibabacloud.com/help/en/model-studio/qwen3-8-flash>

### iOS OpenAI 联合验收

在隔离 API / Worker 切到 OpenAI 时，从 iPhone 17 Simulator 实际启动 iOS App，执行：

`RealDataSimulatorUITests.testNDurableDesignerSessionContinuityAcrossRuns`

- xcresult：`.build/ios-designer-openai-20261209.xcresult`
- 结果：1/1 Success，0 issue，97.05 s
- Ask Conversation：`9d9f3867-8c3a-4f20-a81c-01b92f0ebff7`
- Durable Thread：`B1D9E811-EE24-4F4E-8E23-655FAA374131`
- revision：1 → 2 → 3
- Run 1：`A6B95D2A-2CB5-4E27-9A4D-C85811FD9632`，completed / committed，3 provider rounds，11,503 tokens
- Run 2：`87E8D957-1984-4E90-9BFA-8120BFAA8222`，completed / committed，3 provider rounds，12,341 tokens
- Conversation 6 messages；3 个 assistant message 均有 3 个 verified item refs。

这证明 OpenAI 不仅能通过底层 ToolCalling 与 recovery 测试，也能经由真实 iOS → API → Durable Worker 完成 Designer Session 连续交互。

### 最终环境状态

OpenAI 真实验收已完成；隔离环境已恢复 Qwen，不会因本次验收自动切换任何生产或主项目模型。PR #236 仍保持 Draft；真实 Provider 测试由本地隔离 runner 执行，不会在普通 CI 中调用付费模型。
