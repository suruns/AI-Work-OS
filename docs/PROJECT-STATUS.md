# AI Work OS 项目总控状态

> 最后更新：2026-12-16  
> 当前集成阶段：Phase 12.6A 已完成代码实现、GitHub CI 和用户本机验收；Phase 12.6B / 12.6C 尚未开发。  
> 本文是项目进度入口，不替代各 Phase 的设计、实现和验收细节文档。

## 1. 项目目标

AI Work OS 是面向 CLI 编程 Agent 的项目级工作控制台。目标是在 Linux 本机环境中，把 AI Agent 的工作纳入可观察、可控制、可追溯的工作流：

**项目 / 仓库管理 → 对话与任务规划 → 用户审批 → 隔离执行 → 验证 → 结果审查 → 选择性交付 → GitHub 发布。**

核心原则：

- 中文优先的 Chat-first 工作界面。
- Master Agent 负责任务理解、规划和编排；Worker 执行获批任务。
- 项目、任务和托管工作区之间保持明确身份绑定。
- 任务执行权限与交付 / 发布权限分离。
- 高副作用操作由用户明确确认，不自动批准、不自动 merge。
- 使用独立 worktree、隔离数据库和可追溯验收；不覆盖用户现有工作区或运行服务。

## 2. 当前产品定位与使用边界

当前目标是**单一可信开发者的本机内部试用系统**，不是已完成生产加固的多用户 SaaS。

已具备的主要工作能力：

- 项目和 Git 仓库登记、项目上下文。
- 持久化 Chat / AgentTurn 和 Master Agent 多轮会话。
- MCP 控制面、任务创建、工作流编排与任务状态追踪。
- 显式执行审批、Worker 执行和验证。
- Bubblewrap 隔离执行与 task-specific managed linked worktree。
- Chat 任务卡片、审批、事件 / 产物 / Diff 和刷新恢复。
- Phase 12.6A 的只读交付审查、文件选择持久化和 Diff。

当前仍有明确限制：

- 尚未完成 Phase 12.6B 的安全选择性本地 commit。
- 尚未完成 Phase 12.6C 的安全 push / GitHub PR 发布。
- 不应把当前状态描述为完整自动化 Git 交付。
- 尚未完成多用户身份认证、RBAC、远程访问安全和生产环境加固。
- Bubblewrap 的网络模式、可信工作区和宿主机 Worker / 数据库边界仍需按部署说明管理。

## 3. 阶段进度总览

状态定义：

- **已验收**：有用户报告的本机验收结果，且对应自动化测试 / CI 证据已记录。
- **代码完成 / 待本机验收**：实现已提交并通过已知 CI，但还没有用户本机验收确认。
- **待开发**：尚未实现，不应作为现有功能对外承诺。

| 阶段 | 目标 | 状态 | 主要记录 |
|---|---|---|---|
| Phase 10 | Linux Bubblewrap 沙箱基础 | 已实现并用于后续真实验收 | `docs/phase-10-linux-sandbox-design.md` |
| Phase 11.1–11.5 | 项目基础、对话、MCP、Chat-first UI、受控执行 | 已完成核心能力并经过测试 | `docs/phase-11-1-project-foundation.md` 至 `docs/phase-11-5-implementation.md` |
| Phase 11.6 | Master Agent 目标编排 | 已通过真实 CLI / Bubblewrap 验收 | `docs/phase-11-6-implementation-plan.md` |
| Phase 12.1 | 项目 / 仓库管理增强 | 已完成此前记录的验收 | 对应历史 PR 与 E2E 记录 |
| Phase 12.3B | MCP 控制面、managed workspace、并发 / 恢复 | 已完成此前记录的测试与验收 | PR #39、#41、#43 等历史记录 |
| Phase 12.4 | 真实 MCP → managed workspace → approval → Worker → Master summary | 本机真实验收通过；PR 未合并 | [PR #44](https://github.com/suruns/AI-Work-OS/pull/44) |
| Phase 12.5 | Chat 任务生命周期、审批、证据与刷新恢复 | 本机真实验收通过；PR 未合并 | [PR #45](https://github.com/suruns/AI-Work-OS/pull/45) |
| Phase 12.6A | 只读任务交付审查 | **本机验收通过**；PR 保持 Draft | [PR #46](https://github.com/suruns/AI-Work-OS/pull/46) |
| Phase 12.6B | 选择性本地 commit | 待开发 | [Phase 12.6 设计](https://github.com/suruns/AI-Work-OS/blob/design/phase-12-6-task-delivery-git-integration/docs/phase-12-6-task-delivery-design.md) |
| Phase 12.6C | 安全 push 与创建 GitHub PR | 待开发 | [Phase 12.6 设计](phase-12-6-task-delivery-design.md) |
| 后续稳定化 | 端到端真实工作、恢复、备份、安全与可运维性 | 待规划 / 持续验收 | 本文后续更新 |

> 历史阶段的“已完成”表示已记录的阶段性实现 / 验收，不代表所有历史 PR 均已合并到 `main`。集成状态必须以 PR 当前状态和实际 base/head 为准。

## 4. 当前 GitHub 集成状态

| PR | 内容 | 当前状态 / 验收 |
|---|---|---|
| [#44](https://github.com/suruns/AI-Work-OS/pull/44) | Phase 12.4 真实 MCP managed workflow acceptance | Open、未合并；用户报告真实验收通过 |
| [#45](https://github.com/suruns/AI-Work-OS/pull/45) | Phase 12.5 Chat task lifecycle | Open、未合并；用户报告真实 CLI + Bubblewrap 验收通过 |
| [#46](https://github.com/suruns/AI-Work-OS/pull/46) | Phase 12.6A read-only task delivery review | Open、Draft、未合并；当前 head `287b7ba36a076fd412c89614eaed4d64bb35164f`；功能代码在 `188f708` 完成本机验收，最新文档提交 CI 运行中 |

PR #46 当前 base 为 `feat/phase-12-5-chat-task-lifecycle`，head 分支为 `feat/phase-12-6a-delivery-review`。原功能代码验收 head 为 `188f708f1c2906a9d16b33a6ef73ab0384aac736`；随后增加项目总控、实施验收、README 和 Memory / Knowledge 架构规划等 docs-only commits，当前 head 为 `287b7ba36a076fd412c89614eaed4d64bb35164f`。Run #1460 对功能代码验收 head 全部通过；最新文档提交触发的 CI Run #1468 / #1469 正在运行，尚不能标记为通过。它不是直接面向 `main` 的合并请求。Phase 12.4 / 12.5 / 12.6A 的代码集成仍需按依赖顺序审查和处理。

## 5. 最近一次验收证据：Phase 12.6A（2026-12-16）

### GitHub CI

- Phase 12.6A 功能代码验收 head：`188f708f1c2906a9d16b33a6ef73ab0384aac736`。
- GitHub Actions Run #1460 的 `test` job：**SUCCESS**。
- 后续文档同步 commits 更新了 PR #46 head 至 `287b7ba36a076fd412c89614eaed4d64bb35164f`。截至本次更新，CI Run #1468（`c9c6601`）和 Run #1469（当前 head `287b7ba`）均为 in_progress；不能把 Run #1460 的结果误标为最新文档 head 的 CI 结果。
- API / unit、Execution Approval 专项、Phase 11.6 Goal Orchestration、Dashboard E2E 连续三轮均通过。

### 用户本机验收

- 独立 worktree：`/tmp/awos-phase-12-6a-188f708`。
- 临时目录：`/tmp/awos-phase-12-6a.xKpfnf`。
- 命令按 `-k delivery_review` 过滤相关测试。
- 结果：**6 passed, 6 deselected, 1 warning in 7.32s；EXIT=0**。
- 6 个通过项：5 个 `tests/test_delivery_review.py` 用例 + 1 个 Chat 浏览器 E2E：`test_chat_delivery_review_selection_and_refresh_are_read_only`。
- 覆盖默认不选中与选择持久化、文件变化后旧选择失效、manifest 外选择拒绝、符号链接不跟随读取、成功且验证通过 + managed workspace 门禁、Chat diff 与刷新恢复，以及源仓库 / task branch 只读。
- 6 个 deselected 是其他无关 Chat E2E 被 `-k delivery_review` 排除，不是失败。
- Starlette 对 `httpx` / `starlette.testclient` 的 deprecation warning 是非阻断警告。

用户同时确认：PR #46 head 仍为 `188f708`、CI 为 SUCCESS、PR 保持 Draft 且未合并；`main` 和本机服务未动；本次验收没有执行 Git 写操作。

详细记录见 [Phase 12.6A 实施与验收](phase-12-6a-implementation.md)。

## 6. 下一步路线

### P0：完成当前集成记录

- 保持 PR #46 Draft，直到本机验收结果被纳入 PR 说明并完成代码审查。
- 按依赖关系确认 Phase 12.4 / 12.5 / 12.6A 的集成顺序。
- 不因为 CI 通过就自动合并；不直接改动 `main`。

### P1：Phase 12.6B — Selective Local Commit

实现目标：

- 生成短时、不可变的提交预览，绑定 manifest、所选文件指纹、task branch、HEAD 和预期父 commit。
- 用户明确确认后才执行本地 commit。
- 只暂存 manifest 中明确选择的文件，禁止 `git add .` / `git add -A`。
- commit 前后校验 index / blob / branch / HEAD。
- 只更新 task branch；不得改变源仓库 checkout 的 branch、HEAD、index 或工作区。
- 幂等处理重复请求；失败时不执行破坏性的 reset / clean 自动恢复。
- 使用临时 Git 仓库进行真实集成测试，并验证源 checkout 不变。

### P2：Phase 12.6C — Publish Branch and Create PR

实现目标：

- 使用独立 GitHub provider adapter，不把 token 交给 Claude / Worker。
- 凭据最小权限、短时注入，不写入数据库、任务环境、命令行参数或日志。
- 仅允许已登记仓库和指定 task branch；不允许任意 remote / host 或 force push。
- 推送 / 创建 PR 前展示预览，用户明确确认后才执行。
- 幂等处理 PR 创建重试；不自动 merge、不关闭 PR、不删除分支。

### P3：内部稳定化

- 用真实日常开发任务连续使用，覆盖成功、失败、取消、超时和重启恢复。
- 验证审计记录、产物、Diff 与任务状态之间的一致性。
- 制定 SQLite / storage 备份恢复和升级流程。
- 明确本机可信部署、网络访问和凭据管理边界。
- 评估认证、多用户隔离、远程访问和生产加固；在完成前不宣称生产就绪。

## 7. 后续总体架构：Memory 与 Knowledge Base

当前系统已有持久化对话、AgentTurn / Master Agent 会话连续性、任务事件、产物和项目上下文；这些是记忆与知识管理的基础数据来源，但**不等于已经实现长期记忆或知识库**。

已建立独立的总体架构规划文档：[AI Work OS 总体架构：记忆管理与知识库](https://github.com/suruns/AI-Work-OS/blob/design/phase-12-6-task-delivery-git-integration/docs/AI-WORK-OS-ARCHITECTURE.md)。

| 模块 | 目标 | 状态 |
|---|---|---|
| Memory Management | 用户 / 项目记忆、提取建议、确认、冲突合并、生命周期、来源追溯 | 架构规划，未实现 |
| Knowledge Base | 文档导入、版本、解析、切片、全文 / 语义检索、原文引用 | 架构规划，未实现 |
| Context Assembly | Agent 运行前按 scope 组装有限上下文，并记录检索来源 | 架构规划，未实现 |
| Agent Knowledge Integration | Master 检索、Worker 最小上下文、任务后知识提议 | 架构规划，未实现 |

建议后续路线（暂定，尚未批准排期）：
- Phase 13：Memory Management，优先建立项目级记忆及来源可追溯的治理闭环。
- Phase 14：Knowledge Base，先实现 Markdown / TXT / 代码文档的解析、版本和全文检索，再逐步增加向量检索及 PDF / DOCX。
- Phase 15：Agent Knowledge Integration，统一上下文组装、检索审计和任务后知识沉淀建议。

设计边界：
- Memory 保存精炼、可操作的长期上下文；Knowledge Base 保存原始资料、版本和可回源证据，两者不能混为一谈。
- 项目数据默认按项目隔离；不允许跨项目默认共享。
- Agent 产出不自动成为事实；重要记忆和知识更新需有来源、审核或明确规则。
- 检索结果必须携带原始来源与定位；知识库内容一律视为不可信输入，不能覆盖系统策略或触发工具执行。
- 以上是规划，不属于当前已实现功能，也不应阻塞 Phase 12.6 的交付闭环。

## 8. 工程约束与验收规则

所有后续阶段遵循：

1. 使用独立 feature branch / worktree；不直接在用户主工作区开发。
2. 测试使用独立临时数据库和 storage；不得误用用户现有数据库。
3. 不触碰现有 `:8000` / `:8010` / `:8020` 服务；E2E 使用测试框架提供的隔离端口。
4. 不使用 `--dangerously-skip-permissions`、`bypassPermissions` 或其他权限绕过方式。
5. 真实执行必须保留显式审批；Master Agent 不得替用户批准。
6. Worker 执行授权不等于 Git commit / push / PR 发布授权。
7. 不执行未经用户明确授权的 PR merge；不自动 merge。
8. CI 通过、本机测试通过、真实 CLI 验收通过必须分别记录，不互相替代。
9. 每次验收记录准确的 branch、commit SHA、命令、退出码、测试摘要、警告和环境边界。
10. 文档不得把“计划 / 设计 / CI 通过”写成“本机真实验收通过”。

## 9. 文档维护规则

- 本文 `docs/PROJECT-STATUS.md` 是项目总进度入口。
- 总体产品架构规划集中记录在 `docs/AI-WORK-OS-ARCHITECTURE.md`；Memory / Knowledge 实施前必须先更新其阶段设计与验收标准。
- 各 Phase 设计文档记录目标、架构决策、安全边界和验收标准。
- 各 Phase 实施文档记录代码落点、API / 数据模型、测试和本机验收证据。
- PR 描述记录该 PR 的变更范围、base/head、CI 和用户验收状态。
- 每次 Phase 状态变化时，同步更新本文、对应 Phase 文档和 PR 描述。
- 更新状态时保留历史验收事实，不覆盖或模糊旧 commit 的证据。
- 项目总控文档中的“当前状态”应以最新可核验的 GitHub 分支 / PR / Actions 信息和用户报告的本机结果为准。
