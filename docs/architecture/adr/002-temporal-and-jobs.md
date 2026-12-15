# ADR 002 · Temporal 与既有 job_runtime

状态：采用。job_runtime 的 claim / lease / attempt fencing 保护单次可重试工作。导入与静态试穿已经拥有任务标识、成本配额、去重及可查询阶段；已有任务保留一个执行者。ObservationWorkflow 订阅领域已提交的阶段，只追踪指定用户的资源。对观察 Run 的取消仅结束观察。

API 在一笔事务提交 Run、首事件和启动命令。独立 worker 领取命令，按稳定 Workflow ID 启动 Temporal，拒绝重建已成功执行的 Workflow。重复 RPC 可以重试。Workflow History 持有调度真相，Postgres 保存查阅索引、Checkpoint、Tool Effect、UI 时间线。Child Workflow、Retry、Heartbeat 都由 Temporal 调度。Activity 负责 IO，History 存 Run 引用。

Aidrobe Ask 当前会在已有业务调用内接触模型并处理结果，仍可能跨 Provider 等待持有领域事务。Provider 计费与 PostgreSQL 分属两个系统。失去回执时先查 Effect 和已提交结果，无可核对回执时转人工。部署必须有单独的 Temporal 服务、命令 Worker 和事件 Dispatcher。
