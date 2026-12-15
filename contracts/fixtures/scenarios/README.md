# 跨端场景

每个 trace 的 `frames` 是两种 Durable Binding 解码后的记录。逐帧按 `seq_id` 应用；在 `expect_at_seq` 对应位置读取 JSON Pointer，并与 `value` 比较。`inputs` 是客户端按顺序 POST 的请求体。每个 POST 需要独立稳定的 Idempotency-Key。时间与业务对象均为合成输入。

| 文件 | 断言 |
| --- | --- |
| `interrupt-resume.json` | 第一个 Run 以 interrupt 结束，第二台设备新建 Run 解决中断，原 Run 保持 interrupted |
| `frontend-tool.json` | 前端在成功终态后执行白名单动作，在后续 Run 尾部提交 Tool Message。`variants` 中的 RFC 6902 patch 应分别应用到原始 fixture 的副本，再按同一套断言跑一遍，覆盖设备拒绝和执行失败。 |
| `interleaved-runs.json` | 父子调用、交错的两个 Run、阶段快照、进度 patch、重复与乱序后 cursor=16 |
| `domain-commit-states.json` | 两个独立提交，一个确认，一个核对后失败；每个序号处的 UI 状态可独立断言 |
| `domain-sync-run.json` | 领域服务发起两个独立 Run，应用端只订阅。对每个 commit 应用完整 Snapshot，再分别接收成功终态或 domain_commit_failed。 |
| `recovery-cases.json` | D-21～D-30 的负载、故障或操作序列及期望；部署故障、吞吐和压测指标仍需真实运行环境测量 |

跨库状态向量描述平台所允许的状态轨迹；Aidrobe 同库成功提交直接发出 confirmed 的权威快照。复核任意语言的 Decoder 时使用相邻的 wire 目录和冻结的官方语料。此处没有客户端运行结果。

`verified-stream-error.json` 是合成的断线恢复输入。接受 confirmed 后在第 7 帧断线，重连后处理 END 与 RUN_ERROR；UI 保留之前确认的决定和已应用文本。对应两端的断言位于 CLIENT_CONTRACT_MATRIX。
