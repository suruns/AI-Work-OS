# Phase 12.4 — 真实 MCP 到受审批执行的端到端验收

## 目标

在一个全新、隔离的临时 Git 仓库和数据库中，验证从真实 Claude Code Master Agent 对话到任务专属 worktree、人工审批、Worker + Bubblewrap 执行，再回到 Master Agent 汇总结果的完整闭环。

基线：`design/phase-12-3-master-agent-workspace-binding`，固定提交 `692bb171629363705627988683e1585e3d70a7b7`。

## 本阶段不做什么

- 不合并到 `main`，不改动既有开发分支。
- 不连接或操作本机现有服务端口。
- 不使用 `bypassPermissions` 或 `--dangerously-skip-permissions`。
- 不让 Master Agent 自行批准执行；审批由验收脚本通过本地 API 显式完成，模拟用户在控制台批准。
- 不在用户真实项目仓库中写入；脚本创建临时 Git 仓库，并在临时目录结束时清理。

## 端到端步骤

1. 创建临时 Git source repository、隔离 SQLite DB、Storage 和 worktree root。
2. 通过 API 注册临时 Repository，并将其绑定到验收 Project，明确设为 default。
3. 创建第一轮 Master Agent 对话：真实 Claude Code 在 Bubblewrap 中调用 `get_project_overview`、`list_tasks`、`request_execution`。
4. 断言 MCP 调用只创建一个任务；任务通过默认 Repository 创建独立 managed worktree，状态为 queued，权限为 configured，审批为 pending。
5. 断言 TaskWorkspace、Repository、Project default binding、ExecutionApproval 的路径和身份一致；审批前 Worker 无法领取任务。
6. 验收脚本显式批准该审批，随后由真实 Worker 在 Bubblewrap 中执行 Claude Code，创建唯一预期文件并通过 verification。
7. 断言源仓库未变化、managed worktree 只含预期变更、TaskWorkspace 仍为 ready，关键审计事件齐全。
8. 创建同一对话的第二轮 Master Agent turn，恢复同一 Claude CLI session；真实调用 `get_task` 与 `list_tasks`，读取 Worker 最终状态并输出固定验收标记。
9. 断言两轮 Master Agent turn 成功、session ID 连续、MCP broker socket 清理、沙箱元数据表明 Bubblewrap 与只读 Master workspace。

## 通过标准

所有断言均通过，脚本退出码为 0，并输出：

```text
PASS: Phase 12.4 real MCP -> managed workspace -> approval -> Worker -> Master summary
master_turns=2 session_continuity=true
task_status=succeeded verification=passed workspace_status=ready
approval_workspace=task-specific source_repository_unchanged=true
sandbox=master:bubblewrap worker:bubblewrap
```

## 证据边界

本脚本使用真实 Claude Code CLI 和 Bubblewrap，但在临时数据库/仓库中运行。它证明系统组件间的集成闭环，不代替真实 UI 浏览器验收，也不证明用户现有服务实例已经部署该提交。