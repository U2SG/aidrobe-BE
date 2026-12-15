# ADR 003 · 事件顺序与发布

状态：采用。AG-UI 标准事件按固定 schema 校验。每个事务一次 UPDATE agent_threads 分配连续 bigint，再按 ordinality 批量写事件、每条事件的 Outbox；同一事务回滚释放这段序号。唯一键为 (tenant_id,thread_id,seq_id)。领域提交可使用调用者的 AsyncSession 参与同一事务。

投递者按 Thread 租约、fencing token 和 last_dispatched_seq+1 推进。Redis XADD ID 使用 seq-0；缓存只有唤醒信息，客户端帧重新取自 PostgreSQL。网络发送与数据库事务分离。lease 过期不能推进新租约，持续失败保留队头和审计，不允许跳序。验收包括多生产者回滚、重复发布、Redis 数据丢失、归档边界。
