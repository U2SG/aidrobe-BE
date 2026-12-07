# Agent Room、Context Transfer 与 Shared Project Memory v1

状态：架构提案 / 下一阶段实施基线。基于 Durable Agent OS v2.1（Backend PR #234、iOS PR #48）。

## 核心决定

不要把多个模型塞进同一个 Provider transcript。分开建模四种对象：

1. **Agent Room**：用户可见的协作空间，管理目标、任务板、参与者、依赖、执行权和人工审批。
2. **Agent Thread**：每个 Provider 保留自己的原生会话、工具调用 ID、缓存和权限；Room 聚合多个 Thread 的事件，不混写 transcript。
3. **Context Transfer / Handoff**：跨 Provider、fork、子 Agent 委派和结果回传的统一关系及便携上下文工件。
4. **Project Memory**：跨 Thread、跨 Provider 的项目知识，按项目隔离、带来源、可审查、可修订、可删除。

继续复用 v2.1 的 Thread、Run、Event Ledger、Outbox、Temporal、DAG 和 Tool OS，不重写底座，不建立第二套锁、队列或账本。

## T3 Code 借鉴

- Agent Rooms：Room 是多个独立 Provider 子 Thread 的聚合视图，不是混合 Provider 会话；Room 管理执行权与交接，每个 Agent 保留原生会话。
- 交接由结构化 handoff 触发，不从自由文本猜测。expects 只允许 research、plan、build、review、report、approve 等有限动作；approve 必须指向人类。
- 传递 brief、上一轮 handoff 摘要和受限文件 diff，不传完整 transcript 或全部 Tool trace。
- 自主 Agent-to-Agent 交接必须有预算与循环保护；初始上限建议 4 次，之后回到用户。
- 项目记忆通过 Provider-neutral 工具提供：memory_remember、memory_recall、memory_forget；默认关闭、项目隔离、结果有上限、用户可查看和删除。v1 采用 pull-only recall，不自动注入每次 Prompt。

边界：T3 Code Agent Rooms #31121 是社区设计与原型，不等于上游正式产品能力；Project Memory #15858 是提案及社区实现讨论。这里只借鉴设计模式，不假定功能已在主线完整交付。

## 用户流程与动态调度

| 角色 | 默认 Provider 倾向 | 责任 |
|---|---|---|
| Coordinator / Reporter | Gemini | 理解目标、汇总进展、向用户报告 |
| Planner / Architect | Claude | 拆解需求、明确边界、制定验收标准 |
| Builder | Code agent | 实现、运行测试、提交代码 |
| Reviewer | Claude 或独立模型 | 独立审查实现与测试 |
| Specialist | 动态选择 | 研究、视觉、数据、性能等专项任务 |

这是 routing preference，不是固定映射。实际分配由能力、可用性、额度、延迟、成本、任务类型和用户策略决定。额度不足时切换到兼容 Provider，必须从稳定 checkpoint 创建 Context Transfer。不同 Worktree 可并行；同一共享 Worktree 同一时刻只允许一个写入者持有 floor lease。

## 核心数据对象

- AgentRoom：room_id、tenant_id、product_code、project_key、owner_id、goal、status、board_revision、active_agent、floor_fencing_token、handoff_count/limit。
- AgentParticipant：participant_id、room_id、kind、role、provider、model、provider_thread_ref、child_thread_id、capabilities、status、last_checkpoint_id。
- ContextTransfer：transfer_id、room_id、type、source/target thread/run、source/base checkpoint、source/target provider、status、resolution_ref、timestamps。来源必须指向稳定、已提交的状态。
- ContextHandoff：task_brief、expected_output、acceptance_criteria、decisions、open_questions、risks、changed_files/diff digest、evidence_refs、memory_refs、source_cursor、target_provider、token_budget、payload_sha256。不复制凭据、原始 Tool trace 或其他项目内容。
- ProjectMemory：memory_id、tenant/product/project scope、kind、title/content/tags、source thread/run/provider、created_by、verified_by、confidence、classification、status、supersedes_memory_id、validity、revision、content hash、timestamps。修订新增版本；Forget 后不参与 Recall，保留最小 tombstone。

## Memory Tool Contract

v1 提供 memory_remember、memory_recall、memory_forget。tenant、product、project、source Thread/Run/Provider 必须从认证上下文派生，不接受 Agent 自行指定。默认只允许当前项目；长度、条目数量和速率受限。新记忆默认 unverified，用户或 Verifier 确认后才成为高置信 active。拒绝凭据、token 和敏感个人数据。

Recall 只查当前项目 active 记忆；v1 用 PostgreSQL 全文检索，不引入向量模型；默认最多 10 条、总计 6,000 字符，返回 provenance。Recall 是 pull-only。Forget 写 tombstone；永久清空项目记忆需要用户权限。

用户 UI/API 另提供 list、update、delete、export，显示来源 Provider、Thread、时间、状态、置信度和 supersedes 关系。

## Provider MCP 身份与安全

每个 Provider Agent 使用独立 project-scoped token，绑定 tenant、product、project、agent_id、capabilities、有效期和撤销状态。token 只在 MCP Gateway / 本地安全配置中使用，不进入 Prompt、handoff、日志或项目记忆；数据库只保存 token digest。agent_id 从 token 派生，调用带稳定 request_id。MCP bridge 只转发到 Durable Agent OS API；业务授权、RLS、配额和审计由服务端执行，Bridge 不直连数据库。M1 必须验证 Claude 与 Builder 两个 token 能共享同一项目、不能跨项目访问、撤销后立即失效。

## Handoff 与调度状态机

结构化 handoff 最少包含 to_role、expects、brief、acceptance_criteria、refs、completes、requires_human_approval。expects 只允许注册值；approve 必须指向 human Participant。

状态：ready → running → handoff_pending → ready；也可进入 awaiting_human、blocked、completed、failed、cancelled。只有结构化 handoff 和已验证结果能改变状态。

安全阀：
- 每个 Room 最多 4 次连续 Agent→Agent handoff，之后回到人类。
- A→B→A 且 Workspace/Commit digest 不变时停止自动循环。
- 每个 Agent 独立 attempt、deadline、token/cost budget、cancellation。
- 同一共享 Worktree 只有一个有效 floor lease，写入带 fencing token。
- 额度不足时从稳定 checkpoint 生成 Context Handoff；不重放状态未知的外部副作用。
- Coordinator 收到短通知和 handoff ref，需要时再读取 Worker 结果；不复制完整 transcript。

## 实施切片

| 阶段 | 交付 | 明确不做 |
|---|---|---|
| M0 | Project scope、Memory / ContextTransfer / Handoff schema、权限和事件合同 | 不改 Run/Thread 账本，不接真实 Provider |
| M1 | PostgreSQL MemoryService、remember/recall/forget、全文检索、RLS、项目开关、用户 UI | 不做全局记忆、向量检索、自动 Prompt 注入、自动 dreaming |
| M2 | source point、portable ContextHandoff、provider switch/fork/subagent result 幂等消费 | 不混合 Provider transcript |
| M3 | Participant、floor lease、任务板、结构化 handoff、Coordinator 通知、人工审批、循环预算 | 不写死 Provider，不做无上限自治 |
| M4 | 记忆修订建议、去重、过期与矛盾检测；用户审核后写新版本 | 不静默覆盖或删除用户记忆 |

建议先做 M1，再做 M2。没有可信项目范围和记忆权限，跨 Provider handoff 只会更快传播错误上下文。

## M1 验收

1. Claude 写入项目约定，Builder 在新 Thread Recall 到同一条；不共享 Provider 原生会话。
2. Project A 无法 Recall、修改或 Forget Project B 的记忆。
3. 伪造 source_thread/provider/project_key 时拒绝，来源由认证上下文派生。
4. 同一幂等键重复 Remember 不重复；修订生成 supersedes 链。
5. Forget 后的新 Recall 不返回该条；审计保留 tombstone。
6. 关闭项目 Memory capability 后工具不可调用；用户仍可查看和导出。
7. Recall 受 limit 和字符预算限制，结果包含 provenance。
8. RLS 与应用层双重拒绝测试、migration upgrade/downgrade、并发 Remember、删除与 Recall 竞争测试通过。

## 参考资料

- T3 Code Agent Rooms：https://github.com/pingdotgg/t3code/discussions/31121
- T3 Code Project Memory：https://github.com/pingdotgg/t3code/discussions/15858
- T3 Code orchestration v2：https://github.com/pingdotgg/t3code/tree/main/docs/orchestration-v2
- 当前基线：docs/architecture/durable-agent-os-v2.1.md、docs/implementation/continuation-audit.md
