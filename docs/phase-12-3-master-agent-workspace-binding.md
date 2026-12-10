# Phase 12.3 — Master Agent task/workspace binding design

## Status and scope

This document defines the next implementation slice on top of Phase 12.1–12.3. It is deliberately a design gate: no task-creation behavior changes until the race, recovery, and workflow semantics below are implemented and tested.

Current behavior:
- MCP `create_task`, `create_workflow`, and `request_execution` create tasks with `Task.workspace_path = Project.workspace_path`.
- Phase 12.2 can provision a task worktree through the explicit workspace API.
- Phase 12.3 makes Worker fail closed when a managed workspace record exists but its identity is invalid.
- Therefore, Worker identity enforcement alone does not make Master Agent-created tasks use isolated worktrees.

## Goals

1. A Master Agent task for a project with an explicitly selected default repository must never be claimed against the shared project directory while its worktree is being prepared.
2. The task's workspace path, repository identity, worktree identity, approval scope, and idempotency receipt must agree.
3. A provisioning failure must leave a durable blocked task and retained resource evidence; it must not fall back to the shared directory.
4. Projects without a default repository retain current behavior for backward compatibility.
5. The Master Agent must report a task as queued only after the workspace lifecycle reaches a safe, durable state.

## Non-goals for this slice

- Automatically choosing among multiple non-default repositories.
- Automatically merging one workflow task's changes into another task's branch.
- Automatic worktree deletion or cleanup.
- Diff review, commit/push, or merge automation.
- Changing user approval policy or introducing automatic approval.

## Repository selection

- Resolve only the `ProjectRepository` row explicitly marked `is_default` for the current bound project.
- Require the linked `Repository` to be active and revalidate its host, canonical path, Git common directory, and filesystem identity using the Phase 12.1 verifier.
- Do not infer a repository from a task prompt, project directory name, most-recent repository, or arbitrary first result.
- If there is no default repository, preserve the legacy project-workspace path.
- If a default link exists but the repository is stale, unavailable, or invalid, fail closed; do not silently fall back to the shared project directory.

## Creation lifecycle and race prevention

The task must not be visible to the Worker as `queued` until its workspace is ready.

Required state progression:

```text
create request
  -> durable task + idempotency intent (preparing_workspace)
  -> durable TaskWorkspace provisioning intent
  -> Git worktree provision + identity verification
  -> task.workspace_path updated to managed path
  -> (for request_execution) approval scope created against managed path
  -> task becomes queued
  -> Worker preflight identity verification
```

Implementation requirements:
- The initial task row and MCP request receipt must be durable before external Git operations begin.
- A retry with the same JSON-RPC request ID and identical arguments must resume or return the same task; it must never create a duplicate task or a second worktree.
- Reusing a request ID with different arguments, project, or tool name remains a hard error.
- The Worker claim query must continue to claim only `queued` tasks. `preparing_workspace` must not be claimable.
- Workspace provisioning must accept a task already in `preparing_workspace` only through the internal creation workflow; the public endpoint must not let arbitrary callers seize or mutate another task's preparation.
- Only after the managed workspace is verified may the task be made `queued`.
- For `request_execution`, create the approval record only after the final workspace path is known. Its `workspace_path` and scope hash must bind to that managed path. No approval may be created or retained for the old shared path.
- If the process crashes at any stage, a deterministic retry/recovery path must inspect the durable intent and either complete safely or mark the task blocked with retained evidence.
- Never auto-delete a partially created worktree during recovery.

## Workflow semantics (explicitly deferred)

A DAG with dependent tasks cannot simply receive one unrelated worktree per task: downstream tasks would not see upstream changes. Conversely, putting all tasks in one worktree weakens task-level isolation and ownership.

Before enabling automatic workspaces for `create_workflow`, a separate design must choose and test one of:
- dependency-aware branch handoff with explicit verified commits/merge receipts; or
- a workflow-scoped workspace with serialized task execution and clear attribution boundaries.

Until that is implemented, workflow creation must not silently claim that dependent tasks have isolated, composable workspaces. The implementation should preserve existing behavior only where the project has no default repository; when a default repository is configured, return a clear actionable error for unsupported automatic workflow workspace provisioning.

## Security and integrity constraints

- Repository selection is project-bound; no caller-supplied `repository_id` or `workspace_path` is accepted from MCP tools.
- Keep Git subprocess invocation shell-free, time-bounded, non-interactive, protocol-restricted, and hooks-disabled.
- Keep repository/worktree locks and durable provisioning intent.
- Verify worktree path containment, Git common-dir identity, registered worktree path, branch, owner task, execution host, and filesystem device/inode before execution.
- A changed HEAD after task execution begins is valid; a replaced path or changed Git identity is not.
- On any uncertainty, block and retain. Never route execution back to the shared project directory.
- Legacy tasks without a TaskWorkspace record remain supported.

## Acceptance criteria

1. With one valid default repository, Master Agent `create_task` creates exactly one task and one managed worktree; the task is never claimable while preparation is in progress.
2. With no default repository, `create_task` remains backward compatible and uses the existing project workspace.
3. A stale/default repository identity blocks creation and does not fall back to the project workspace.
4. Repeating the same JSON-RPC request after success returns the same task/workspace; repeating during interrupted provisioning resumes safely without duplicates.
5. Reusing a request ID with changed arguments remains rejected.
6. `request_execution` approval scope is calculated from the managed workspace path, and approval cannot be used against the shared project directory.
7. Simulated crashes before Git creation, after Git creation, and before final task queueing recover deterministically or fail closed with retained resources.
8. Worker preflight still blocks a replaced worktree before starting Claude.
9. Projects with a default repository cannot create a workflow that would silently violate the selected workflow workspace semantics.
10. Full API/unit suite, Phase 11.6 goal acceptance, Dashboard E2E (three runs), and a real Linux + Claude CLI + Bubblewrap acceptance all pass.

## Planned implementation split

- 12.3a: Worker identity enforcement (PR #37).
- 12.3b: Master Agent standalone task + approval workspace binding and durable idempotent provisioning.
- 12.3c: workflow workspace semantics and dependency handoff.
- 12.4: diff review, attribution, and evidence.
- 12.5: Chinese workspace UI and lifecycle controls.
