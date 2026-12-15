# ADR 001 · 产品 V2 与平台边界

状态：采用。产品优先级来自 [V2 执行计划](../../aidrobe-product-experience-optimization-plan-v1.0.md)。当前后端基线为 14b4d127。先保证导入、First Outfit、Today、反馈和数据删除闭环；平台的接入点是导入的权威进度、Ask 返回的真实衣物 ID、revision 冲突和跨设备恢复。First Outfit 的三态和 Tomorrow 的可用操作仍由原领域接口裁决。

原有 /v1 路由继续承载旧客户端。新增 /agui/v1、/platform/v1 及独立契约包，使用目前已配置的 Ask、设计师和 Provider 开关。V1 回归按 [V1 范围](../../12_V1范围精简方案.md)；V2 产品门槛、用户数据清空和真机 golden path 单独验收。平台返回 202 仅表示已持久化。首页成效、激活率和 P95 需要实测。
