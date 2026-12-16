# Phase 12.6：任务成果审查与 Git 交付

## 状态与基线

**截至 2026-12-16：Phase 12.6A 已实现并通过 GitHub CI 与用户本机验收；12.6B / 12.6C 尚未开始。**

- 设计分支：`design/phase-12-6-task-delivery-git-integration`。
- 实施分支：`feat/phase-12-6a-delivery-review`，对应 [PR #46](https://github.com/suruns/AI-Work-OS/pull/46)，功能代码验收 commit `188f708f1c2906a9d16b33a6ef73ab0384aac736`；后续 PR #46 追加了 docs-only 项目状态与验收记录提交。
- 依赖：Phase 12.5 的 ConversationTask、Chat 任务卡片、TaskWorkspace、workspace changes / diff API；Phase 12.5 实施分支为 `feat/phase-12-5-chat-task-lifecycle`。
- Phase 12.6A：代码完成；GitHub Actions Run #1460 全部通过；用户本机验收 `6 passed, 6 deselected, EXIT=0`。PR #46 保持 Draft、未合并，等待后续独立审查/集成决策。
- Phase 12.6B：待开发（选择文件后预览并执行安全的本地 task-branch commit）。
- Phase 12.6C：待开发（独立授权的分支推送与 GitHub PR 创建）。
- 本阶段不自动合并 PR，不直接改写用户源仓库工作区，不让 Worker 自行 push 或创建 PR。

> PR #45（Phase 12.5）仍是开放且未合并的依赖 PR；PR #46 以 Phase 12.5 实施分支为 base。不要将这些分支直接合并到 `main`，除非依赖关系、审查与集成顺序已明确并得到授权。

## 1. 目标

把 Phase 12.5 的“任务执行完成、Chat 可查看差异”延伸为可控交付闭环：

**执行 → 验证 → 审查变更 → 选择文件 → 用户确认 → 创建提交 →（可选）推送分支 →（可选）创建 Pull Request。**

用户可以在 Chat 中理解 Worker 改了什么、选择哪些文件交付、确认提交内容，并在配置好 GitHub 发布能力后创建 PR。所有有副作用的动作都由用户明确触发，且有可追踪的审计记录。

## 2. 当前架构事实与设计约束

当前实现已经具备：
- `Repository` / `ProjectRepository`：登记仓库、执行主机身份、Git common-dir inode 身份、默认分支和当前 HEAD。
- `TaskWorkspace`：每个任务独立 managed linked worktree，持久化 task branch、base branch、base commit 和 workspace 身份。
- `GET /tasks/{task_id}/workspace-changes` 与 `workspace-diff`：提供任务前后文件变化报告和逐文件差异。
- Chat 任务卡片：可以展示任务状态、审批状态、workspace 信息和文件 diff。

重要约束：
1. linked worktree 与源仓库共享 Git common-dir / object database。对 task branch 的 commit 会写入共享 Git 元数据，但不应改变源仓库当前 checkout 的 branch、HEAD、index 或工作区文件。
2. 当前 Git 仓库探测 / workspace 管理命令采用受限环境（例如禁用交互、隔离全局配置、限制 Git protocol）。不要为了 push 而放宽所有 Git 命令的网络权限。
3. Worker 的任务执行权限与“用户交付权限”必须分离。Worker 不得因为任务审批通过就自动获得 commit、push 或 PR 创建权限。
4. 任务差异可能包含任务开始前已有的改动；只能把经过基线比较、路径校验和内容指纹核对的变更作为候选，不能把整个 worktree 的任意内容直接提交。
5. “源仓库未修改”需要精确定义：交付 commit 允许更新 task branch 和 Git object/ref 元数据；不得移动源仓库 checkout 的 branch/HEAD，不得改动源仓库工作区或 index。

## 3. 用户体验

### 3.1 Chat 任务交付卡片

任务成功且验证通过后，任务卡片增加“审查并交付”入口，展示：
- 任务 branch、base branch、base commit、当前 task HEAD；
- 变更文件清单，区分新增、修改、删除、重命名、二进制和冲突/不支持类型；
- 每个文件的 diff、变更统计和审查状态；
- 被排除的既有改动、无法安全分类的路径和报告限制；
- 当前交付状态：未准备、待审查、待确认、已提交、待发布、已发布或失败。

文件默认全部不选。用户必须逐项选择，界面不得提供默认“全选并提交”行为。对二进制文件、符号链接、子模块、超大 diff、路径异常或无法生成可靠 diff 的项目，默认不可选并说明原因。

### 3.2 提交确认

用户选择文件后，Chat 展示不可变的提交预览：
- 目标仓库、task branch、base commit；
- 精确文件列表与 add/modify/delete 类型；
- diff 摘要、文件内容指纹、预期父 commit；
- 用户提供的 commit message；
- 明确提示：提交会更新 task branch，不会合并到 base branch。

用户再次确认后才执行 commit。确认前后如果文件内容、分支、HEAD、仓库身份或候选清单发生变化，原预览立即失效，必须重新审查和确认。

### 3.3 发布与 Pull Request

Commit 完成后才显示“推送分支 / 创建 PR”。如果当前没有可信的 GitHub 发布凭据或远端配置，只显示“本地提交已完成；尚未发布”，不尝试匿名网络推送，也不要求 Worker 获取凭据。

创建 PR 前展示目标远端、base branch、head branch、标题和正文预览；用户明确确认后才发布。PR 创建成功后记录 URL、编号和远端 head SHA。PR 创建失败可安全重试，不重复创建多个相同 PR。

## 4. 后端数据与状态模型（拟议）

建议引入独立的交付实体，而不是把交付状态塞进 Task 或 TaskWorkspace：

### Delivery

字段建议：
- `id`、`task_id`、`project_id`、`repository_id`、`task_workspace_id`；
- `status`：`reviewing` / `ready_to_commit` / `committing` / `committed` / `publishing` / `published` / `failed` / `abandoned`；
- `expected_branch`、`expected_head`、`base_commit`；
- `manifest_hash`、`commit_sha`、`remote_name`、`remote_url_identity`；
- `pull_request_url`、`pull_request_number`、`published_head_sha`；
- `created_at`、`updated_at`、`committed_at`、`published_at`、`last_error_code`。

### DeliveryFile

字段建议：
- `delivery_id`、`relative_path`、`change_type`；
- `base_blob_oid`、`candidate_blob_oid` 或等价的安全内容 fingerprint；
- `selected`、`review_status`、`unsupported_reason`；
- 唯一约束 `(delivery_id, relative_path)`。

文件列表和 manifest 必须服务端生成；客户端只提交用户选择的相对路径和预览版本，不得提交任意文件系统路径、Git 参数或 shell 命令。

所有状态变更和用户操作都写入 TaskEvent / 专用 DeliveryEvent。建议为 delivery 操作保存 idempotency key，避免浏览器重试造成重复 commit / push / PR。

## 5. API 草案

所有接口必须校验 task、project、repository、TaskWorkspace 的外键关系和当前身份；写操作只允许本机控制面来源，复用现有 loopback / Origin 防护。

- `POST /tasks/{task_id}/delivery`：为满足条件的任务创建或恢复审查会话，生成候选 manifest。
- `GET /tasks/{task_id}/delivery`：读取交付状态、文件清单和操作历史。
- `GET /tasks/{task_id}/delivery/files/{path}/diff`：读取已登记候选文件的 diff。
- `PUT /tasks/{task_id}/delivery/selection`：提交所选相对路径与 manifest version，服务器重新校验候选集。
- `POST /tasks/{task_id}/delivery/commit-preview`：生成有过期时间的不可变提交预览和 preview hash。
- `POST /tasks/{task_id}/delivery/commit`：使用 preview hash + idempotency key 确认并创建 commit。
- `POST /tasks/{task_id}/delivery/publish-preview`：生成推送 / PR 发布预览。
- `POST /tasks/{task_id}/delivery/publish`：用户确认后推送 task branch 并创建 / 更新 PR。

发布接口应在后续子阶段实现；P0/P1 不需要任何网络凭据。

## 6. Git 安全规则

### 6.1 交付前校验

- 仅允许 Task.status 为 `succeeded`、verification 为 `passed`，TaskWorkspace.status 为 `ready` 的任务进入默认交付流程。
- 重新校验注册仓库的 host、canonical path、git common-dir、device/inode 身份，以及 worktree 的真实路径、branch、HEAD 和 worktree list 记录。
- 确认当前 task branch 仍是记录的 `branch_name`，当前 base commit 与任务创建时的 `base_commit` 相符。
- 以任务开始前的快照和当前快照生成 manifest；对 pre-existing changes、任务新增变更和任务期间被还原的文件分别展示。
- 检测并发变化。预览生成后，任何相关文件变化或 HEAD 移动都使预览失效。

### 6.2 路径和内容安全

- 只接受 manifest 中出现的 repo-relative path；拒绝绝对路径、`..`、NUL、路径规范化歧义、符号链接逃逸和重复路径。
- 不允许客户端传入任意 Git 参数、pathspec magic、环境变量或命令。
- 只按明确选择的路径暂存，禁止 `git add .`、`git add -A` 或隐式提交所有文件。
- 暂存后重新读取 index diff，确认 index 中恰好只有用户选中的路径，且 blob OID 与 preview 一致。
- 默认不支持 submodule、symlink、gitlink、冲突文件和无法安全读取的二进制内容；后续需要逐类设计。
- commit 前再次验证当前分支、HEAD、base commit、仓库身份、manifest hash 和所选文件指纹。

### 6.3 Commit 隔离

- commit 只发生在 task-specific linked worktree 的 task branch。
- 不 checkout、不 reset、不 rebase、不 merge base branch；不改写源仓库当前 branch / HEAD / index / 工作区。
- 使用受控 Git 调用，shell=False、固定参数、有限超时、禁用交互和未经授权的 hooks。
- 记录 commit SHA、父 commit、所选文件、manifest hash、操作者、时间和结果。
- commit 成功后重新检查源仓库的 branch、HEAD、index 和工作区状态；发现意外变化则标记高优先级异常，不尝试自动修复或 reset。

### 6.4 Push / PR 安全（后续阶段）

- 不继承当前 Git 探测命令的 `GIT_ALLOW_PROTOCOL=file` 作为网络发布实现，也不全局扩大 Git protocol allowlist。
- 发布必须使用单独的 provider adapter、明确允许的 host / repository identity、短时凭据注入和最小权限 token；token 不进入数据库、任务环境、命令行参数、日志或 Claude 上下文。
- 不允许任意 remote URL、SSH config、credential helper、Git hooks 或自定义 transport。
- push 前验证远端 repository identity、branch protection 约束和目标 branch；只允许推送当前 delivery 的 task branch，不允许 force push。
- PR 目标 base branch 必须来自已登记仓库的可信默认分支或用户明确选择的受允许分支。
- PR 创建失败时先按远端 head SHA 和已存在 PR 查询，再幂等重试；不自动 merge、不关闭 PR、不删除分支。

## 7. 分阶段实施

### Phase 12.6A — Read-only Delivery Review（已实现 / 已验收）

范围：
- Delivery / DeliveryFile 持久化审查记录；
- 任务完成后生成候选变更 manifest；
- Chat 文件级选择、diff、变更摘要和预览；
- 文件默认不选；只读，无 commit / push / PR；
- 审查状态刷新恢复和审计事件。

验收：
- 仅成功且验证通过的 task-specific workspace 可进入交付审查；
- 跨项目、跨 task、非 managed workspace 和 workspace 身份异常均拒绝；
- pre-existing changes 不会被误归入任务交付；
- 路径异常、符号链接、超大 / 二进制文件按策略安全排除；
- 用户选择只保存候选路径，不触发 Git 写操作；
- Chat 刷新后恢复同一 manifest 和选择状态；
- 单元/API 与浏览器 E2E 连续三轮通过。

### Phase 12.6B — Selective Local Commit（待开发）

范围：
- 提交预览、短时 preview hash、幂等 commit；
- 只暂存明确选择的路径；
- index / blob / branch / HEAD 二次核对；
- 在 task branch 上本地 commit；
- 审计记录与源 checkout 不变验证。

验收：
- 未选择文件绝不进入 commit；
- manifest 变化、文件变化、HEAD 变化或重复请求均不会产生错误提交；
- commit 仅移动 task branch ref，源 checkout branch/HEAD/index/worktree 不变；
- 失败时不执行 reset/clean 等破坏性自动恢复；
- 使用临时 Git 仓库进行真实 Git 集成测试。

### Phase 12.6C — Publish Branch and Create PR（待开发 / 独立授权）

范围：
- 可选 GitHub provider adapter；
- 仓库身份 allowlist、最小权限凭据和安全 push；
- PR 预览、创建和幂等重试；
- Chat 展示 PR URL、head SHA、base branch 和状态。

验收：
- 没有配置凭据时不提供可执行发布操作；
- 只推送已审查 task branch，不允许 force push；
- 不泄露凭据，不允许任意 remote / host；
- PR base/head 精确对应用户确认预览；
- 创建 PR 不等于合并；整个阶段不自动 merge。

## 8. 不在本阶段范围内

- 自动选择全部文件并提交。
- 自动 commit、push、创建 PR 或 merge。
- 在用户源工作区直接修改、stash、reset、clean 或 checkout。
- 允许 Worker 自主获得 GitHub token 或发布凭据。
- 多任务 workspace 合并、跨仓库 cherry-pick、复杂冲突解决。
- 自动修复提交失败或通过强制推送覆盖远端历史。

## 9. 已确认的实施决策

Phase 12.6A 已按以下决策实现并通过本机验收：
1. 首个 MVP 是否严格只做只读 Delivery Review（建议是）。
2. 任务期间的 pre-existing changes 是全部排除，还是允许用户显式纳入（建议默认排除，用户可单独选择并二次确认）。
3. 是否把二进制、symlink、submodule、rename 在首版全部标为不可交付（建议是）。
4. Phase 12.6C 的 GitHub 凭据来源：优先使用独立 GitHub App / OAuth provider，不把 token 交给 Claude Code 或 Worker。

后续顺序保持：先完成 12.6B 的真实 Git 集成验收，再独立实现并授权 12.6C。12.6C 不得继承 Worker 的执行授权，不得自动 merge。


## 10. Phase 12.6A 验收记录（2026-12-16）

### GitHub CI

- PR：[#46 — feat: Phase 12.6A read-only task delivery review](https://github.com/suruns/AI-Work-OS/pull/46)
- Head：`188f708f1c2906a9d16b33a6ef73ab0384aac736`
- GitHub Actions Run #1460：job `test` **SUCCESS**。
- API / unit、Execution Approval 专项、Phase 11.6 Goal Orchestration、Dashboard E2E 连续三轮全部通过。

### 用户本机验收

- 独立 worktree：`/tmp/awos-phase-12-6a-188f708`。
- 临时数据库 / storage：`/tmp/awos-phase-12-6a.xKpfnf`。
- 命令使用 `-k delivery_review` 定向执行。
- 结果：**6 passed, 6 deselected, 1 warning in 7.32s；EXIT=0**。
- 6 个通过项：5 个 `tests/test_delivery_review.py` 用例 + 1 个 Chat 浏览器 E2E（`test_chat_delivery_review_selection_and_refresh_are_read_only`）。
- 覆盖默认不选中与选择持久化、文件变化后旧选择失效、manifest 外选择拒绝、符号链接不跟随读取、成功且验证通过 + managed workspace 门禁、Chat diff 与刷新恢复，以及源仓库 / task branch 只读。
- 6 个 deselected 是被 `-k delivery_review` 排除的其他 Chat E2E，不是失败或错误。
- Starlette 对 `httpx` / TestClient 的 deprecation warning 为非阻断警告。

### 当前 Git 状态与边界

- PR #46 保持 Draft、开放、未合并；后续 docs-only commits 推进了 PR head，文档提交对应的最新 CI 需单独查看 PR Checks。
- 本次本机验收未执行 Git 写操作；用户报告 `main`、本机服务均未改动。
- Phase 12.6A 仅生成 / 持久化只读审查清单和用户选择；不执行 `git add`、commit、push 或 PR 创建。


## 11. 与 AI Work OS 总体架构的关系

Memory Management、Knowledge Base 和 Agent Knowledge Integration 属于后续横向基础能力，独立架构见 [AI Work OS 总体架构：记忆管理与知识库](AI-WORK-OS-ARCHITECTURE.md)。这些能力目前仅处于规划阶段，不属于 Phase 12.6 的实现范围，也不应阻塞 12.6A / 12.6B / 12.6C 的任务交付闭环。Phase 12.6 的审查结果和用户确认的设计决策未来可作为知识沉淀来源，但不得自动升级为已确认记忆或知识。
