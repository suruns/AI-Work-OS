# Orca 架构研究：对 AI Work OS 的设计启发

**研究对象：** Stably AI Orca（公开仓库与官方文档）  
**研究方式：** 静态阅读源码与文档；未在本环境部署 Orca、运行其测试或进行独立安全审计。  
**研究日期：** 2026-12

## 结论

Orca 的价值不在于一个“Git worktree 管理器”，而在于它把 Repository、Worktree、Execution Host、Agent Session、Orchestration、Diff Review 视为彼此关联但职责独立的资源。AI Work OS 应吸收这些边界，同时保留自身 Master Agent 目标规划、审批、Worker 执行和 Bubblewrap 安全控制。

## 1. Worktree 身份

Orca 将仓库、worktree、执行主机和实例身份分开。目录路径用于定位，但不应被当作永久身份；路径移动或删除后重建时，需要额外实例身份区分。

**对 AI Work OS 的决策：** Repository 使用稳定 UUID；同时记录 execution host、canonical path、Git common directory 和文件系统身份。检测到身份变化时要求重新验证。

## 2. Worktree 创建与清理

Orca 使用后台准备池、排他锁、操作所有权、取消/过期处理，并在清理前重新确认目录身份，避免旧操作误删新创建的资源。

**对 AI Work OS 的决策：** 12.2 引入 operation ID、owner、资源路径、锁 owner/reason 和可恢复状态。取消不代表底层操作已终止；所有权不明时保留资源，不执行破坏性清理。

## 3. Orchestration 对象边界

Orca 将 Run、Task、Dispatch、Worker 和 Gate 分开。Task 可以有多次 Dispatch；执行启动结果不明时，先进入未知/协调状态，而不是简单标记失败。

**对 AI Work OS 的决策：** MasterRun 表示用户目标，Task 表示可验证工作项，后续增加 Dispatch 表示一次执行尝试。采用条件状态迁移、幂等 request/operation ID 和恢复协调。

## 4. Agent Session

Session 包含 provider session ID、实际 cwd、transcript 引用、Agent 类型、权限模式、worktree 关联和生命周期状态。不同 CLI 的 session 标识和恢复能力不同。

**对 AI Work OS 的决策：** 引入 Agent Adapter 能力声明，隔离 Claude Code 专有语义；恢复时使用 Agent 实际 cwd，不使用 UI 初始目录推断。

## 5. Diff Review 与 Attribution

Orca 将评论锚定到文件、diff identity、行范围和 side；并发评论变更通过 base snapshot 合并。Attribution 用于区分 Agent 与 Human 的代码来源。

**对 AI Work OS 的决策：** 后续建立基于 diff identity 的审查和证据链；行级 Attribution 属于后续增强，不进入 12.1。

## 6. 多仓库任务

Orca 的 Multi-repo Task Folder 可在一个任务根目录下组合多个仓库 worktree。

**对 AI Work OS 的决策：** 保留 Project 多仓库关系模型，但第一版 Task 明确选择一个 Repository。先把单仓库隔离、恢复和安全清理做好，再做跨仓库任务根目录。

## 7. 不应混淆的隔离层

Worktree 隔离 Git 工作树和分支，不提供 OS 级进程隔离。Orca 的远程执行/VM 与本地工作树也是不同维度。

**对 AI Work OS 的决策：** Git worktree 与现有 Bubblewrap 互补，不能互相替代。Worker/Repair/Verification 必须共享同一个任务工作区边界。

## 8. 适用范围与限制

Orca 的部分 Orchestration 文档标记为 Experimental；公开文档和源码结构不能单独证明所有能力都达到生产成熟度。本文提炼的是架构模式，不将 Orca 的具体实现细节或阈值视为 AI Work OS 的默认标准。

## 参考

- https://github.com/stablyai/orca
- https://orca.dev/docs/model/multi-repo-projects
- https://orca.dev/docs/model/worktrees
- https://orca.dev/docs/model/agent-sessions
- https://orca.dev/docs/model/orchestration
- https://orca.dev/docs/model/annotate-ai-diff
- https://orca.dev/docs/model/attribution
