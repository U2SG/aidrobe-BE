# ADR 006 · Thread 订阅和标准 Binding

状态：采用。标准 POST 的 Event bytes 与官方 frozen corpus 对齐。平台 GET 的 SSE 通过自定义 durable: 行携带 run/thread/digest，id: 为十进制游标，data: 为单个标准事件。Swift 的 Durable Protobuf 使用独立 Content-Type 和 Envelope；内层为标准 Protobuf。

已有 Thread 从本地最后原子应用的 cursor 提前订阅。发送只 POST Run；新 Thread 可并行订阅与 POST。服务端从 ledger 顺序读取，Redis 用显式 stream ID 从该 cursor 等待；错过唤醒只增加一次有界等待，下一次仍从 ledger 补齐。该实现免去 Catch-up/Live 两套事件队列及其竞争窗口。Snapshot 自带 through_seq_id，客户端安装后追赶余下前缀。SSE 注释不推进 cursor。
