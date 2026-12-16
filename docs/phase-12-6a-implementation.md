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

## 测试

`tests/test_delivery_review.py` 覆盖默认未选中、选择持久化、pre-existing 排除、路径穿越过滤、内容变化导致 stale、验证与托管工作区门禁，以及源仓库/任务分支/HEAD/index 保持不变。
