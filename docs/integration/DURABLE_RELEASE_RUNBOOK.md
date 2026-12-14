# Aidrobe AG UI / Designer 发布前检查与操作手册

状态：候选版本，未合并、未发布。本手册是发布操作门槛，不是生产环境已经满足这些门槛的证明。活跃开发状态仍只维护在 docs/AGENT-DEVELOPMENT-CURRENT.md。

## 1. 候选基线与范围

- Backend 汇总 PR #249：进入本次审查时的 4c94410，全量 2911 passed / 16 skipped，恢复专项 389 passed，12/12 CI，远端无合并冲突。
- iOS 汇总 PR #53：89ad1f2，2/2 CI，远端无合并冲突；本机 App 51/51，真实 UI 1/1（iPhone 17 Simulator、隔离 Qwen、94.673s）。
- 最新真实原生 Run 57AF0C0A-7D86-44DA-9F77-E33F748E91BC，3 轮 13408 tokens，设计 revision 3→4，日期 2026-12-15，仅替换指定上衣，其余 3 件原 ID 不变，旧行李 12 条及原设计版本保持。
- 本轮新增生产准入保护后，必须以 PR 最新 HEAD 的完整 CI 为准；旧绿灯不能替代新提交。无新迁移、不添加新功能。
- 尚未验收正式环境、生产真实天气供应商、最新 OpenAI 实时链路（已有历史 OpenAI 验收不能代替此候选版本）、真实手机与 App Store 发布；仅以当前 Qwen/隔离场景为发布证据。

## 2. 审查发现及门槛

**R1 — 新旧 Ask 切换。** 旧 ENABLE_ASK_AIDROBE 打开不代表 Temporal 栈已部署。生产默认 ENABLE_DURABLE_RUNTIME=false；关闭时不宣传新 Ask/observe 能力、不接纳新公共 Run；原 /v1/ask、授权历史/快照/重放/取消与精确幂等重试不变。开发/测试保持原行为。生产还需存在有效的已配置 provider route 才宣传 Ask。该开关不是 Worker 实时健康检测，关闭也不是取消/删除已接受工作；中断恢复和设备工具回执会创建新 Run，因此停用前必须排空在途任务。保留已部署的 Worker 与 fanout 处理既有工作。

**R2 — schema / 回滚。** 从主线迁移 0062 至 0078 共 17 个版本。CI 验证 migration round-trip 并不证明有真实数据后仍能降级：0075/0077/0078 有显式不可安全降级保护（视觉回执、多图回执、撤销）。发布后优先关闭新增能力并前向修复；禁止强行 downgrade、删除回执/撤销标记、回滚到会重新暴露撤销来源的旧 runtime。先对实际现有 schema 做备份和独立恢复演练，确保单一 Alembic head；记录恢复点和停写窗口。若新写入已发生，不以覆盖新数据的旧备份作普通回滚。检查 RLS、角色权限、约束与 DDL 锁持续时间。

**R3 — 隐私与兼容。** 参考素材撤销是禁止复用，不等于物理删除原件；历史元数据按 owner/thread/当前会话归属限制。不要在日志、监控、诊断及 PR 贴素材正文、图像 bytes、JWT 或 provider key。账户清除需处理不可变归档、法律保留及删除队列，发布前确认对象存储访问/保留/擦除执行者。旧客户端继续使用 /v1/ask；新客户端按能力探测切换；OpenAPI 三份冻结快照及 AG-UI schema digest 要与最新服务器一致。

## 3. 发布顺序（取得正式发布授权后）

1. 锁定两个 PR 的确切 HEAD，确认全部最新 CI、无合并冲突、独立评审签字；不要自动合并其他功能 PR。记录旧 API/worker/客户端版本。备份 DB（含实际权限、归档清单）并核对可恢复性，生产配置仅输出是否存在，不输出密钥。
2. 以同一后端 commit 构建 API、Durable worker、fanout；单次迁移至 0078_ask_material_revocation。迁移、部署账号必须具有适当 DDL 权限；普通 API 角色应限制权限。核对 /version 的 commit 与 Alembic head。确认旧 API 读写、授权登录、普通业务冒烟，生产 ENABLE_DURABLE_RUNTIME=false。不要在生产使用 development Compose Temporal start-dev/SQLite。
3. 使用生产级独立 Temporal 服务、持久化历史、namespace/任务队列、Redis，部署匹配的 worker/fanout，核对 API/worker 的 DB、区域、feature flag、provider/model、预算、队列配置一致。Worker 每进程决策/证据连接池默认 4+4，另计控制连接池、其他进程和数据库连接余量。检查 SQL outbox、Temporal task queue poller、工作流失败率、Redis fanout lag、归档擦除和告警。/readyz 仅证明 DB+Redis；必须单独验证 Worker、dispatcher 和完成的真实 smoke Run。
4. 先在生产等价 staging 验证生产开关关闭行为、Bearer 鉴权及拒绝 X-User-Id；确认 legacy Ask 可用、无新增 Durable Run。开启 ENABLE_DURABLE_RUNTIME 后用授权的合成/测试账号验证已接受请求终态、幂等、断流重连、确认回执、同一会话版本和 provider 账本，记录精确 Run ID。不要以 HTTP 202 或界面文字当作成功。
5. 使用已确认 provider（本次完整实证是 Qwen 静态路由），核对 LLM_PROVIDER/模型/密钥可用、ENABLE_COST_GUARD 及实际用户限额、30s 工具循环默认超时、16000/5/2048 预算是否符合生产批准。确认 ENABLE_ASK_AIDROBE、ENABLE_ASK_CONVERSATIONS、ENABLE_ASK_STRUCTURED_OUTPUT、ENABLE_ASK_TOOLS、ENABLE_DESIGNER_SESSIONS 按产品配置显式打开。先保留原功能，验证后分批启用 canonical stream、文本/PDF OCR/Word、图片、素材保留、双图和 packing；各开关仍默认关闭，禁止全量一次性打开。真实天气未配时保留诚实降级，不能宣传天气已核实；若启用天气供应商，先验证目的地当日与预报、凭据/Host/限额及跨日行为。
6. 后端稳定且协议/回放验收通过后，发布原生 iOS 候选。核对 Release.xcconfig 使用 production、正式 HTTPS 域名及空 dev user，签名/TestFlight/真实设备验收；Debug 隔离配置不得进入正式包。保留旧客户端兼容，按批准范围逐步放量。Web/Android 不作为本次原生交付范围。
7. 观察并比较提交成功率、P95 时延、模型消耗、队列年龄、挂起/失败 Run、回执异常、重复扣费、HTTP 401/409/503 及客户端崩溃。以真实基线和已批准限额设定门槛，不编造数值。异常先停止扩大范围、保留证据、对账，再决定回滚功能开关或前向修复。

## 4. 停用与恢复

- 停止新入口前先排空当前活动 Run、待处理 frontend 工具回执及 interrupt；必要时在受控维护窗口冻结用户新写入。关闭生产 ENABLE_DURABLE_RUNTIME，不停止已接纳工作所依赖的 worker/fanout；验证新公共 Run 503，已接受的精确重试仍返回原 acceptance，读取/取消仍可用。
- 对不确定 provider 请求/外部副作用仅对账，不能盲重放。保留原 lease、receipt、epoch、revision 与事件序列。
- 新版本引入的数据必须保留可读及撤销语义；不通过降级丢弃字段。具体数据库灾备恢复须单独审批并考虑恢复点后的用户写入。

## 5. 分支收口

- 保持 Backend #249 / iOS #53 唯一活跃汇总 PR，不新建开发分支。iOS #48/#49 远端精确 HEAD 是 #53 祖先，但对应旧本地树仍分别有 23/4 项未提交路径：保留工作树和远端分支，待人审确认独立改动去向；不能仅凭远端 ancestry 删除或覆盖本地改动。
- Backend #233/#235/#246/#247、iOS #47 不在本轮收口范围。
- 所有已合并/关闭的旧 PR 仍保留提交历史。只有完整验收、确定没有独立修改且不被工作树占用的重复引用才可清理。不得强删脏工作树。
