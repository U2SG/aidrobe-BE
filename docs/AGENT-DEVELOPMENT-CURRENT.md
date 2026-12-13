# 衣然 Agent / AG UI：唯一开发入口

状态：统一开发线，尚未合入 main，尚未发布。旧分支名和旧验收报告仅表示历史来源，不是继续开发入口。

- Backend: `feat/ask-thinking-process`，worktree `.claude/worktrees/ask-thinking-process`
- iOS: `feat/ask-execution-details`，worktree `.worktrees/ask-execution-details`
- Backend 当前迁移：0077_ask_multi_image（后续以本分支 Alembic head 为准）。
- Native iOS 优先；不切换旧 Ask UI、Android 或 Web；不改生产数据。

## 已整合，不再重复实现

- Runtime 1.0：Provider/预算固定、工具轮恢复、Designer Task Plan、任务评测。
- 反馈归属与学习、偏好证据元数据、记忆纠正/删除语义（使用既有 preference memory，禁止平行记忆库）。
- 真实执行依据、候选搭配比较、已保存 Run 的精确历史恢复。
- Live tool-round recovery 与 optional current-message evidence 修复（包括省略 quote 的恢复兼容）。

上述成果的提交在本分支祖先链内；不要再以旧工作树或旧方案文件作为当前实现。
Agent Room / shared project memory 提案（原 #235）仅为未来架构研究，不是衣然当前实施范围。

## 当前开发顺序

1. 统一后端/iOS PR 与全量 CI，迁移往返及契约一致性。
2. 当前 Thread 的用户素材：复用 AG-UI content parts、现有视觉能力与上传鉴权；私人文档不得进入公开衣橱存储；素材是临时证据而非系统指令或长期偏好。
3. 扩展 PDF、Word、图片文字及结构化事实提取；明确可用/失败状态、大小与格式限制、归属和撤销；不把未读素材标为已读。
4. Native Ask 素材选择、引用、进度、历史回放；导入衣橱是用户明确选择的独立行为。
5. 真实图片/文档/衣橱端到端验收。只在当前线推进，不新建同目标分支。

## 当前素材切片：UTF-8 文档

复用当前 Thread 的 AG-UI document/data content part，支持 text/plain、text/markdown、text/csv。材料总量不超过 16 KiB、6000 字符、3 份；需同时有 1–2000 字符用户问题。服务端按材料摘要固定 Run，内容仅留在私有 Run 输入并用于当轮，不进入公开事件、跨轮摘要或长期偏好。历史只保存材料编号、类型、摘要和已准备份数。暂不支持已有 Designer 草稿的素材约束变更；图片、PDF 原件/扫描件及视觉布局、Word 和独立素材生命周期是后续切片，均不能静默忽略。ENABLE_DURABLE_ASK_TEXT_MATERIALS 默认关闭，由服务端 capability 公告。原有衣橱图片导入不受影响。

## 数据库阻塞修复与验收门槛

- 最终已固定的任务计划使用当前事务读取，不再借用第二条连接。
- Durable Worker 将长决策、短证据（Provider journal / 工具读取 / 实时进度）与原控制连接隔离。每个 Worker 默认新增两个有界连接池（各 4 条、无溢出）；长决策并发不超过决策池容量，排队时不占连接、不提前发出 Provider 请求。部署需按 Worker 副本数核算 PostgreSQL 总连接预算。
- 证据池 checkout 限时 5 秒、语句 10 秒；两个 Ask 池锁等待默认 5 秒。决策池单语句 30 秒、空闲事务 4 分钟保护。可选实时事件首次故障后停止本轮可选发布，不影响强制 journal 或已提交事实。
- 已有会话不持有 conversation 行锁跨模型调用；保留 Thread 序列化，首次绑定用会话专属 advisory guard 防止重复付费。提交遵循 User -> conversation 顺序并重新验证 revision。持有 effect 的决策最终获取 User 锁使用 NOWAIT，避免与账户清理形成循环等待；冲突则回滚未提交的决策并按既有 effect_unknown 机制处理，不盲目重发。
- 仍保留长决策事务以维持现有原子提交、幂等和账本恢复语义；没有声称整个数据库不存在其他正常锁竞争。上述门槛已在 63d2591 通过（全量 2726 passed / 16 skipped，专项 46/46）；后续保持这些回归门槛。

## PDF 文本来源切片

现有 /v1/style/sources 属于杂志入库及长期风格学习，保持独立，不用于 Ask 临时材料。原生客户端在设备上读取 PDF 文字层（原件 <= 10 MiB、<= 20 页），提交现有 AG-UI document/data 的 UTF-8 文本及 aidrobe_pdf_text 页码覆盖元数据。能力由 aidrobe.ask_pdf_text/1 公告，仍复用 ENABLE_DURABLE_ASK_TEXT_MATERIALS。材料共享原 3 份/16 KiB/6000 字符限制；全无文本、加密、超限文档拒绝，不悄悄截断。服务器只接收客户端提取文本和来源声明，不声称已解析原 PDF、图片布局或 OCR；部分页无文字时标明覆盖不足。保留现有 Run 摘要、重试与记忆隔离，不建新表，不上传原 PDF 到公开衣橱存储。

## 图片参考切片

普通 Ask 同轮最多 1 张参考图与文档合计 3 份。JPEG/PNG 入参 <=96 KiB、边长 <=1024 px；iOS 在本机转换为限量 JPEG，服务器验证实际格式/尺寸并去元数据，拒绝 URL/provider file 及伪造图片，不访问外部存储。保留 256 KiB Run 请求上限。只在 ENABLE_DURABLE_ASK_TEXT_MATERIALS + ENABLE_DURABLE_ASK_IMAGE_MATERIALS 且真实 Qwen Vision 可用时公告 aidrobe.ask_image_materials/1。默认关闭。

复用 QwenVision 请求路径，单次真实图片观察（未收录的可选风格/色彩标签过滤，核心结构保持严格校验），有限类别/服饰类型/颜色/轮廓/图案/风格/正式程度；不读图片中的文字，不推断身份、人体尺寸、品牌、价格或面料成分。已有 Provider journal 增加 material_vision 独立操作与摘要校验（0075），按原 Run/effect 锁固定一次；有可靠文字回复恢复证据时复用原图片观察，不再次付费；仅视觉完成而后续文字请求未确认的崩溃仍安全失败，不自动重复发起 Ask。独立短证据事务，保留之前数据库容量和锁保护。成功回复计入视觉 tokens，失败的已知 Provider 请求保留执行账本；当前沿用已有成本聚合语义。

图片只作当前临时参考，不导入衣橱或自动写入长期偏好；公开 AG-UI 只展示有界视觉观察与已准备份数，不暴露原始照片、内部推理或私有文件名。不能辨认服饰时拒绝，不把无法读取当成功。已有 Designer 草稿约束、扫描件 OCR、Word、多图联合比较仍未交付。

### 真实图片联测（2026-12-13）

独立测试环境使用真实 Qwen Vision，合成服饰图识别为藏蓝外套、米色下装、经典/利落/通勤风格；与文本资料同轮进入决策。首轮真实返回的非词表风格标签已兼容，未放宽核心观察结构。两次完整搭配实测均未取得可提交的衣物集合（预算耗尽、未调用校验），原有 fail-closed 生效。后续增加仅对明确室内整套核实、无其他上下文、候选充足且不超过 12 件的图文 Ask 的直接校验轮，其他请求保持原路径。78a8e1b 在隔离环境真实 Run a810752c-ae74-4fca-ac6f-2b29c97de6e6 成功：模型识别藏蓝/米色，结合文档的室内无外套要求；核实并提交全季白上衣、黑下装、白鞋 3 件，季节不符的另一候选被拒，正文明确说明图与衣橱的差异。不得把 completed Run 等同于成功推荐。iOS 图文素材 UI、同一请求恢复测试已通过；正式部署仍关闭图片 feature flag。

## 扫描 PDF / Word 正文切片

继续只发送设备本地提取的 UTF-8 文本，不上传原 PDF、DOCX 或扫描页图像。扫描 PDF 使用 Apple Vision OCR（中/英文优先），仅尝试无原生文字层的页面；每份 PDF <=10 MiB、<=20 页、<=4 个需 OCR 页面，最长渲染边 1800 px，低置信行不采用。无文本、超页数/体积、加密或超过 4 个扫描页面明确拒绝；部分未识别页标为覆盖不足，OCR 非原文核实。保留 v1 原生文字来源；v2 独立记录原生文字页与 OCR 页，均为客户端报告的覆盖范围，不承诺全页或布局理解。

DOCX 使用本机锁定 ZIPFoundation 0.9.21，仅从内存读取 word/document.xml（<=1 MiB 解压数据、<=512 ZIP 条目，校验 CRC 和大小），无文件系统解压，不解析外部关系、DTD、宏或嵌入对象。仅提取正文段落和表格文字，排除删除修订、页眉页脚、批注和嵌入图像；不支持 .doc、.docm 或加密文档。原件 <=10 MiB。所有文档仍共享 3 份、16 KiB、6000 字符上限。服务端分别公告 aidrobe.ask_pdf_ocr/1 和 aidrobe.ask_docx_text/1，复用既有文本素材开关和 Run 私有摘要，不增 DB 表或迁移。公开事件只展示来源类别、份数和覆盖不足；模型被告知 OCR 可能误读、Word 仅正文。

## 会话保留参考素材切片

ENABLE_DURABLE_ASK_MATERIAL_SCOPE 默认关闭；服务端 capability aidrobe.ask_material_scope/1。原有单次素材语义不变，用户显式 opt-in 才保留。新 Turn forwardedProps.aidrobe_material_scope 仅支持 retain（新材料，带预期旧来源或 null）、reuse（无新材料，精确旧来源）、clear（无材料，精确旧来源）。现有 agent_thread_domains 新增两个来源 Run ID 字段，沿用原输入及已确认视觉回执，不新建平行素材库、不复制照片或文档。确认业务结果时原子替换/清除指针；取消或回滚不生效；旧客户端无命令不隐式使用。源 Run/原输入同租户同 Thread、已确认 answer 且确属当前 conversation、原输入在 memory reset 之后；图片必须有同摘要已消费回执，复用 0 额外视觉 tokens。丢失、陈旧、跨会话或未授权来源拒绝。Revision resume 沿用原始输入命令，不接受新命令替换。私有材料内容在 Designer setup 完成后才进入工具轮 prompt，setup 不接触材料文本；原生状态仅显示来源类别/覆盖和数量，取消引用不等于历史物理删除。已有设计草稿的临时参考不进入长期偏好及跨轮摘要。独立撤销历史原始输入、跨多个引用集、自动上传仍非本片范围。验收以最新 CI 和隔离环境为准。

## Designer 调度与输入预算（Runtime/2）

真实旧执行 e1136fe9-2be5-46e5-8d9e-3ed42108af2c 因 setup 后两次衣橱搜索而耗尽 16000 文本 token（3506+4486+4562+3930=16484），无错误提交。新 Run 固定执行策略 designer-agent-runtime/2；旧已固定 v1 的恢复语义不改。对完整且 <=12 件的候选快照、明确当天室内设计，setup 后枚举少量满足既有 plan/季节/场合的候选位置集（非验证、无额外 DB 查询），优先执行真实 validate_outfit；无候选、缺失快照、天气/日期/旅行等需求保留证据路径。拒绝后仍允许在预算内修正。正式提交继续重新检查衣橱可用性、保留/锁定/替换范围及天气证据，不直接提交预检结果。调度依据实际输入 token 使用与逻辑请求大小估算下一轮输入成本，保护剩余输出；最终轮不重复发送工具定义，紧凑化工具消息，固定 16000 token/5 轮上限不增加。估算非精确 tokenizer，账本仍记录实际消耗。专项覆盖新旧策略、候选不足、局部调整、天气、预算及恢复；真实多轮验收仍以实际结果为准。

### 局部修改范围修复

真实首轮 97e9ca1b-29ee-4a99-9791-9ee47a711fab 已成功：一次视觉 + setup/validate/final 三轮，10823 文本 token，提交 3 件衣物。第二轮原请求 1b22f786-b2bd-4083-b117-8d5f9d4996a3 曾因跨逗号的换装动词错误授权上衣、鞋子，触发范围冲突；未修改 draft、未重调视觉。新 v2 范围解析限定在指令分句内，识别联合保留槽位，真实矛盾继续拒绝。setup 最多初次 + 一次修复轮，失败返回 design_setup_rejected，不猜测、不改 brief、不再耗尽整个预算。旧 v1 保持原解析。0b863d3 隔离环境真实续轮 6a4f81d1-8db3-445f-b48e-4edc909424c2 已完成：仅将黑裤替换为蓝裤，上衣/鞋子 ID 精确保持；design revision 2→3；沿用原素材，新增视觉调用 0；setup/validate/final 三轮，11294 文本 token。真实首轮与续轮均提交 3 件核实衣物。0b863d3 恢复专项 276 passed，Ruff/Mypy/迁移/契约通过；全量 CI 尚待确认。iOS bdf4c16 新增范围失败可操作提示，App 44/44 本机通过。未修改正式环境。

## 双图比较与迭代设计

新增 aidrobe.ask_multi_image_materials/1，ENABLE_DURABLE_ASK_MULTI_IMAGE_MATERIALS 默认关闭，依赖原图片/文本能力。当前轮最多 2 张不同 JPEG/PNG 与文档合计 3 份，每图 <=96 KiB / 1024 px，两图合计 <=144 KiB；仍校验原 256 KiB 请求上限和原文本容量。客户端按文档在前、照片选取顺序在后显示及发送素材编号。既有视觉账本迁移 0077 将唯一键扩展为 (tenant_id,tool_execution_id,material_sha256)，旧单图回执不迁移内容；禁止带多图回执降级为单图唯一键。每图独立顺序调用/校验/计费；后续恢复仅复用对应摘要的已确认回执，素材保留复用需精确匹配所有摘要、同一 Thread 及有效 source，缺少/损坏任一回执或任一图不可用时拒绝整个比较，不将另一张图当成它。不增加模型文本预算或数据库表，不自动学习偏好。公开 reference_comparison 仅显示两来源编号与可用服饰类别、配色、风格、正式程度，精确交集由代码派生，不作美学评分、身份推断或声称真实持有图中衣物；文档冲突由模型依据本轮用户要求及事实解释。已有候选搭配的独立校验、范围及会话保留/替换/移除规则保持。独立多引用集、视觉像素级编辑、全版式文档仍不在范围。新增单元、实际 DB 回执恢复及旧新范围兼容测试。真实多图验收及新 CI 尚待完成。

## 大衣橱候选调度（Runtime/3）

新 Durable Run 固定 designer-agent-runtime/3，v1/v2 恢复语义保持。明确当天室内、未聚焦某件衣物、非旅行且 >12 件候选时，从现有同租户衣橱 SQL 池（每类别最多 40）优先季节及用户文字的颜色线索，再按类别/颜色分层和稳定顺序抽取最多 18 件，当前及锁定衣物优先保留。颜色词只用于软排序，不赋予修改或选用权限。按 top+bottom+shoes / dress+shoes 以及可选 outerwear 形状枚举，最多 2048 个组合尝试，沿用任务计划与季节/场合规则选出最多 4 组多样候选；预筛不等于验证，不声称穷尽整个衣橱。模型在剩余预算充分时允许一个补充检索轮（最多一次成功衣橱检索），优先复用已提供位置，最终仍需真实 validate_outfit；两个可比方案走原有独立校验和 selected_comparison。没有候选或未满足窄范围优化条件时保留原有天气/搜索/验证路径。不增加 16000 文本 token 或 5 轮上限。

恢复：v3 Designer 初始候选顺序稳定，私有检查点记录原候选 ID 和实际提示属性的摘要；后续工具回执摘要同时包含私有位置映射。已完成回执在恢复时必须完全一致，不一致则拒绝恢复，不修改旧回执或把另一件外观相似的衣物当成原位置。无新数据库表/迁移。公开 candidate_shortlist 仅给出抽样数、预筛组数。新增单元、346 件 PostgreSQL 真实衣橱夹具、两候选验证、预算调度和恢复一致性回归；CI 和真实大衣橱联测待确认。

## 素材生命周期：按原始输入撤销

0078_ask_material_revocation 为既有 agent_runs 增加 material_revoked_at，保留原 Run、原已生成回答和账本，不复制材料或新建素材库。禁止带撤销记录降级。aidrobe.ask_material_lifecycle/1 随现有素材 scope 能力开启。新 GET /platform/v1/aidrobe/threads/{thread_id}/materials/history 每页最多 20 条，按原始输入 Run 时间及 ID 排序，仅返回输入 ID、时间、图片/文档份数、当前引用标志和撤销/重置状态，不返回原文、原图、文件名、摘要或隐式重用权限。只有当前绑定会话的明确 precondition、已确认 commit 或当前来源指针证明归属；未建立会话关联的失败源不纳入管理。POST .../materials/revoke 使用精确 input_run_id 与 Thread generation，复用 User/Thread 锁，存在非终态 Run 时拒绝，重复撤销幂等，只解除恰好匹配的当前来源，不影响更新的来源，不创建 Ask/Provider 请求。原输入与 revision resume 都必须检查撤销及记忆重置截止时间，最终提交亦复用已有 User reset fence。直接清除记忆/删除会话后不可通过历史入口绕过；重新绑定的 Thread 不泄露旧会话材料。撤销不是原件物理删除，已生成历史回答、用户自行输入的文字和既有设计保留；尚无独立历史原件预览/下载或归档物理删除。新 CI 与真实隔离验收待确认。

## 分支收口记录

2026-12-13：Backend 63d2591 全量 2726 passed / 16 skipped，12/12 CI。以精确远端 head 祖先核对为依据，已关闭被 #249 完整吸收的 #234、#236–245、#248（12 个旧 PR），原始远端分支/提交仍保留；不再在这些 PR 开发。#233、#235、#246、#247 独立保留。iOS 仍由 #53 汇总，待其全量 CI。

## 分支收口约束

旧堆叠 PR 在汇总 PR 完整 CI 通过并核对所有提交已覆盖前保留；只删除可证明是当前线祖先、没有独立改动、未被 worktree 占用的本地重复引用。不得强制删除脏 worktree、远端未验收分支、无关功能线。归档历史文档，不重复维护开发状态。
