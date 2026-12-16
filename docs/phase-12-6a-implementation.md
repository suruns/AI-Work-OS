# Phase 12.6A：只读任务交付审查

## 目标

在 Chat 中把已完成任务的工作区变化转化为可审查、可选择、可恢复的交付清单。此阶段仅保存审查元数据，不执行任何 Git 写操作。

## 当前实现

- `DeliveryReview` 持久化任务、项目、托管工作区、基线 commit、任务分支、当前 HEAD、manifest hash、文件清单和用户选择。
- 仅接受 `status=succeeded`、`verification_status=passed` 且托管工作区 `ready` 的任务。
- 每次创建/读取/更新选择时重新校验已登记仓库身份、linked worktree 身份、分支和 HEAD。
- 文件清单仅来自任务快照的 `changed_during_task` / `preexisting_changes`；任务开始前已有变化明确排除。
- 文件默认未选中。路径穿越、符号链接、二进制、非 UTF-8、超过 1 MB 的文件不可选择。
- 文件指纹包含内容与文件 mode；manifest 绑定基线、分支、HEAD 和 workspace identity。
- 文件内容、mode、HEAD 或工作区身份变化会使审查变为 stale，并清空既有选择。旧 manifest hash 无法继续保存选择。
- Chat 支持生成/重新扫描清单、逐文件 diff、选择文件，以及刷新后恢复已保存选择。

## API

- `POST /tasks/{task_id}/delivery-review`：生成或重新生成清单，清空旧选择。
- `GET /tasks/{task_id}/delivery-review`：读取持久化清单并检测 stale。
- `PUT /tasks/{task_id}/delivery-review/selection`：使用 manifest hash 保存明确选择。

响应包含 `git_writes_performed=false`。

## 非目标与安全边界

- 不执行 `git add`、`commit`、`push`，不创建 PR，不合并分支。
- 不使用任意 Git 参数或用户自由路径。
- 不自动选择文件，不把 pre-existing changes 混入交付。
- 不触碰源仓库 checkout 的 branch、HEAD、index 或 worktree。
- 不合并到 main；此 PR 以 Phase 12.5 分支为 base，待独立审查。

## 测试与验收

### GitHub CI

- Phase 12.6A 功能代码验收 head：`188f708f1c2906a9d16b33a6ef73ab0384aac736`。后续文档同步 commits 推进了 PR #46 的最新 head；Run #1460 对上述功能代码 head 全部通过。
- Actions Run #1460：job `test` **SUCCESS**。
- API / unit、Execution Approval 专项、Phase 11.6 Goal Orchestration、Dashboard E2E 连续三轮全部通过。

### 用户本机验收（2026-12-16）

- 独立 worktree：`/tmp/awos-phase-12-6a-188f708`，PR #46 head `188f708`。
- 临时目录：`/tmp/awos-phase-12-6a.xKpfnf`，用于隔离数据库 / storage。
- 运行结果：

```text
6 passed, 6 deselected, 1 warning in 7.32s
EXIT=0
```

- 6 个通过项由 5 个 `tests/test_delivery_review.py` 用例和 1 个 Chat 浏览器 E2E 组成：`test_chat_delivery_review_selection_and_refresh_are_read_only`。
- 覆盖默认不选中与选择持久化、文件变化后旧选择失效、manifest 外选择拒绝、符号链接不跟随读取、成功且验证通过 + managed workspace 门禁、Chat diff 与刷新恢复，以及源仓库 / task branch 只读。
- 6 个 deselected 是 `-k delivery_review` 将其他无关 Chat E2E 排除，不代表失败。
- Starlette 关于 `httpx` 与 `starlette.testclient` 的 deprecation warning 是非阻断警告。

### Git 与运行环境边界

- 用户在文档同步前确认 PR #46 功能代码 head 为 `188f708`，CI `test` 为 SUCCESS，PR 保持 Draft、未合并。随后仅增加文档记录和 README 入口，PR head 因 docs-only commits 推进；最新文档 head 的 CI 状态需以 PR Checks 页面为准。
- 用户确认 `main` 和本机服务未动；本次验收未开启 Git 写操作。
- Phase 12.6A 只读，不执行 `git add`、commit、push、PR 创建或 merge。

`tests/test_delivery_review.py` 覆盖默认未选中、选择持久化、pre-existing 排除、路径穿越过滤、内容变化导致 stale、验证与托管工作区门禁，以及源仓库/任务分支/HEAD/index 保持不变。
