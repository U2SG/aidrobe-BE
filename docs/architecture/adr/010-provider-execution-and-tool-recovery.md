# ADR 010 · Provider 调用、节点恢复与可逆效果

本轮采用以下执行边界。

| 边界 | 决策 | 故障后读取的事实 |
|---|---|---|
| Ask 决策 | 继续用领域事务和旧 Ask 适配器校验、提交决定。只有对应提交已 confirmed 的检查点能启动 Track B | 领域回执、已提交的 Ask 节点和检查点摘要 |
| 文字说明 | Worker 以已核验词条构造可发布正文，要求现有 Provider 逐字返回。校验每片偏移和正文；不一致时关闭消息并报告错误。独立背压迭代器等待写端 | 一次 narrative 插入授权一次外部调用。恢复使用同一消息和已持久化字符偏移，从权威正文补齐 |
| 图与子调用 | 服务端按产品注册带版本的有限无环图。Temporal History 决定命令与重试；数据库的执行 ID、输入摘要、检查点和 fence 防止迟到写回 | Temporal 历史、PG 节点和公开账本分别用于调度重放、结果复用和客户端重连 |
| 试穿 | 任务必须已经通过领域接纳。执行者按 job、owner、资产和完整租约领取。每次生成分别记录派发键和收据，取消观察只作用于观察 Run | 产品 job 的效果日志、Provider 查询、对象存储和质量门；不确定的费用或产物交人工核对 |
| 服务器 Tool | 服务端绑定产品、版本、Schema 和权限。调用方读回原效果时必须匹配主体及参数指纹。外部调用前提交 intent，同一 execution ID 传给 Provider | 账本的 attempt、调用键、结果引用及摘要。查询不到记录时，只有 Provider 保证同键幂等且仍有预算才允许重新派发 |
| 补偿 | 调用方显式请求撤销，先持久化补偿意图。只调用注册的可逆函数。一次补偿的确认丢失后查询实际状态 | 领域收据和原始版本。修改过的计划、不可逆费用、无法确定的调用保留供核对 |

Ask 自身写入和可能发生的模型计费作为一个不可自动撤销的操作。校验失败前已确认的领域结果仍可展示。内置日历 Tool 对本次新建且仍符合原始版本的计划执行领域已有的软取消。日期唯一键继续占用，已有日历编辑接口可按原计划 ID 重新启用。Tool Gateway 目前是可信后端接口，未开放通用客户端工具执行端点。0068 将每个已接受的调用绑定至唯一效果。另一个 Run 可以复用业务键并读取原收据，补偿权限仍属于原始 Run。试穿使用产品 job 的效果日志，可以独立于任何 AG-UI Run 存在。

## 2026-12-08 · Durable Ask Provider Response Recovery

**决策：** OpenAI Durable Ask 显式设置 `store=true`，允许在已持久化 Response ID 的情况下取回原响应。实时叙述流仍保持 `store=false`。

实现边界：

1. `agent_provider_requests`（迁移 0069）独立记录 Durable Ask 决策上下文中的模型 HTTP attempt；保存请求模型与 Provider 响应返回的实际模型 ID、request IDs、Response ID、状态和 Token 用量等元数据，不保存 Prompt 或响应正文。实时叙述流使用 `store=false`，只保留关联诊断日志，不进入可恢复响应账本。
2. Provider request ledger 独立于领域事务提交，确保领域事务回滚或 Worker 崩溃后仍保留已收到的 Response ID。
3. 应用层使用可选的 `LlmResponseRetrievalPort`。Runtime 依据原请求账本中的 Provider 选择 Retrieval Adapter，而不是依据当前生成 Provider；当前只有 OpenAI Adapter 实现该能力。
4. Retrieve 必须校验 Response ID、完成状态、存储标志、Provider 初次响应返回的实际模型 ID 及非空输出。请求模型别名与实际模型 ID 分开记录。取回结果仍必须经过原 Aidrobe Ask 领域校验、衣物归属、Revision 和领域提交。
5. `retrieved` 与 `consumed` 分开：GET 成功后独立记为 retrieved；领域提交成功后才记为 consumed。若两者之间再次崩溃，可以重复 GET 同一 Response ID，但绝不重新生成模型答案。
6. 没有 Response ID、Provider 不支持检索、响应不可访问或校验失败时，继续按 `effect_unknown / manual_review` 处理，不盲目重放。

Qwen DashScope Chat 目前不具备等价的原始响应 Retrieve 路径。未来 Provider 可实现相同的 Retrieval Port，不改变 Durable Run、领域验证或提交语义。

运维 inspector 增加 Provider request 只读视图，按 Thread 展示 Provider、请求模型、响应模型、操作阶段、状态、Token、HTTP 状态、request IDs、Response ID 和关键时间；不展示 Prompt、工具参数或响应正文。该视图继续受 tenant RLS 和单次读取行数上限约束。
