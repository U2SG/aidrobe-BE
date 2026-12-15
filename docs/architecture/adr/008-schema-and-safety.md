# ADR 008 · 固定协议与出站数据

状态：采用。结构、必填项和 Protobuf 语料锁定在 contracts/ag-ui/1.0。更新需同时保留旧 digest、审阅行为差异并在四种 binding 上重放语料。平台快照和消息元数据分别属于业务投影和传输层。运行时只产生白名单结构；标准库可编解码全部 31 种事件，不意味着每个产品能向用户公开其中全部载荷。

model 文本、原始 Prompt、Tool 参数、键或签名 URL 不写入普通衣物投影。Ask 从仓库按 user 复核 item refs，Track B 仅使用已提交事实。客户端不能用 RAW、CUSTOM、JSON Patch 或 Frontend Tool Result 调用领域写入。检查点 HTTP 接口只返回安全元数据。普通回放只读已投影事件。
