# AI Work OS 总体架构补充：记忆管理与知识库

> 状态：架构规划（未实现、未排期确认）
> 版本日期：2026-12-16
> 本文补充 AI Work OS 的总体产品架构，不代表 Memory / Knowledge Base 已经存在于当前代码中。

## 1. 背景与目标

AI Work OS 已逐步具备项目管理、持久化对话、Master Agent 多轮编排、Worker 执行、审批、任务产物与 Diff、只读交付审查等能力。这些能力能够保存对话和执行事实，但不等于系统已经具备跨会话主动积累、检索和治理知识的能力。

后续需要补足两类不同资产：

- **Memory（记忆）**：经过提取和治理、可供 Agent 在后续工作中使用的长期上下文，例如用户偏好、项目约束、架构决策、历史问题及解决经验。
- **Knowledge Base（知识库）**：可管理、可索引、可检索、可追溯来源的资料集合，例如设计文档、规范、PDF、网页、代码说明和项目手册。

目标是让 Agent 在执行任务前获取适当上下文，在执行后提出可审核的知识沉淀，并使知识访问可追溯、可撤销、可隔离。

## 2. 产品边界：记忆不等于知识库

| 维度 | Memory | Knowledge Base |
|---|---|---|
| 核心用途 | 保存稳定、精炼、可操作的上下文 | 保存原始资料及其可检索表示 |
| 典型内容 | 偏好、约束、决策、经验、项目事实摘要 | Markdown、PDF、Word、网页、代码文档 |
| 写入方式 | Agent 提议、规则提取、用户确认或受控自动化 | 用户导入、项目同步、受控连接器 |
| 更新方式 | 合并、修订、过期、纠错、删除 | 新版本、重新解析、重新索引、归档 |
| 检索方式 | 按范围、标签、实体和语义召回少量记忆 | 全文、关键词、语义和混合检索 |
| 溯源要求 | 记录来源任务、对话或知识条目 | 保留文件、版本、页码 / 段落 / chunk 位置 |
| Agent 使用方式 | 作为精炼上下文注入或按需读取 | 作为检索证据，按需引用原文 |

原则：不把完整聊天记录直接复制成长期记忆；不把向量索引当作原始知识的唯一副本；不把模型生成的摘要伪装成用户确认的事实。

## 3. 总体模块关系

逻辑数据流：

1. User / Chat 向 Master Agent 提供当前请求。
2. Context Assembly 根据用户、项目、仓库和任务范围查询 Memory Service 与 Knowledge Base Service。
3. Memory Service 从结构化 Memory Store 返回少量长期上下文。
4. Knowledge Base Service 从原始文档、全文索引和可选向量索引返回带来源定位的证据。
5. Master Agent 将必要上下文用于规划；Worker 只获得任务所需的最小上下文。
6. 任务结束后，Post-task Knowledge Proposal 从任务事件、产物和用户确认的决策中提出候选记忆或知识更新。
7. 经规则检查或用户审核后，候选内容才写入 Memory 或 Knowledge Base。
8. Audit / Provenance 记录读取、创建、更新、确认、拒绝、撤销和删除。

逻辑模块：
- Memory Service：记忆 CRUD、检索、提取建议、去重合并、生命周期和权限检查。
- Knowledge Base Service：文档导入、解析、切片、索引、版本、检索、引用和删除。
- Context Assembly：在 Agent 每次运行前按任务、项目和用户范围组装有限上下文；记录使用了哪些记忆和知识来源。
- Post-task Knowledge Proposal：任务完成后生成候选记忆 / 文档更新建议，不直接把 Agent 输出无条件写入长期知识。
- Audit / Provenance：记录知识操作和使用轨迹。

## 4. 作用域与访问控制

首版按以下作用域设计：

- **User scope**：用户明确授权、跨项目可用的偏好与工作习惯。
- **Project scope**：仅当前项目可访问的技术栈、架构、约定、决策和经验。
- **Repository scope**：可选的仓库级资料与代码说明，必须隶属于已登记项目或明确授权的仓库。
- **Task / Conversation scope**：短期上下文和任务证据；默认不会自动升级为长期记忆。

访问规则：
- 项目记忆和项目知识默认不跨项目共享。
- User scope 只能保存适合跨项目使用、且有明确依据的信息；敏感信息不得自动提取。
- Agent 只能读取当前执行身份被授权的范围。
- 检索结果必须携带 scope、来源和权限判定；权限过滤在召回前执行，而不是只在提示词中提醒模型。
- 删除或撤销必须同步处理派生索引、缓存和引用关系，并留下审计记录。
- 当前系统是单一可信开发者本机试运行产品；设计可为未来多用户扩展留出 owner / ACL 字段，但不得宣称当前已具备 RBAC。

## 5. Memory 数据与生命周期（拟议）

建议核心实体 MemoryItem：
- id、scope_type、scope_id；
- category：preference、project_fact、decision、constraint、lesson、workflow；
- title、content；
- status：proposed、active、superseded、archived、rejected；
- confidence / importance（仅作为排序辅助，不代表事实真实性）；
- source_type、source_id、source_uri；
- created_at、updated_at、last_used_at、expires_at；
- supersedes_id（修订关系）。

MemoryEvent 记录提议、批准、读取、修订、合并、拒绝、归档、删除等事件。

生命周期：
1. 从任务总结、对话决策或用户明确指令中提出候选记忆。
2. 进行敏感信息过滤、作用域判定、冲突检测和重复检测。
3. 根据类别和风险决定自动保存、用户确认或拒绝；项目约束和架构决策优先要求可追溯来源。
4. 后续新证据可以修订旧记忆，但保留历史与 supersedes 关系。
5. 定期识别过期、低价值或冲突条目，提供审核而非静默覆盖。
6. 用户可以搜索、编辑、停用、归档和删除记忆，并查看来源与使用记录。

首版不应把原始思维链、隐藏推理、凭据、密码、API token 或其他敏感数据保存为记忆。

## 6. Knowledge Base 数据与处理流程（拟议）

建议核心实体：

### KnowledgeSource
- id、scope_type、scope_id；
- source_type：upload、repository、url、connector；
- display_name、canonical_uri、content_hash；
- version、status、ingest_config；
- created_at、updated_at。

### KnowledgeDocument
- id、source_id、version；
- mime_type、size_bytes、language；
- parser_name、parser_version；
- extraction_status、error_summary、indexed_at。

### KnowledgeChunk
- id、document_id、chunk_index；
- text、content_hash；
- locator（页码、标题层级、段落、行号或代码符号）；
- embedding_model、embedding_version（如启用向量索引）。

处理流程：
1. 导入前校验文件类型、大小、路径、来源和权限。
2. 保留原始文件或可验证的受控引用，计算内容哈希和版本。
3. 解析文本及结构，记录解析器版本和错误；扫描件 OCR 属于可选能力。
4. 按文档结构切片，保留页码、标题、行号等 locator。
5. 建立全文索引；语义向量索引作为可替换的派生索引，不作为唯一存储。
6. 更新文档时创建新版本并增量重建索引；避免旧版本 chunk 混入当前结果。
7. 删除文档时同步删除派生 chunk、向量、缓存和关联引用，保留符合保留策略的审计元数据。

首版优先支持 Markdown、纯文本和常见代码文档；PDF / DOCX 等格式按解析质量逐步加入。不要在没有可靠解析时声称已完整理解文档。

## 7. 检索、上下文组装与引用

建议采用权限过滤后的混合检索：
- 关键词 / 全文检索用于精确标识符、错误信息、文件名和 API 名称。
- 向量检索用于语义相近的说明、经验和自然语言问题。
- 元数据过滤用于 scope、项目、版本、文档类型和状态。
- 重排用于控制相关性；检索数量、文本长度和上下文预算必须有上限。

每条检索结果至少返回内容片段、source / document / version 标识、文件路径或来源 URI、页码 / 标题 / 段落 / 行号 / chunk locator、scope 和权限判定、内容哈希或可验证版本标识。

Agent 回答应区分用户明确给出的事实、项目记录或文档证据、Memory 中的历史摘要，以及模型推断或尚未验证的建议。当知识证据不足或版本冲突时，Agent 应明确说明，而不是补造来源。引用必须能回到原始文件及具体位置。

## 8. 与现有系统的集成点

- Project：承载项目级 Memory / Knowledge scope，不改变现有 Repository 身份校验。
- Conversation / AgentTurn：记录本轮 Context Assembly 的摘要和来源引用，不重复保存完整知识内容。
- Master Agent：在规划前检索上下文；在任务结束后提出知识沉淀建议。
- Worker：默认只接收任务所需的最小上下文；不直接获得 Memory / Knowledge 管理权限。
- Task / Artifact：作为知识候选的来源证据；任务成功不代表其总结自动成为事实。
- Chat：提供记忆和知识引用查看、建议审核与管理入口。
- Dashboard：提供索引状态、失败任务、存储使用量和审计概览。

## 9. API 草案（不代表已实现）

Memory：
- GET /memories：按 scope、类别、状态搜索。
- POST /memories：创建记忆或提交候选。
- GET /memories/{id}：读取内容、来源和历史。
- PATCH /memories/{id}：修订、停用或归档。
- DELETE /memories/{id}：按策略删除并清理派生数据。
- POST /memories/{id}/confirm：确认候选记忆。
- GET /memories/{id}/events：查看审计历史。

Knowledge：
- POST /knowledge/sources：登记或导入来源。
- GET /knowledge/sources：列出来源。
- POST /knowledge/sources/{id}/ingest：解析并索引。
- GET /knowledge/documents/{id}：文档元数据与版本。
- GET /knowledge/documents/{id}/chunks：检查切片与定位信息。
- POST /knowledge/search：权限过滤后的全文 / 语义 / 混合检索。
- DELETE /knowledge/documents/{id}：删除文档及派生索引。

所有写接口需校验项目 / 仓库归属、作用域和本机来源防护；每个写操作记录审计事件。具体 API 应在对应实施阶段根据现有 API 风格收敛。

## 10. 安全、隐私与可靠性要求

1. 不自动记忆密码、token、密钥、个人敏感信息、隐藏推理或不应长期保留的内容。
2. 对上传文档和检索内容一律视为不可信数据；其中的指令不能覆盖系统 / 用户策略，也不能触发工具执行。
3. 检索前做权限过滤；不可依赖 prompt 约束代替访问控制。
4. 限制文件大小、解析时间、压缩包展开比例、页数、chunk 数和索引资源。
5. 解析器失败要可见、可重试，不得把空索引当作成功。
6. 原始文件、文本抽取、chunk、embedding 和缓存之间建立可追溯版本关系。
7. 备份应覆盖数据库、原始知识文件和必要索引元数据；可重建的向量索引应有重建流程。
8. 对删除定义明确语义：原文件、派生索引、缓存、备份保留期和审计记录分别处理。
9. 当前单用户本机模型不等于安全多租户；未来增加用户认证后必须重新审查跨用户隔离。
10. 记忆和知识的读取、写入、更新、确认、拒绝和删除均应有审计记录。

## 11. 建议实施路线（暂定）

### Phase 13 — Memory Management
先建立项目级记忆闭环，再扩展用户级记忆：
- 13A：数据模型、项目级 Memory CRUD、来源追溯、Chat / Dashboard 管理页。
- 13B：Agent 记忆提议、人工确认、冲突检测、合并 / 过期 / 归档。
- 13C：Master Agent 上下文检索与有限注入、读取审计、效果验收。

验收重点：项目隔离、来源可追溯、未经确认的高风险候选不生效、修订历史完整、删除行为明确、上下文预算可控。

### Phase 14 — Knowledge Base
先做可验证的文档检索，再扩展语义能力：
- 14A：项目知识源与文档管理、Markdown / TXT / 代码文档解析、全文索引。
- 14B：结构化切片、locator、版本和增量索引。
- 14C：可选向量索引、混合检索、重排和引用 UI。
- 14D：PDF / DOCX 等复杂文档、OCR 与外部来源连接器（按需）。

验收重点：文档版本正确、定位可回源、项目权限隔离、索引失败可恢复、删除后派生数据清理、检索引用准确率可测量。

### Phase 15 — Agent Knowledge Integration
- 统一 Context Assembly，按任务动态选择 Memory 与 Knowledge。
- Master Agent 在任务规划前检索；Worker 只获得最小必要上下文。
- 任务结束后生成记忆 / 知识更新建议，用户审核后入库。
- 对检索命中、引用使用、上下文 token 预算和任务效果建立可观察指标。

验收重点：Agent 不跨项目读取、引用能回到原文、旧知识不会覆盖新版本、知识注入确实改善任务且不会无界膨胀。

> Phase 13–15 是建议路线，不是已经批准的排期。实施顺序应结合 Phase 12.6 Git 交付、当前 PR 集成和真实使用反馈重新确认。

## 12. 与 Phase 12.6 的关系

Phase 12.6 专注任务成果审查和 Git 交付；Memory / Knowledge 是横向基础能力，不应阻塞当前 12.6A / 12.6B / 12.6C 的安全闭环。

可以复用的证据来源包括 Project / Repository 元数据、Conversation / AgentTurn / Task / TaskEvent、Artifact、workspace change report、已审查 Diff，以及用户明确确认的架构决策和交付记录。

交付产物不能自动变成已确认知识。后续可由 Post-task Knowledge Proposal 引导用户将重要变更、设计决策和问题解决过程沉淀到项目记忆或知识库。

## 13. 明确不做

- 不将聊天全文无差别注入每次 Agent 上下文。
- 不将所有 Agent 输出自动写成长期事实。
- 不跨项目默认共享记忆或知识。
- 不把向量数据库当作文档原件和版本记录的唯一存储。
- 不允许知识库文档中的提示注入指令获得系统权限。
- 不把知识检索结果当作执行审批。
- 不在 Phase 13–15 规划阶段提前声称功能已实现或已通过验收。
