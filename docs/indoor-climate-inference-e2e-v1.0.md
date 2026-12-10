# P1-3：室内气候推断端到端验收 v1.0

## 目标与边界

本阶段不增加新的气候推断模型，也不改变现有推荐硬约束。目标是验证已经存在的事件采集、通勤暴露设置、室内冷暖推断、推荐排序和解释，能否在真实 PostgreSQL 持久化链路中闭环。

生产开关 ENABLE_INDOOR_CLIMATE_INFERENCE 继续默认关闭。本阶段只在测试中显式打开，不代表可以灰度或全量启用。

## 因果链

1. 用户通过推荐事件接口提交 temperature_mismatch_reported。
2. 事件写入 recommendation_events，保留 signal_strength、source_surface 和结构化 reason。
3. 下一次 RecommendationGenerator 读取最近 30 天的温度错配事件及 UserSettings.commute_exposure。
4. 达到阈值后，决策 trace 写入 context.indoor_climate。
5. 排序器仅对包含可用外层衣物的候选增加 0.08 的 additive bonus；不强制穿外套、不删除其他候选。
6. 被选中的外层搭配可输出 indoor_climate_inference 理由，并引用实际衣物 ID。

## 受控案例矩阵

| 场景 | 通勤暴露 | 事件输入 | 预期 |
|---|---|---|---|
| 单次反馈 | 任意 | 1 条 medium/strong 同方向事件 | 不推断 |
| 室内占比高 | less_outdoor | 2 条 medium/strong 同方向事件 | 推断 |
| 默认暴露 | NULL | 2 条 medium/strong 同方向事件 | 不推断 |
| 室外占比高 | more_outdoor | 2 条 medium/strong 同方向事件 | 不推断 |
| 默认阈值满足 | NULL / more_outdoor | 3 条 medium/strong 同方向事件 | 推断 |
| 弱或无效信号 | 任意 | weak、NULL 或未知强度 | 全部忽略 |
| 过期信号 | 任意 | 超过 30 天 | 全部忽略 |
| 方向冲突 | 任意 | 冷热信号未形成严格多数 | 不推断 |
| 无可用外层 | 任意 | 已形成室内气候推断 | 不产生外层加分或外层理由 |
| Feature Flag 关闭 | 任意 | 即使达到推断阈值 | trace 不推断、排序不加分、理由不出现 |

less_outdoor 只将阈值从 3 降至 2；不会从零事件或单次事件凭空产生倾向。只有 medium / strong 作为有效证据，旧数据中的 NULL 和未知值必须 fail closed。

## 自动化验收

GitHub CI 必须覆盖：

- 纯函数测试：阈值、方向冲突、30 天窗口、弱/NULL/未知强度。
- PostgreSQL 集成测试：真实事件 API 写入 → 数据库读取 → 下一次推荐生成 → trace、候选分数和选中搭配理由。
- Feature Flag 关闭回归：保持旧 trace 结构、旧排序和旧理由。
- 现有 recommendation eval、Ruff、Mypy、OpenAPI 与 Alembic 检查继续通过。

## 生产启用门槛

合成测试只能证明规则实现符合预期，不能证明真实用户场景中的误判率。

在生产开关启用前，必须另外完成：

1. 收集并人工标注真实温度错配样本，覆盖冷/热、不同季节、less_outdoor / more_outdoor 和不同外层衣物。
2. 单独报告误推断率、漏推断率、冷热方向冲突率，以及推断后用户是否实际采纳外层搭配。
3. 检查重复点击、同一推荐重复反馈和跨日反馈是否造成样本偏置。
4. 明确可接受阈值并完成产品验收；在此之前保持默认关闭，不得以本阶段 CI 通过作为生产启用依据。
