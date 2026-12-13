# 衣然 Agent / AG UI：唯一开发入口

状态：统一开发线，尚未合入 main，尚未发布。旧分支名和旧验收报告仅表示历史来源，不是继续开发入口。

- Backend: `feat/ask-thinking-process`，worktree `.claude/worktrees/ask-thinking-process`
- iOS: `feat/ask-execution-details`，worktree `.worktrees/ask-execution-details`
- Backend 当前迁移：0074_memory_correction_semantics（后续以本分支 Alembic head 为准）。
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

复用当前 Thread 的 AG-UI document/data content part，支持 text/plain、text/markdown、text/csv。材料总量不超过 16 KiB、6000 字符、3 份；需同时有 1–2000 字符用户问题。服务端按材料摘要固定 Run，内容仅留在私有 Run 输入并用于当轮，不进入公开事件、跨轮摘要或长期偏好。历史只保存材料编号、类型、摘要和已准备份数。暂不支持已有 Designer 草稿的素材约束变更；图片、PDF、Word 和独立素材生命周期是后续切片，均不能静默忽略。ENABLE_DURABLE_ASK_TEXT_MATERIALS 默认关闭，由服务端 capability 公告。原有衣橱图片导入不受影响。

## 分支收口约束

旧堆叠 PR 在汇总 PR 完整 CI 通过并核对所有提交已覆盖前保留；只删除可证明是当前线祖先、没有独立改动、未被 worktree 占用的本地重复引用。不得强制删除脏 worktree、远端未验收分支、无关功能线。归档历史文档，不重复维护开发状态。
