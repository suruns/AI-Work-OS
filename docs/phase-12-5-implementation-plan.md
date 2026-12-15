# Phase 12.5：Chat Console 与任务生命周期闭环

## 目标

让用户在同一个项目对话中完成“提出目标 → Master Agent 创建任务 → 用户审批 → Worker 执行 → 查看日志与差异 → 验证结果与审计”的完整闭环。用户可见文案使用简体中文。

本阶段基于 Phase 12.3b 的 task-specific managed worktree、执行审批绑定与 Bubblewrap 执行边界；不改变审批安全模型，不引入自动批准。

## 当前基线与缺口

- `chat.html` 已提供持久化对话、Master Agent 轮次、目标进度和 Agent 活动事件的 1.5 秒轮询。
- `execution_approval.py` 已提供本机来源校验、审批范围校验，以及 list / approve / reject / revoke API。
- `api.py` 已提供任务事件、任务诊断、工作区变更报告和逐文件 diff API。
- 现有审批卡片只在 `/dashboard`，Chat 页面没有可操作的审批界面。
- 任务与对话的显式关联目前依赖 `MasterRunTask`；普通对话中的独立 `request_execution` 不一定建立 MasterRun，因此 Chat 缺少可靠的任务归属查询。不能用“同项目的所有任务”冒充“当前对话的任务”。

## 实施范围

### 1. 持久化对话—任务关联

新增唯一约束的 ConversationTask 关联记录，至少包含 conversation_id、task_id、created_at。Master Agent MCP 创建任务时，使用当前 AgentTurn.conversation_id 建立关联；同一任务重试不得产生重复关联。工作流创建时，其成员任务也必须关联到当前对话。

关联写入必须与任务创建的持久化边界保持一致；关联失败不能让 UI 靠猜测或项目范围查询来补全。已有 MasterRunTask 继续承担目标级 required 语义，不用它替代对话关联。

### 2. 对话任务查询 API

提供 conversation-scoped 的只读接口，返回当前对话关联的任务摘要、审批状态、验证状态、工作区状态和更新时间。必须校验对话存在；不得返回其他对话或其他项目的任务。

任务事件与变更详情继续复用现有任务事件、workspace-changes 和 workspace-diff 能力；必要时增加分页/增量读取，不复制原始敏感输出到对话消息。

### 3. Chat 内审批

在当前对话的任务卡片中展示待审批申请的完整关键范围：任务说明、task-specific workspace、验收标准、验证命令、权限模式、审批到期时间和有效范围状态。提供明确的批准、拒绝操作；批准前二次确认。批准与拒绝调用现有本机审批 API，不能绕过 scope hash、workspace identity、TTL 或 loopback/Origin 校验。

审批完成后立即刷新对话任务状态；任务仍须由 Worker 正常领取，UI 不得把“已批准”显示成“已开始”。

### 4. 执行过程与完成证据

Chat 任务卡片持续显示 queued / running / terminal 状态、verification 状态、审批状态和 task workspace。提供事件时间线、stdout/stderr 产物入口、变更文件列表及逐文件 diff。仅显示服务端持久化证据；区分“无变更”“报告不可用”和“尚未生成报告”。

终态摘要至少展示：任务状态、验证通过/失败数量、变更文件数量、审批结论、工作区分支，以及错误摘要（如有）。不得仅凭 Agent 自述推断成功。

### 5. 交互与恢复

切换对话时清除旧任务状态；轮询期间防止重复请求和旧对话响应覆盖当前界面。审批/执行期间刷新页面后，关联任务、审批状态、日志和差异仍可从持久化 API 恢复。保留现有项目选择与对话语义。

## 实施进度

<details>



### 已实现（本机真实验收已通过）

- 新增 `ConversationTask` 持久化关联，唯一约束防止同一对话重复关联同一任务。
- 普通 MCP 任务、`request_execution`、工作流成员任务均与当前 `AgentTurn.conversation_id` 关联；managed workspace 在首次持久化任务/幂等收据时同步建立关联，准备失败或取消后仍可在原对话追踪。
- 缺少有效 AgentTurn、对话不存在或任务项目与对话项目不匹配时 fail closed。
- 新增 `GET /conversations/{conversation_id}/tasks`，只返回显式关联且项目范围一致的任务；包含审批、验证和 workspace 摘要。
- Chat 增加对话任务卡片、任务范围查看、审批批准/拒绝二次确认、状态轮询、事件与产物查看、工作区文件 diff。
- 增加 API / MCP 关联隔离与幂等测试，以及浏览器端 Chat 审批和 diff E2E 测试。
- 为既有 `MasterRunTask` 和 `MasterRunWorkflow` 关联任务增加启动时回填，避免升级后旧目标任务从 Chat 任务列表消失。
- 新增真实端到端验收脚本 `scripts/acceptance/phase_12_5_chat_lifecycle.py`：真实 Master Agent MCP 创建托管工作区任务，浏览器在 Chat 中批准，真实 Worker + Claude CLI + Bubblewrap 执行，再从 Chat 查看事件、产物和 diff。脚本不直接调用审批 API。

### 本机真实验收命令

先在独立 worktree 中安装项目 E2E 依赖并准备 Chromium（如尚未安装）：

```bash
python -m pip install -e ".[dev,e2e]"
python -m playwright install chromium
```

然后使用真实 Claude Code + Bubblewrap 运行完整 Chat 生命周期验收：

```bash
AI_WORK_OS_CLAUDE_MODEL=deepseek-flash \
AI_WORK_OS_SANDBOX_MODE=bubblewrap \
AI_WORK_OS_SANDBOX_NETWORK=host \
PYTHONPATH="$PWD/src" \
python scripts/acceptance/phase_12_5_chat_lifecycle.py
```

脚本会自行创建并清理临时 Git 仓库、SQLite 数据库、Storage 和隔离 API 服务，不使用现有服务端口或项目目录。

### 本机真实验收结果

已在独立 worktree（`/tmp/awos-phase-12-5-hardening-cfbe6dd`，HEAD `cfbe6dd`）中使用真实 Master Agent MCP、真实 Claude CLI 和 Bubblewrap 执行完整验收并通过（`EXIT=0`）。首次运行因未设置必需的 `AI_WORK_OS_CLAUDE_MODEL` 环境变量而由前置检查退出；设置既有值 `deepseek-flash` 后通过，未修改模型配置文件，也未使用权限绕过参数。

- 两轮 Master Agent 回合保持同一 session（`session_continuity=true`）；第一轮工具调用包含 `request_execution`，第二轮为 `get_task,list_tasks`。
- 浏览器在 Chat 页面完成审批；审批范围为 task-specific workspace，源仓库保持不变（`source_repository_unchanged=true`）。
- Worker 在 Bubblewrap 中执行成功（`task_status=succeeded`、`verification=passed`、`workspace_status=ready`），只修改 task worktree，任务改动为 `?? phase-12-5-proof.txt`。
- Chat 证据可展示任务事件、产物与 `phase-12-5-proof.txt` 的 diff；审批后 broker socket 已清理。

验收输出确认：`master_turns=2`、`session_continuity=true`；Chat 审批绑定 task-specific workspace；Worker `task_status=succeeded`、`verification=passed`、`workspace_status=ready`；Master 与 Worker 均使用 Bubblewrap；Chat 显示 `phase-12-5-proof.txt` 变更；`source_repository_unchanged=true`、`broker_socket_cleanup=passed`。独立执行 `tests/test_execution_approval.py`：32 passed。

验收过程中发现并修复：managed linked worktree 的共享 Git 元数据位于工作区之外，导致只读快照沙箱内 `git rev-parse` 失败、Chat 差异不可用。现在快照沙箱会只读挂载经数据库校验的共享 Git 目录（仅 `execution_kind=snapshot`；任务执行沙箱仍不挂载），并新增单元测试与真实 Bubblewrap 回归测试。

### 尚未完成

- 最新 head `333415f` 的 GitHub Actions Run #1438 全部通过：API / unit、Execution Approval 专项、Phase 11.6 Goal Orchestration，以及 Dashboard E2E 连续三轮。
- 审批过期与 scope 变化不可批准、拒绝后 Worker 不可领取已由 API / 审批测试和浏览器 E2E 覆盖。
- 新增浏览器回归测试，验证待审批、执行中、已完成三种任务状态及审批 / 验证信息在页面刷新后均从持久化数据恢复。


</details>

## 验收门槛

1. 单元/API：ConversationTask 幂等关联、跨对话隔离、工作流成员关联、审批状态与任务状态一致性、workspace diff 路径校验。
2. 浏览器 E2E：在 Chat 页面提交真实写入请求，看到待审批卡片；通过 Chat 页面批准；看到 Worker 执行状态变化；查看事件、文件差异和最终验证结果；待审批、运行中、完成状态刷新恢复。
3. 拒绝路径：Chat 页面拒绝后 Worker 不得领取任务；过期或 scope 变化时不能批准；已运行任务不能撤销授权冒充停止。
4. 刷新恢复：在待审批、运行中、完成后三个时点刷新页面，状态与持久化数据一致。
5. 真实执行：使用独立临时 Git 仓库、独立 SQLite / Storage、真实 Claude CLI + Bubblewrap；验证只修改 task-specific worktree，源仓库保持不变。
6. 全量回归：非 E2E 测试全过；浏览器 E2E 至少连续 3 轮；真实 CLI / Bubblewrap opt-in 验收通过。

## 非目标与安全边界

- 本阶段不合并到 main，不改 main。
- 不自动批准，不新增权限绕过，不使用 `--dangerously-skip-permissions`。
- 不触碰现有本机服务或端口 `:8000`、`:8010`、`:8020`。
- 不清理或覆盖用户本机文件、数据库或工作区。
- 不将其他对话或同项目全部任务混入当前对话视图。
