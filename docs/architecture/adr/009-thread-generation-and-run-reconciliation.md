# ADR 009 · 清除后重建 Thread 与 Run 状态对账

采用。AG-UI 允许产品重复使用不透明的业务标识。账号清除后以相同的 threadId 和 runId 重建时，旧客户端可能仍持有游标，旧 Worker 可能刚结束一次外部调用，旧来源 Outbox 也可能正在重投。只核验标识、用户或从零开始的区域 epoch，均无法区分这两份历史。

每次登记 Thread 时生成新的 thread_generation。它在该 Thread 的生命期内保持稳定。Durable 客户端原子保存 generation、最后已应用的 seq 和相应本地投影。事件、重放、创建及取消 Run 的请求可带 X-Durable-Thread-Generation；客户端凡复用已保存的游标或重试旧指令就应发送该头。代际不符返回 HTTP 410，客户端重新取得 Thread 快照，丢弃旧投影及属于旧代际的待发送指令。首次建连允许省略。此标识仅属于 Durable API。

每笔新 Run 使用独立的内部 Temporal Workflow ID。该值与启动命令一起提交，重试同一接纳请求会复用已登记值。Worker 写回时必须匹配存储中的 Workflow ID 和有效 epoch。Redis 通知、归档对象登记、来源回执和分发确认同样绑定 Thread 代际。lease_epoch 只承担同一代际的区域 fencing。

Run 索引可供查询，也可被修复。运维入口 run_reconciliation 默认比对一个租户、Thread、Run。先确定当前 Workflow ID，再读取 Temporal 执行和固定在同一 execution 的应用结果，最后在一致的数据库视图中核验实例和公开终态事件的摘要。两端一致且显式选择修复时，更新终态索引、末游标、完成时间和 Temporal execution 引用。证据缺失、已归档、活动仍在运行或终态冲突时留下可诊断结果。业务提交、历史账本与外部副作用各自保留原有权威来源。

跨库投递可由可信来源在接收第一条回执的事务中登记专用 domain_sync Run。同一事务写入提交关联、Inbox、权威投影、事件与 Temporal 启动命令。由 Workflow 观察后续回执并产生 Run 终态。取消仅结束这一 Run，已经落账的回执按 receipt ID 去重。若领域提交仍待确认，新到的不同回执可触发后继同步 Run。客户端只订阅已有 Thread；此流程不需要客户端启动 Ask。
