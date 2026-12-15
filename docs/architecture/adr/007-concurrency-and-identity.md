# ADR 007 · 并行 Run、个人租户与权限

状态：采用。AG-UI 的 ID 是 opaque string。内部签发使用 UUIDv7。认证复用 Aidrobe 的 Bearer、有效会话和账号状态；当前个人衣橱将 user UUID 映射为 personal tenant，产品服务端绑定 aidrobe。设备凭据沿用已验证登录会话。共享组织、委派权限和硬件设备证明需要新身份适配。

每 Thread 只在接受事务持行锁。允许多 Run 并行读取；Ask 共享上下文写用事务 advisory lock 和领域 revision，观察 Run 不取得该领域锁。消费端按 run_id 建状态机。创建冲突、Resume 和 Frontend Tool receipt 由数据库事务裁决。中断竞争时一个设备提交成功，另一个刷新权威状态。Tool 唯一键明确包含 tenant/product/tool/key。

区域接管以独立仲裁先 fencing 旧写端再增加 lease_epoch。活动和事件写入需验证捕获的 epoch。当前 local 区域使用单 Postgres 写主，多区域路由、复制策略、故障仲裁和 RTO/RPO 演练尚待部署验证。

当前运维接管入口仅处理同一 PostgreSQL 写主上的空闲 Thread。它同时比对原区域、预期代际和 epoch，并在存在活动 Run 时拒绝迁移。单次成功响应丢失后，可对同一代际和目标重试。Ask、资源观察、领域同步 Activity 和账本分配均核对进程所在区域。同一 Temporal namespace 中为各区域使用独立队列；未指定队列时，local 保留原有名字，其他区域的默认队列包含区域名。
