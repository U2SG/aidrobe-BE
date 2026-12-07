# ADR 005 · 领域提交与跨库

状态：采用。四个所有者分别是 Aidrobe 领域数据库、Temporal、投影服务、客户端 UI。客户端传回的 state、消息和工具结果都没有写领域权限。

同数据库 Ask 将已验证结果、实体修订、Domain Commit、STATE_SNAPSHOT 与 Event Outbox 放在同一 AsyncSession 事务。每个聚合独立记录 revision。跨库产品在来源数据库同事务写 Domain Outbox，经来源鉴权和权威读回后调用平台内部 ingest_receipt；消费者用 receipt 指纹、Inbox、终态检查、当前 revision 和 thread epoch 保证重复可恢复。平台提交成功后才可确认来源消息。

状态依次为 pending_sync → confirmed / reconciling / failed；reconciling → confirmed / failed。confirmed 与 failed 终结该提交。过期版本交来源重建；较晚回执应由一个仍活跃的同步 Run 投影。外部产品适配、Ledger 对账、Provider 赔偿策略按其业务接入，不能用 HTTP 超时推断成功或失败。
