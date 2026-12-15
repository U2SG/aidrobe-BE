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

## 整体体验验收：缺失关键天气依据（Runtime/4）

前置版本 ae407db：全量 2851 passed / 16 skipped、恢复专项 299 passed、12/12 CI；iOS 3744290 全绿。真实隔离环境（weather_provider=none）复杂请求 Run 50491f65-0f75-441f-92c7-d4a9947d2ff4：明天北京户外正式商务，明确根据实际天气。旧 v3 setup 后天气不可用仍反复检索/验证，4 轮 15385 tokens，业务仅保存条件，无搭配；回复未说明缺失天气。

新 v4 继承 v3 候选身份与恢复围栏。对当前用户明确要求实际天气/预报且无条件式退让的 Designer 请求，成功 setup 返回 server-owned weather_required；下一轮只提供 get_weather，最多一次实际读取，要求与已确定目标日期一致。无法取得证据或模型不执行读取时结束本轮，保存已确认条件但不提交搭配，使用可操作的本地化天气缺失说明。真实天气获取成功时才允许天气相关验证；按已有输入成本估计为校验/回答保留预算。不放宽衣物、场合、天气、局部修改或素材权限，不增 Token 上限，不引入天气供应商或虚构天气。既有 v1-v3 仍按其固定策略恢复。当前采用保守的明确天气请求识别，不保证识别所有自然语言隐含需求；用户提供/假设条件和明确允许无天气的请求保留原咨询路径。新增失败、成功、模型跳过、同轮多次请求、恢复与实际天气验证回归。新 CI、真实复验待确认。

## 整体体验验收：天气敏感建议的事实边界（Runtime/5）

Runtime/4 f9c4601 完整 CI 通过。真实隔离环境首次天气不可用请求 37f778cb-1e03-48f6-8d98-be66e5a75c1d：2 轮 6638 token、明确反馈缺失依据，不提交新搭配；真实续问 a09b55fc-b4ec-4a53-8774-8ded08ae92f5（用户提供假设 4 度、无雨，不查天气）3 轮 11764 token，提交白棉上衣/黑羊毛下装/藏蓝羊毛外套/黑皮鞋，设计 revision 2→3。但模型自由文本过度保证温度适应性及概括材质。

Runtime/5 继承 v4 天气证据门槛、候选身份和回执恢复；旧固定 v1–v4 语义不变。新增天气/物理性能相关的已验证 Designer outfit 事实描述分支：模型仍选款、生成并校验候选及备选，服务端按最终选中衣物重新读取的已记录属性（受控色彩/材质/类别）、实际场合检查、已重核比较的正式程度方向和选中方案天气校验状态生成最终文字。不渲染原模型自由文本中的保暖、防水、体感或其他未确认单品断言；不声称材质标签是纺织品检测。仅命中天气/物理性能相关的当前/设计目标或已读取天气的完整搭配，普通风格设计仍保留原回答；不对所有通用自然语言承诺提供证明，条件识别不是完整语义分类。若天气敏感且有材料风格比较，保留原结构化比较证据，但这一路径的自然语言解释有所收敛。公开 outfit_limits 仅一个严格布尔 weather_checked，不包括温度保证、用户位置、原文或模型思考。实际天气条件来源不可用时仍走 v4 拒绝路径；不增加 Token 预算或新模型调用，不增加 DB 迁移。新增纯函数、真实 PostgreSQL 提交边界、普通风格回归及公开证据测试。最新 CI 与真实复验待确认。

### 明确单日日期的事实边界（Runtime/6）

Runtime/5 真实隔离联测首轮 27853edb-872a-407e-bb17-99587d8277b1 和续轮 6043192a-74aa-4e78-a05a-b52010a5f6ec 均完成提交。后者选择黑羊毛连衣裙、藏蓝羊毛外套、黑皮鞋，3 轮 12205 tokens，文本基于已验证实际单品、明确未核实天气及实物性能，不保证 4 度舒适。另发现用户明确“明天”却被模型在 setup 写为当天 2026-12-14，属于真实日期错误。Runtime/6 按原始输入 Run 创建时刻和用户时区解析单一无歧义的今天/明天/后天及 ISO 日期（不是完整自然语言日期解析器）。服务端先固定目标日期、进入已存在的验证路径；setup 的 when 或新 goal/notes 中的 ISO 日期不得矛盾，失败可走原一次修正；已过去的请求日期拒绝并提示重新指定。恢复时私有候选摘要包含实际本地日和权威日期，变化则 fail closed，不重新解释旧 relative date。多日/旅行、引用例句、多个冲突日期仍保留原理解流程；没有扩大旅行功能。无数据库迁移。新增单日解析/实际入库 date 约束回归；Runtime/6 初次实测 b316aaf 首轮 937ff4d1-6c95-4cdc-b08f-a10915586250 已正确固定 2026-12-15；续轮 6fd21983-5f46-4a12-b832-a143fb3671fa 两次给出正确但不在原工具 schema 的 target_date 字段而拒绝，原 draft 未变更。未发布 v6 在有权威日期时允许可选 target_date 精确回显，仍拒绝冲突日期/when/goal，不开放其他额外字段；原 v1–v5 工具 schema 不变，已有回执差异恢复仍 fail closed。最新真实复验和 CI 待确认。

## 复杂旅行场景：既有行李规划收口

旅行继续使用现有 /v1/packing-lists、规则规划器及对话历史，不新增 API schema、模型调用或平行数据模型。旧镜像实际复现 4度、无雨 被解释为 18°C/0.8 rain。修复显式单温度（C/F、零下）和常见否定雨/温度表达，矛盾或温度范围不猜测；内部粗略值仅用于排序。区分实际目的地逐日预报覆盖、用户提示及缺失数据；天气获取并发最多 4、单次 5s、总 15s。雨天鞋/外套提醒不再从颜色/类别断言防水，保暖透气同样未实测。明确 departure_date 时每天仅筛该日合季候选（既有北半球季节规则）；缺失日继续检查后续日期，部分方案保留并标注缺口。已保存设计目标日在行程内时绑定该日，场合不匹配拒绝；目标日不在行程中仍保留原第一匹配场合复用机制。PATCH 在行李行锁下校验新增自有可穿衣物、天数、允许场合和重复项；实际选择变化清除陈旧计划，勾选保留原快照。对话读取已保存清单时显示日期及未安排日，不启动模型。历史已生成计划不批量改写。多目的地、同日多场合优化及南半球气候不在本轮范围。新 CI 和隔离 API 验收待确认。

## 发布前收口（2026-12-14）

进入收口基线：BE 4c94410 全量 2911 passed / 16 skipped、恢复专项 389 passed、12/12 CI；iOS 89ad1f2 2/2 CI、App 51/51、真实 UI 1/1（94.673s）。两端无远端合并冲突。真实连续设计 Run 57AF0C0A-7D86-44DA-9F77-E33F748E91BC 三轮 13408 tokens，revision 3→4，仅替换上衣且保留原三日行李。停止扩张功能。对抗性审查发现生产旧 Ask flag 会在 Temporal worker 未部署时宣传 Durable 能力；增加独立生产默认关闭的 ENABLE_DURABLE_RUNTIME（dev/test 不变），未开启时不接受新公共 Ask/observe/standard Run，旧幂等 acceptance、读/重放/取消不受影响。生产需有已配置 provider route 才宣传 Ask。新门槛不等于运行健康，启停需排空并验证完整执行链。发布顺序、迁移不可安全降级边界、隐私、功能开关及分支保留见 [发布操作手册](integration/DURABLE_RELEASE_RUNBOOK.md)。未合并、未发布；最新提交须重新核对 CI。

## 本机实际使用反馈：问问的旅行任务分流与语气（Runtime/7）

真实自用账号两次失败：2026-12-14 06:44 UTC，用户「我打算下周去苏州玩一圈，去5天吧，帮我打包一份衣物」消耗 20817 tokens；接续「就是旅游啊」消耗 16438，均 budget_exhausted、未生成清单、无选中单品。两次差评已按原 AskSession 落库，未出现新的负面衣物偏好。历史同账号成功结果亦非稳定：11/19 两日苏州设计成功花费 25521/30840，另有多次 deadline_exceeded/unverified_outfit；12/05 外套成功花费31900，亦有失败。以前验证重点是单套设计和显式行李 API，并非自然聊天首次成功率。新 Runtime/7 保留 v1–v6 固定策略，明确单目的地多日打包请求在单套工具循环前交已有规划器（0 LLM token）；只在已启用会话、Designer 和 planner 的原生 Durable 入口生效。短确认/重试查找同会话连续已完成用户/助手对，不越过其他主题或 memory reset；明确目标日期、或下周一作为披露的草稿假设；未知或冲突的日期/复杂约束需确认，不默默忽略。沿用真实衣橱、天气覆盖、已存偏好，允许部分日搭配并展示缺口。草稿准备后使用现有 User/Thread/会话提交围栏和归属/可穿/季节复查，保留原历史搭配，不产生重复清单。问问自然伙伴语气仅随新策略开启，闲聊不强制推荐，失败解释具体限制，不虚构验证。失败与清单回答的差评标为 response_quality，完全隔离衣物及偏好学习。普通 Ask 也使用已有实测输入 token 估计，避免明显超预算重复调用；估计并非硬 tokenizer 上限。新增真实话术、连续失败历史、零 provider、反馈归属及预算回归。最新 CI 和本机联测待确认。

## 统一问问 Agent：本轮按需激活能力（Runtime/8）

用户明确要求普通 Ask 和 Designer 不应成为产品模式。上一版 682168d 全量 CI 12/12、恢复 405/405。当前发现：历史 brief 自动触发 designing，导致每次闲聊/衣物查询强制 setup，普通回复仍可能保存 brief 或覆盖 last_outfit。Runtime/8 不添加单独分类模型，也不继续扩展场景关键词：在符合既有 Durable Ask / Designer / conversation / tool 能力开关的隐式原生文字轮次中提供可选设计 setup。模型可以直接 general、查询/单品建议、读取天气；只有实际调用 update_design_brief 才激活原 Designer 计划、天气证据、候选与校验调度。准备历史设计状态不等于进入设计；未激活时旧日期/场合/排除项不限制查询，明确单品请求保留轻量通道。验证前不得输出完整 outfit；普通轮次保留既有 revision、last_outfit、active_constraints，并支持显式偏好写入及 response_quality 反馈。已激活且完整核实的搭配走原 save_draft；显式天气缺失仍可保存已接受设计条件；其他未核实的试探不修改旧设计。原设计 ID、版本、锁定规则及行李草稿不变。可选 setup 及候选/brief/版本身份随原有回执重建，历史 v1-v7 策略不变。测试涵盖首轮自然设计、闲聊、查询曾排除衣物、长期偏好、旅行及局部修改在同一 Thread 切换，以及真实 provider-wire 调度模拟与 read recovery。不新增数据库迁移、公开工具协议或客户端模式。本切片不声称任意工具组合全覆盖；显式旧 API、素材引用及完整购物能力仍走已有机制，后续统一扩展需单独验收。最新 CI 与真实模型测试待确认。

## 分支收口记录

2026-12-13：Backend 63d2591 全量 2726 passed / 16 skipped，12/12 CI。以精确远端 head 祖先核对为依据，已关闭被 #249 完整吸收的 #234、#236–245、#248（12 个旧 PR），原始远端分支/提交仍保留；不再在这些 PR 开发。#233、#235、#246、#247 独立保留。iOS 仍由 #53 汇总，待其全量 CI。

## 分支收口约束

旧堆叠 PR 在汇总 PR 完整 CI 通过并核对所有提交已覆盖前保留；只删除可证明是当前线祖先、没有独立改动、未被 worktree 占用的本地重复引用。不得强制删除脏 worktree、远端未验收分支、无关功能线。归档历史文档，不重复维护开发状态。

## 真实响应质量与过程优化（Runtime/10）

b6aa78f / Runtime/9 与旧 Runtime/8 使用同一 Qwen3.8 Flash 的隔离实测：闲聊由 2 次、7272 tokens、4.412s 降为 1 次、2161 tokens、2.658s，但首次室内通勤设计因模型误填 change_positions 及 preference_overrides 中的 polarity/evidence_text，两次 setup 后 design_setup_rejected（5918 tokens / 4.454s），未提交搭配。Runtime/10 仅调整新 Run 的设计工具暴露：无当前搭配时不提供 change_positions/redesign_all；有当前搭配时将候选旧位置限定为真实 source positions，仍由原域校验判定修改范围。明确普通场合、颜色及目标属于 goal/scene/notes；临时覆盖只用于用户明确要求的已存偏好例外。长期偏好继续通过 stated_preferences，禁止把额外字段静默丢弃或跳过校验。旧 Runtime/9 及更早的执行策略保持原工具契约；不增加模型轮次或预算。新增真实 DB 混合会话回归覆盖工具形状和错误参数拒绝。新 CI、真实完整会话验收待确认。

## 搭配图故障收口与 Gemini 候选接入（2026-12-14）

本机真实账号两个 generated outfit_board Run 因 OpenAI images/edits 401，三次尝试分别约 400s / 438s 后 dead；实际每次 HTTP 失败只需约 2–4s，60s/300s 退避和 30s 队列轮询放大等待。修复：已确认 401/403 立即终止当前任务；429/503 保留有限重试；兼容历史 auth failure 的读取状态；逐阶段记录参考图、生成、原照审核、鞋子审核和上传耗时；客户端显示真实排队/生成/失败，不删旧搭配。新增独立 OUTFIT_IMAGE_PROVIDER 默认 openai，Gemini Flash Image/Pro Image 可选，1K 默认，复用同一 prompt、原始参考和既有 Qwen 保真度审核，任务快照固定 provider/model/size，拒绝配置漂移，不自动跨 provider 重试；单品抠图、文字模型、已审核旧图不变。Gemini key 读取与账号权限查询命令被安全检查拦截；未读取密钥、未联测真实 Gemini 生成、未切换本机自用环境，真实耗时与质量尚未知。用模拟 HTTP 和 DB 回归验证契约；不能把 mock 当作真实生图。Runtime/10 f1e7c2f 最新 12/12 CI；真实混合对话 7/7 完成，闲聊 2.418s/2157 token，搭配 6.187s/7573，续聊 2.692s/2481，查询 3.331s/6764，偏好 4.112s/6691，旅行 0.255s/0，局部修改 9.268s/14786。蓝色偏好确实写入，设计版本仅 0→1→2，局部只换上衣；偏好轮有多余搜索，局部修改两次参数修复、语义舒适性仍有未核实表述，仍需质量优化。当前 Gemini 适配和失败修复的最新 CI 待确认，不得称已上线。


## 2026-12-14 — 本机模型切换与 Runtime/11

- 本机自用 API / Durable Worker 已切换为 Qwen4-35B-A3B，运行已通过 12/12 CI 的 5d14810；四个服务运行正常，数据库和 Redis readiness 正常。切换前数据计数一致，保留原容器和数据库备份。
- Gemini 适配代码已在 5d14810，仍未启用；旧 OpenAI 生图凭据不可用问题没有宣称解决。OA.rtf 读取/验证命令被安全检查拦截，未将其中的凭据配置到任何环境；不得绕过检查或输出密钥。GPT 对照仍缺真实验收数据。隔离环境最后确认是 Qwen4-Max，未切换为本机自用环境。
- Runtime/11 (c8f96ca) 仅对明确不聊穿搭/记住即可的无混合请求缩减工具权限、衣橱上下文和响应契约，保留近期消息与偏好校验；其他任务保留原设计及天气证据验证。精简日期和备选搭配参数提示，禁止把衣物材质推断成实际舒适性。旧 Runtime/10 及历史 Run 的策略仍兼容。
- Runtime/11 已提交，未部署自用；完整 CI 和同条件实际模型测试通过后再切换。c8f96ca 初次 CI 发现一处 E501，已修正行宽，语义不变。


## Runtime/12 — exact wardrobe facts, no provider for simple record lookup

Runtime/11 3010442 已通过 12/12 CI（2974 passed / 16 skipped，恢复 428/428）。
同 Qwen4-35B-A3B / 相同六件测试衣橱重新执行七轮：聊天 2.982s/572 token，新设计
7.841s/7807，续聊 3.670s/2476，查询 6.446s/4356，记忆 2.937s/952，
旅行 0.293s/0，局部换装 6.635s/8906。蓝色偏好真实落库且修改只替换上衣。
但查询文字称蓝色羊毛上衣，实际引用藏蓝外套，必须视为业务失败，不能以
completed/committed 代替质量验收。首次设计仍含未经测量的穿着感受描述。
Runtime/12 新 Run 对完整、无混合任务、指定主色/材质/类别的事实查询按确定性语法进入
同租户 DB 查询，匹配文本和引用统一由真实记录构成。只查询未删除的记录，
可穿卡片排除 no_longer_fits；不存在匹配记录时只说明记录中未找到。
保持现有 User→Conversation 提交围栏、请求幂等、零 token 账本、原会话历史，
不覆盖设计、不写偏好，反馈属于回答质量。模糊、复合或未支持的语言仍走 Agent。
复用现有 evidence 活动；不新增 schema 或 API。Runtime/11 及以前恢复保持原策略。
新增 parser 与真实数据库混合会话测试，含错误类别、材质、其他账号和软删除诱饵。
当前修改待完整 CI 及真实 Qwen4 复验；本机自用仍为 5d14810。


## Runtime/13 — verified outfit facts and natural change narration

Runtime/12 3a73933 12/12 CI 已全部通过。真实错引复测：蓝色羊毛上衣 0.821s、红色不存在上衣 0.438s，
均 0 provider calls / 0 tokens，卡片 ID 正确、原搭配 revision 2 和旅行清单不变。
Runtime/13 仅针对统一文字 Ask 完整已验证搭配：普通搭配从已选真实记录生成事实文案，
新建、单槽换装、增件、保持旧搭配按实际 ID 差异表达；配色根据已知主色，
颜色偏好根据有效记忆，比较只引用已核实正式度证据。未知材质不编造，
不保证实穿舒适、保暖、透气或拥有未选配饰。天气相关搭配保留既有事实与限制说明；
普通聊天、单品建议、旧显式 Designer API、素材路径不受此改动影响。
模型仍选择真实组合及备选，不增加模型轮次、数据库或公开协议。
代价是普通完整搭配的自由文字理由改为证据驱动文案，需要真实验收自然度。
v1–v12 固定策略保持；新增普通场景对抗性文案、局部修改、增件、未知属性、偏好和比较回归。
最新完整 CI 与真实模型联测通过之前不切换本机自用版。

## Runtime/14 — model-owned narration and advisory casual style

Runtime/13 0310d6b confirmed CI 12/12 and installed iOS 2c8a8be (local build 2026121401).
Expanded isolated 12-piece fixture (report /tmp/aidrobe-runtime13-expanded-20261214.json):
first weekend indoor casual design 18.691s/13700 tokens, three validations rejected on occasion;
the following add/remove requests had no committed baseline. The desired pieces have mean
recorded formality 41.67 against the hard casual threshold 40. Mixed query references and
green positive / blue negative explicit preference rows were confirmed. Weather was unavailable
and honestly disclosed. This is not a passing acceptance baseline.

New Runtime/14 keeps previous policy snapshots intact. In implicit ordinary Ask, casual formality
is advisory evidence rather than a hard rejection; formal occasion, owned/wearable rows,
completeness, season, weather, task-plan scope, final rechecks and receipt identity remain enforced.
Complete bounded indoor snapshots can probe the accepted future date using the existing ranked
candidate generator; sampled closets keep the previous date gate. This is not approval.
For ordinary verified outfits, the provider may write its own natural prose using verified position
markers for garment names; the server resolves those markers from the final checked rows.
Invalid/missing markers and recognizable unsupported performance claims retain the previous
safe description. This is a limited grounding contract, not semantic verification of free prose;
measure natural narration use and actual quality before deployment. Climate-sensitive descriptions
retain existing safeguards. No extra provider or database schema. No new canned occasion failures.
Candidate code and tests require CI, then isolated fresh-sample acceptance. Not deployed.

## Runtime/15 — collect an explicit packing itinerary across consecutive turns

Real local account (read-only evidence, 2026-12-14): “我要出门旅游，帮我打个包吧”
ended unverified_outfit (8785 tokens); “我要去苏州，3天，后天出发，晚上到”
ended budget_exhausted (15113 tokens). Neither was routed into the packing planner.
Root cause: literal packing gate missed the first colloquial request, and the old route
only inherited short confirmations, not itinerary fields.

New Runtime/15 extends the existing rule-planner entry, not a second agent or memory store.
Explicit packing paraphrases create a conversation-local pending itinerary; date, city,
duration and arrival period may be supplied in successive bounded itinerary-only replies.
Only consecutive completed pairs for the same owner/conversation after reset are eligible.
Earlier failed turns may be recovered from their own user messages, not assistant claims.
Relative dates use the local day of the turn supplying the date; retries do not rebase.
Completed trip retries reuse the existing list. General chat, mixed/unsupported clauses
and complex packing constraints do not silently become a new itinerary. Current supported
follow-up grammar is deliberately limited; a general typed packing tool for the model
remains future work. The packing planner retains existing weather, ownership, season,
commit and idempotency checks. Arrival period is acknowledged; daily planner still uses
departure day as day one. No schema/contract migration or additional provider calls.
The packing clarification and factual list summary remain deterministic UI copy, distinct
from Runtime/14's model narration; no new canned failure response was introduced.

Regression coverage uses the exact two-turn failure and recovery from historical failed turns,
checks actual saved daily outfits, unchanged design revision and zero provider requests.
CI and isolated real acceptance required before local-account deployment.

## Runtime/16 — quality-first execution budget and useful validation progress

Runtime/15 Backend 8097312 passed 12/12 CI; iOS e6d3c2b passed 2/2 CI.
Isolated acceptance: the two-turn Suzhou packing request saved a real 3-day
list with five distinct wardrobe pieces, zero text-model tokens; retry reused
the same list. The ordinary indoor outfit matched all three requested IDs.
Adding the named brown cotton outerwear still failed: four provider rounds,
15489 tokens (14550 prompt / 939 completion), three equivalent scope rejections.
The source parser did not recognize the garment adjectives between add and coat.

Runtime/16 pins a quality-first budget for new Durable Runs. Unlimited dev
uses 32K–64K according to complexity, normally eight rounds, up to 4096 output
tokens per round, and at least 90s total deadline. Existing operator settings
and explicit Durable overrides are respected; guarded environments retain their
configured limits and quota admission uses the actual pinned ceiling. Old
policy snapshots retain their prior execution semantics. Budget is permission
to use resources, not a target. Do not truncate the user's evidence for cost.
The measured input estimator reserves a final answer before another optional
tool round. It is approximate, not a tokenizer or a guarantee against all
provider/time failures. Forced tool rounds no longer have 512/1024 output caps
under the new policy. No extra parallel memory store or provider route.

Equivalent primary validation rejections (order-independent garment positions,
same other parameters and failure, no new evidence) request a final useful
answer rather than another identical check. The check is derived from replayed
receipts/trace, not a second journal; changed candidates and genuinely new
evidence remain eligible. This does not bypass final domain verification.
Scoped optional-layer add/remove now supports descriptive garment names and
retains original IDs; removal cannot silently replace the layer. Existing
locks, revision, ownership, weather, season and completeness remain enforced.
Only clear supported layer edits are handled by this narrow authorization;
general natural-language mixed modifications remain a further design issue.
Validated tool results expose the actual kept/added/removed positions to
support natural narration; these are not permission to invent other items.

Regression coverage: policy snapshots/guarded overrides; repeated rejection
including checkpoint recovery; distinct candidate repair; final budget reserve;
named layer addition and removal, exact IDs, denied unauthorized replacement,
unchanged saved trip. No migration or public contract change. Latest CI and
fresh isolated paid-provider acceptance are required before personal deployment.

## Runtime/17 — verified selection, independent natural narration

Runtime/16 868acc9 completed 12/12 CI. Real isolated Runtime/16 design/add/remove
accepted all exact requested IDs in one conversation, revisions 0->1->2->3,
with 8902/9547/9588 tokens and 8.77/10.07/6.60s. The first two answers
still appeared to use the deterministic factual fallback.

The new Runtime/17 removes contradictory natural-name vs reference-marker
instructions from the unified outfit response contract. Only ordinary
implicit outfit narration uses the checked-name protocol; general replies
and individual item advice retain natural names. Existing climate-evidence
descriptions remain conservative. The model is responsible for its own
styling judgment, explanation and tone rather than repeating the cards.

When the exact selected set is already verified, an opted-in receipt can
trigger one prose-only repair within the same pinned Run/deadline/budget.
The original selection and all structured business/preference fields remain
fixed; a repair cannot dispatch another tool or swap even a verified
alternative. If repair fails, the original selection stays subject to
normal final domain rechecks and the factual fallback. Private final
checkpoints store only the checked positions, no provider prose; recovery
revalidates the selection against replayed receipts before regenerating
narration. No schema migration or public wire contract change.
A narration_source field in the saved private Ask context distinguishes
provider narration, verified fallback, and climate description. This
measures actual user-visible behavior; marker validation still does not
prove the truth of arbitrary model prose. No claim that natural-language
scope planning or all factual narration is solved.

CI coverage: marker diagnostics, bilingual contract, normal no-extra-round
response, failed/altered/malformed/tool-calling repair, recovery with an
alternative selection, and prior Runtime/16 regressions. Fresh real
acceptance required; preserve self-use deployment until release gates pass.

## Runtime/18 — compose scoped edits and supply verified styling evidence

Runtime/17 d6bb432 passed all 12 CI checks. Real isolated acceptance completed
five conversational tasks: four outfits, all exact requested IDs on the three
specified edits; an open-ended look and a non-mutating chat. Three of four
outfits used provider narration, one retained the factual fallback.
Repeated labels, overconfident fit/body claims and unselected garment advice
were still visible. Open-ended design required six calls and 28.94s.

Runtime/18 composes independently authorized replacement clauses with one
optional outerwear addition or removal. It retains the pinned source IDs,
locked and preserved slots, explicit exclusions, required replacement slots,
and existing commit/replay checks. The model still chooses the actual garment
set. This extends clear compound requests, not arbitrary ambiguous semantic
planning. Old policies retain the original parser and receipts.

The provider-facing checked receipt now includes the recorded palette,
materials, known fit intent/status, canonical style tags, formality, and
rendered garment labels for the exact selected set. Unknown attributes remain
null/empty, not inferred; garment construction, actual comfort and body
proportions are not established. Alternative evidence stays associated with
its own verified set. The model makes its own aesthetic judgment, not a fixed
beauty score. Narration repair detects adjacent duplicate garment labels and
attributes using the actual checked names. This is a bounded formatting and
grounding check, not semantic proof of all prose. The factual fallback now
describes a verified removal accurately even if no new garment was added.
No migration, public wire-contract change, additional tool authority or budget
reduction. Add unit and durable regressions for combined edits, contradictory
preservation, unknown evidence, duplicate labels, and removal narration.
Latest CI and isolated real-provider acceptance remain the release gates.

## Runtime/19 — bounded autonomous completion of unfinished outfits

Runtime/18 real isolated acceptance recorded one initial premature outfit
answer (4516 tokens, no tools, no committed styling revision), followed by
a successful retry and two exact compound edits. The first failure was not
a budget problem: the model returned outfit JSON without the required setup
or validation. Do not require the user to repeat the same request.

Runtime/19 recognizes a structurally valid outfit proposal before successful
verification as an unfinished operation, not a final answer. For unified
optional design only, and only when the required capability was actually
offered, there is one bounded execution continuation per Run. Before
activation the model must reconsider the original request with the same
allowed capabilities; setup remains optional, and a genuine general/partial
answer or clarification may finish without a write. After activation,
the next required weather or validation tool is selected by the existing
scheduler, subject to its original scope and rejection rules. No automatic
approval of a proposed position list, extra authority, fresh Ask, or
budget expansion. The policy requires sufficient remaining rounds and
estimated token headroom; actual usage and timeout still bind. Repeated
premature outfit finals fail closed, as do unavailable required weather
or exhausted resources. General replies do not trigger a continuation.

The existing private provider ledger records a categorical continuation
stage plus offered tool names, never the rejected prose or proposal. Recovery
recognizes that checkpoint before a true terminal response, rebuilds from
the pinned original request and actual tool receipts, and permits at most
one corrective dispatch; no additional persistence table or wire contract
change. The native Responses codec continues the same stored chain.
Existing Runtime/18 receipts and execution behavior remain unchanged.
Unit regressions cover skipped setup, skipped verification/weather,
interrupted checkpoint recovery, no second correction, budget/round limits,
normal chat, read-only tools and native Responses continuation. Full CI
and isolated real-provider acceptance remain release gates. This does
not repair every possible semantic error or authorize changes inferred
solely from an ambiguous user message.


Runtime/19 validation follow-up: the initial recovery CI failures were in a
test-only serialization assertion (UUID in an in-memory receipt record), not
the corrective execution. The four interruption variants reached the same
verified result without replaying paid requests. Scope the assertion to the
actual persisted assistant-message JSON. The existing Designer CI job now
runs targeted Ask tool-loop and durable-commit regressions, including native
Responses continuation and the real Qwen adapter with an injected HTTP
response and PostgreSQL-backed receipt/commit checks. Both the uninterrupted
and interrupted first-response scenarios verify exact item ownership,
one committed styling revision, four provider receipts, and 5200 charged
tokens. This focused check passed on 11bc5c7; the final lint-only correction
must still pass the complete CI. Runtime code remains identical to the
isolated real-provider acceptance on 88d6da4 (three consecutive exact
selections, no naturally occurring skipped-tool response).
