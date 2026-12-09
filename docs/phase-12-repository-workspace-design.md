# Phase 12：仓库与工作区管理设计

## 1. 背景与目标

截至 Phase 11.6，AI Work OS 已具备 Chat-first Master Agent 编排、项目管理、Worker 执行、审批、验证、Bubblewrap 隔离和可追溯结果。但项目目前主要通过 Project.workspace_path / Task.workspace_path 指向同一个既有目录。多个任务可能读写同一工作树；系统尚未提供受控的仓库登记、任务级 Git worktree 隔离、变更审查/合并及安全回收闭环。

Phase 12 将 AI Work OS 从“任务执行控制面”推进为“可管理代码仓库的工作控制面”。

目标：
- 登记并验证 Worker 主机上已存在的 Git 仓库，不擅自 clone、不猜测凭据、不上传仓库内容。
- 将项目与一个或多个已登记仓库关联。
- 为选择启用隔离的任务创建独立 Git worktree 和专属分支，避免任务间共享写工作树。
- 记录基线 commit、工作分支、变更摘要、验证结果和合并状态，提供可审查证据。
- 仅在显式审批后合并；合并前重新检查基线、工作树状态和目标分支，拒绝非快进/基线漂移，不自动强推。
- 在任务终态且无运行进程/审批/未提交变更等风险时，安全回收 worktree；保留审计记录。
- 兼容现有项目和任务：未绑定仓库或未启用隔离的任务继续使用现有 workspace 行为。

非目标：
- 不在本阶段实现 GitHub/GitLab PR 自动创建、远端推送或远程凭据管理。
- 不自动 clone 仓库；不扫描用户主目录寻找仓库。
- 不自动合并、不自动删除分支、不强制清理脏工作区。
- 不改变 Master Agent 的目标编排语义，不替换现有审批、Worker、Bubblewrap。
- 不允许用户输入任意 Git 命令或任意文件系统路径来绕过服务端策略。

## 2. 核心概念与数据模型

### 2.1 Repository（仓库登记）

建议新增 repositories 表：
- id UUID 主键
- name / slug（唯一 slug）
- canonical_path（绝对、规范化的本机仓库路径）
- default_branch（登记时探测到的默认分支名；后续可显式刷新）
- current_head（最近一次探测的 HEAD SHA，仅为观测值）
- status：active | unavailable | archived
- last_verified_at、last_error、创建/更新时间

路径是 Worker 所在主机的本地路径，不是浏览器客户端路径。登记接口必须由服务端验证路径存在、目录类型、Git worktree/repository 身份、bare 状态、HEAD、默认分支及工作树状态。使用 Git 命令参数数组执行，禁止 shell 拼接；设置受控环境（禁用 system/global config、禁止交互、限制协议），对命令设置超时。

仓库路径必须规范化并拒绝符号链接入口；拒绝位于 AI Work OS 自身 storage/worktree 管理根目录内的路径，避免递归登记。不要在 API 响应或日志中返回仓库配置、remote URL 中的凭据或环境变量。

### 2.2 ProjectRepository（项目关联）

新增关联表 project_repositories：
- project_id、repository_id 复合唯一约束
- is_default、created_at

一个项目可以关联多个仓库，但 Phase 12 第一版每个任务必须明确选择一个仓库（或继承项目唯一默认仓库）；存在多个候选且无默认值时拒绝创建隔离任务，不猜测。

### 2.3 TaskWorkspace（任务工作区）

新增 task_workspaces 表，保留完整生命周期和审计：
- id、task_id（唯一）、repository_id
- workspace_path（系统生成的 worktree 绝对路径）
- branch_name、base_branch、base_commit
- head_commit、merge_commit
- status：provisioning | ready | running | review_required | approved | merging | merged | cleanup_pending | cleaned | failed | retained
- dirty_state / change_summary（仅记录经过 Git 检查的摘要，不记录敏感文件内容）
- created_at、updated_at、merged_at、cleaned_at、last_error

对状态迁移采用显式服务层校验；数据库记录即使 worktree 已删除也保留，不能物理删除审计记录。

### 2.4 现有模型兼容

- Project.workspace_path 保留作为项目默认/传统工作区，不在本阶段移除。
- Task.workspace_path 继续作为 Worker 的有效工作目录；启用隔离时，在任务入队前将其设为系统创建的 worktree 路径。
- 新增外键均可空或通过新表实现，采用 additive migration；旧数据库启动后不要求用户手工重建。
- 已存在任务不自动迁移到 worktree；任务运行中不得更改其 workspace_path。
- 不把 worktree 路径误认为项目根仓库路径。

## 3. 生命周期与安全边界

### 3.1 登记仓库

1. 用户从项目管理页面选择“添加仓库”，输入 Worker 主机上的绝对路径和显示名称。
2. API 对路径执行严格规范化、目录/权限检查和 Git 探测。
3. 验证仓库非 bare、HEAD 存在、分支可解析；对已有 worktree 的仓库识别 common git dir。
4. 检查路径未被其他 Repository 以不同身份重复登记。
5. 保存仓库信息和探测结果。登记操作只读，不修改仓库文件、分支、remote 或配置。

Git 探测统一使用安全封装：固定可执行文件、参数数组、超时、受控环境、无交互；禁止从远程 URL 推断或访问凭据。

### 3.2 创建任务工作区

1. Master Agent 创建任务时显式指定 repository，或从项目的唯一默认仓库继承。
2. Worker claim 任务前，在数据库事务/租约保护下创建 TaskWorkspace(provisioning) 记录，防止重复创建。
3. 读取目标基线分支的 commit SHA；生成确定性但不可由用户注入的分支名 ai-work-os/task/<task-id>。
4. 在受控 storage 子目录（例如 storage/worktrees/<repository-id>/<task-id>）运行 git worktree add -b ...，基于已记录的 SHA 创建隔离工作树。
5. 验证 worktree 的 Git common dir、分支、HEAD 与登记信息匹配，再将 Task.workspace_path 指向该目录并标记 ready。
6. 任一步失败均 fail closed：任务不得退回共享工作区继续写入；记录失败原因并清理本次创建的、已验证属于本任务的部分资源。

路径安全：worktree 根目录必须由服务端配置并规范化；每个 task 路径必须是其严格子路径；拒绝已有路径、符号链接、路径穿越和不属于本仓库的 Git worktree。创建/清理时使用锁或数据库唯一约束防止并发竞态。

### 3.3 执行、验证与变更审查

- Worker/Repair/Verification 继续使用现有执行器与 Bubblewrap；Bubblewrap 只挂载任务 worktree，不挂载其他任务 worktree。
- Plan 模式保持只读；configured 模式只允许在当前任务 worktree 内写入。
- 任务完成后采集：基线 SHA、当前 HEAD、分支名、变更文件列表、staged/unstaged/untracked 状态、验证命令结果。
- 对删除、重命名、二进制文件、超大 diff、敏感路径（凭据、密钥、私钥、.env 等）进行明确标记；不将敏感文件内容复制到事件、日志或 API 响应。
- 若有未提交改动，默认保留在 worktree 并进入 review_required；不得自动丢弃或自动 commit。
- 提供只读 diff/状态 API，限制响应大小并对敏感内容脱敏；完整审查界面在后续 UI 切片交付。

### 3.4 审批与合并

- 合并必须是独立、显式的用户动作，并复用 ExecutionApproval 的审批机制；任务成功不等于允许合并。
- 审批绑定 repository、task_workspace、base branch、base commit、head commit 和 diff 摘要。任何绑定内容变化均使审批失效，必须重新审查/审批。
- 合并前确认：任务非运行态、验证通过、worktree 属于目标仓库、分支/HEAD 未漂移、工作树无未提交改动、目标分支 HEAD 仍等于审批记录的 base commit。
- 第一版仅支持本地快进合并（目标分支可从 base commit 快进到任务 head）；目标分支已前进时拒绝合并并要求重新基线/人工处理。
- 不执行 git push、git reset --hard、git clean -fdx、force push 或自动 rebase。
- 合并操作必须使用仓库级锁，记录合并前后 SHA 和结果；中断后通过 Git 状态恢复判定，不盲目重试。
- 不满足条件时保留 worktree 并返回可操作错误，不进行破坏性补救。

### 3.5 回收与保留

自动回收仅在全部条件满足时允许：
- TaskWorkspace 状态为 merged，或用户显式放弃并再次确认；
- 任务/Worker/Repair/Verification 进程均已终止；
- 无待处理审批、无未提交变更、无未追踪文件；
- worktree 路径及 Git 元数据确认归属当前 task/repository；
- 经过路径 containment 检查，删除目标不是仓库根目录、用户目录或 storage 根目录。

第一版默认保留 worktree；只提供显式“清理已合并工作区”操作。若存在未合并或脏改动，拒绝清理并标记 retained。清理仅使用 git worktree remove，不得对用户路径执行递归删除；清理后验证 Git worktree 列表并保留 TaskWorkspace 审计记录。

## 4. API 与 UI 切片

### Slice 12.1：登记与项目绑定（先交付）
- POST /repositories：只读验证并登记现有仓库。
- GET /repositories、GET /repositories/{id}：仓库列表/详情与最近验证状态。
- POST /projects/{id}/repositories：绑定仓库并可设默认。
- DELETE /projects/{id}/repositories/{repository_id}：仅解除关联；若有活动任务工作区则返回 409。
- 项目管理页新增仓库关联区域，所有文案中文。
- 不新增 clone/push/merge/worktree 自动行为。

### Slice 12.2：任务级 worktree provisioning
- 新增 TaskWorkspace 模型、additive schema migration、Git service 封装。
- 任务创建参数支持显式 repository/workspace isolation。
- Worker claim 时创建 worktree；失败时 fail closed。
- 增加并发、路径穿越、符号链接、已有路径、Git 命令超时和恢复测试。

### Slice 12.3：证据、审查与审批合并
- 记录基线/head/diff 摘要与验证状态。
- 提供只读状态/diff API。
- 增加审批绑定和本地快进合并服务；默认不开启自动合并。

### Slice 12.4：清理与 UI 闭环
- 工作区状态、变更审查、显式合并/保留/清理操作。
- 审计历史、错误恢复和真实 Linux/Bubblewrap E2E。
- 全流程验收后才考虑默认启用隔离工作区。

## 5. 配置建议

- AI_WORK_OS_WORKTREE_ROOT：默认 <AI_WORK_OS_STORAGE>/worktrees，必须位于受控 storage 目录。
- AI_WORK_OS_GIT_BIN：可选 Git 可执行文件覆盖；默认从固定系统 PATH 解析。
- AI_WORK_OS_WORKTREE_MODE：off | opt_in，默认 off；兼容已有任务。
- 所有 Git 操作设置超时上限；不支持通过环境变量开启 shell 执行或关闭安全检查。

## 6. 验收门槛

### 功能
- 登记合法仓库、拒绝非仓库/bare/不可访问/符号链接路径。
- 一个项目绑定多个仓库；默认仓库选择明确；解绑活动仓库返回 409。
- 两个并行任务创建不同 worktree/分支，彼此文件变更互不可见，原始工作树保持不变。
- Worker/Repair/Verification 都只在对应任务 worktree 工作。
- 任务失败/取消/进程崩溃时可恢复 provisioning 状态，不重复创建分支或污染共享目录。
- 成功任务生成可核验变更证据；验证失败不允许合并。
- 审批后快进合并成功；审批后 HEAD/diff/base 改变、目标分支前进、工作树脏、冲突时均拒绝合并。
- 未合并/脏 worktree 不可清理；已合并 worktree 显式清理后审计记录仍存在。

### 安全
- 路径穿越、符号链接逃逸、外部 worktree 元数据注入均被拒绝。
- Git 不读取 system/global 配置，不执行 shell，不交互，不访问网络。
- Bubblewrap 中任务只能看到自己的 worktree 和已授权 runtime；不得看到其他任务 worktree 或用户凭据。
- 不使用 --dangerously-skip-permissions，不允许失败后退回无隔离执行。
- 日志/API 不泄漏 remote 凭据、环境变量或敏感文件内容。

### 兼容与质量
- 旧数据库 additive migration 测试通过；旧项目/任务行为保持不变。
- 单元/API 测试、完整 Phase 11.6 acceptance、Dashboard E2E 三轮通过。
- 用户本机 Linux + Claude CLI + Bubblewrap 真实任务验收通过。
- CI 与本机真实验收全部通过后，分阶段合并；在此之前不修改主干、不触碰用户运行服务。

## 7. 实施顺序与决策

1. 先完成 Slice 12.1，建立可信 Repository 身份与项目关联，不同时引入 Git 写操作。
2. 对 Git service 做独立安全审查和 adversarial tests 后再进入 Slice 12.2。
3. worktree 默认 opt-in；通过并行任务真实验收后才扩大启用范围。
4. 合并与清理是高风险操作，必须与普通任务成功状态分离，采用显式审批和独立审计。
5. 每个 Slice 独立分支/PR/CI/本机验收；任何失败均停止，不绕过门禁。


## 8. Orca 源码研究后的设计修订（2026-12）

本节将 Orca（Stably AI）源码研究转化为 AI Work OS 的设计约束。研究范围为公开源码与官方文档静态阅读，不代表对 Orca 的部署、运行或安全审计。

### 8.1 Repository 身份不是路径

路径仅是定位信息，不是永久身份。Repository 记录应同时保存：
- 稳定的 AI Work OS repository UUID；
- Worker execution host 标识；
- canonical root path（当前定位）；
- Git common directory 的规范化路径及文件系统身份（device/inode）；
- 最近一次只读探测得到的 HEAD、当前分支、默认分支推断来源和验证时间。

同一 common Git directory 下的 linked worktree 必须识别为同一 Repository；路径移动、删除后重建或 inode 变化时，不得静默沿用旧身份。探测结果发生身份变化时标记 unavailable/identity_changed，要求显式重新验证。

### 8.2 资源生命周期必须有所有权与操作记录

借鉴 Orca Worktree Preparation Pool、排他锁和清理前身份复核：
- 后续 worktree 创建引入 operation_id、owner_task_id、repository_id、目标路径和状态；
- 锁需记录 owner 与 reason，避免不同任务误删/覆盖；
- 取消请求不等于底层 Git 操作已停止；只有确认进程结束和资源状态后才允许释放锁；
- 清理前重新核验 Git common dir、worktree path、设备号/inode 和任务所有权；
- 身份不明、锁归属不明或清理结果不明时 fail closed，保留资源供人工检查；
- 后台准备/预热可以作为后续性能优化，不纳入 12.1。

### 8.3 Task、Dispatch、Worker 和 Run 的职责分离

沿用 Orca Orchestration 的概念边界，但映射到现有 AI Work OS：
- MasterRun：用户目标及持久化编排上下文；
- Task：DAG 中可验证的工作项；
- Dispatch：一次 Worker/Agent 执行尝试（后续模型补齐）；
- Worker：承载执行的进程/执行主机；
- TaskWorkspace：Task 所拥有的隔离工作区。

同一个 Task 的重试应创建新的 Dispatch 记录，而不是覆盖先前执行尝试。状态迁移采用集中式合法转换和条件更新。无法确认 Worker 是否已启动时使用明确的 unknown/reconciliation 状态，不把不确定性折叠成 failed，也不盲目重复启动。

### 8.4 幂等与并发控制

所有会创建/修改工作区资源的 API 在进入 12.2 后都应具备 request_id / operation_id 和 payload fingerprint：
- 同一调用者、同一 request_id、同一 payload 返回同一操作结果；
- 同一 request_id 但 payload 不同则拒绝；
- 数据库唯一约束和仓库级锁共同防止并发重复创建；
- 关键状态迁移使用 expected-old-state 条件更新；
- 对外部 Git 操作，先持久化 intent，再执行，再记录观察到的结果；崩溃恢复时先 reconcile。

12.1 的只读登记不引入通用 Mutation Receipt 表，但 Repository canonical identity 唯一性必须由服务层检查和数据库约束共同保护。

### 8.5 Agent Session Adapter

Session 不只是 session_id。未来统一记录 adapter/provider、provider_session_id、transcript reference（若 CLI 提供）、实际 cwd、task/dispatch/worktree 关联、permission mode、恢复能力和来源。恢复必须使用 Agent 实际执行 cwd，不得默认使用 UI 或终端初始目录。

每种 CLI Adapter 必须声明 capabilities（例如 resume、interrupt、structured output），Master Agent 只依赖统一接口，不硬编码 Claude Code 的 session 语义。Session hibernation 不进入 Phase 12 初期范围。

### 8.6 Diff Review 与 Attribution

未来 Diff Review 应把评论锚定在 repository/worktree、文件、diff identity、side 和行范围上；并发更新使用 base snapshot/增量合并，避免桌面与移动端互相覆盖。代码来源 Attribution 可在后续记录 Agent/Human 行级来源，但本地审计元数据不得写入 Git，也不得替代 Git diff 和验证证据。

### 8.7 隔离层次

- Git worktree：隔离分支与工作树内容；
- Bubblewrap：隔离执行进程可见的文件系统、HOME、临时目录和网络；
- Agent Adapter/Session：管理 CLI 生命周期和恢复能力；
- Master Agent：管理目标、计划、审批和验收。

任何一层都不能替代另一层。尤其 worktree 不等同 OS sandbox。

### 8.8 12.1 的具体实现边界

12.1 只登记 Worker 主机上用户明确给出的既有 Git 仓库，并提供项目绑定 API。只读探测不得执行 fetch、clone、checkout、reset、config 写入或任何 remote URL 访问；不得读取/返回 remote URL。仓库身份以 Git common directory + 文件系统身份为核心，canonical path 仅作为可变定位信息。UI 在 12.1 后续小步补齐，运行中的任务行为保持不变。
