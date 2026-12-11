# 室内气候推断：真实样本验证方案

**状态：** 验证工具已准备；真实样本尚未导入  
**依赖：** Backend PR #246（天气矛盾校验与反馈事件接续）  
**目的：** 在启用 `ENABLE_INDOOR_CLIMATE_INFERENCE` 前，验证生产事件是否完整、推断方向是否符合用户明确确认的长期体感。

## 当前证据边界

仓库内已有的 Recommendation Eval corpus 是合成数据，只能验证确定性规则、排序和理由，不代表真实用户准确率。当前检索到的 AIDROBE 文件库资产是产品设计与实现说明，没有发现真实反馈导出或人工标注集。

已有可用数据链：

1. iOS Today 使用现有反馈面板提交 `too_cold` / `too_warm` 标签。
2. Backend 将反馈追加到 `recommendation_events`，保留 `recommendation_id`、事件类型、标签和创建时间。
3. 推荐生成时的天气快照保存在 `daily_recommendations.context_json`；决策 trace 保存当时的 `commute_exposure`。
4. Backend PR #246 为新反馈事件补存推荐时的室外温度，并让推断遵守原始 FE#88 边界：偏冷且室外温度 ≥22°C、偏热且室外温度 ≤10°C。

历史数据可在推荐行和 trace 仍存在、归属未丢失时回连天气与通勤暴露；不能回连的记录必须标记缺失或排除，不能用当前设置补历史值。

## 验证单位与标签

一个样本 case = 一个用户 + 一个锚点推荐 + 该锚点之前 30 天内的证据。每个用户只取一个锚点，避免同一用户被重复计算成多个独立样本。

参考标签：

| 标签 | 含义 | 是否进入主指标 |
|---|---|---|
| `indoor_cold` | 用户明确确认其主要停留环境通常比室外预期更冷 | 是 |
| `indoor_warm` | 用户明确确认其主要停留环境通常比室外预期更热 | 是 |
| `no_stable_indoor_bias` | 用户明确确认没有稳定的室内冷热倾向 | 是 |
| `unknown` | 没有独立确认或证据不足 | 否 |

标签来源只有两类可进入主指标：`explicit_user_confirmation`、`longitudinal_user_confirmation`。人工根据同一批反馈推测出来的标签只能作为探索性备注，不能充当 ground truth。缺少反馈不能被标成“没有室内倾向”。

研究确认应在独立、明确同意的 seed-user 研究流程中完成，不增加产品 onboarding 或 Today 问卷。

## 数据提取与脱敏

只提取下列 allow-list：

- 事件类型、反馈标签、信号强度、事件来源；
- 推荐时室外温度及其来源；
- 推荐时 commute exposure；
- 相对锚点的时间偏移、推荐去重键；
- 独立用户确认的参考标签及标签来源。

禁止导出姓名、邮箱、用户原始 ID、精确日期时间、时区、位置、衣物/单品 ID、图片、图片 URL、prompt、自由文本或完整 decision trace。

脱敏要求：

- 用户键和推荐键使用 cohort 专属 HMAC-SHA256，且使用不同域前缀；
- 不使用无密钥 SHA256，也不把 HMAC 密钥提交到仓库；
- 精确时间转换为相对锚点的秒偏移；
- 只导出一个用户的一个锚点 case；
- 应用 `memory_cleared_at`，排除清空之前的学习证据；
- `recommendation_id` 已为空、推荐行或 trace 无法关联的样本不得猜测补全；
- 仅在受控环境中用只读数据库账号提取，最终 JSONL 经过 schema 校验后才进入离线评测。

具体字段约束见 [离线评测输入契约](../evals/indoor_climate_real_world/README.md)。

## 指标

报告以下指标及 Wilson 95% 置信区间：

- 冷 / 热 / 无稳定倾向的混淆矩阵；
- 每类 precision、recall、F1；
- 推断覆盖率（多少 case 产生了室内气候推断）；
- 缺少温度快照、缺少 commute exposure、无法关联推荐的比例；
- `less_outdoor`、`more_outdoor`、未设置 exposure 分层；
- 冷热方向、季节分层。

`medium` 是规则置信度类别，不是 70% 或其他概率。样本不足的类别只报告描述性结果，不宣称准确率稳定。评测工具不内置产品 pass/fail 阈值；需要在看到真实样本分布后另行确定可接受的误推断率、最低覆盖量和样本量。

## 执行

```bash
uv run python -m evals.indoor_climate_real_world --schema
uv run python -m evals.indoor_climate_real_world \\
  --input /secure/path/indoor-climate-cases.jsonl \\
  --output /secure/path/indoor-climate-report.json
```

工具只读取已脱敏 JSONL，不连接数据库或网络；报告不输出 subject HMAC。测试中的合成数据只证明评测器本身正确，不计入真实样本结果。

## 发布门槛

1. PR #246 合并且最新 CI 通过。
2. 完成 seed-user 研究同意、只读提取和脱敏审查。
3. 完成独立参考标签，不以推断事件自证。
4. 检查样本量、标签分布、数据缺失和分层置信区间。
5. 产品负责人明确误推断率和最低样本覆盖门槛。
6. 在上述条件满足前，生产 feature flag 保持关闭；不部署、不灰度。
