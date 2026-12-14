from __future__ import annotations

import asyncio
import os
import shutil
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path
from uuid import uuid4


def _git(path: Path, *args: str, env: dict[str, str] | None = None) -> str:
    result = subprocess.run(
        ["git", "-C", str(path), *args], text=True, capture_output=True,
        check=False, env=env,
    )
    if result.returncode:
        raise RuntimeError(f"git {' '.join(args)} failed: {result.stderr}")
    return result.stdout.strip()


def _verification_commands(target_name: str, target_content: str) -> list[str]:
    """Return argv-style verification commands; the worker does not invoke a shell."""
    return [
        f"test -f {shlex.quote(target_name)}",
        f"grep -Fx {shlex.quote(target_content)} {shlex.quote(target_name)}",
    ]


def main() -> int:
    root = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(root / "src"))
    claude_bin = os.getenv("AI_WORK_OS_CLAUDE_BIN", "claude")
    bwrap_bin = os.getenv("AI_WORK_OS_BWRAP_BIN", "bwrap")
    if os.getuid() == 0:
        print("FAIL: Bubblewrap 验收不能以 root 运行")
        return 2
    if shutil.which(claude_bin) is None or shutil.which(bwrap_bin) is None:
        print("FAIL: 需要可用的 Claude Code CLI 与 Bubblewrap")
        return 2
    if not os.getenv("AI_WORK_OS_CLAUDE_MODEL", "").strip():
        print("FAIL: 请设置 AI_WORK_OS_CLAUDE_MODEL")
        return 2
    if os.getenv("AI_WORK_OS_SANDBOX_MODE", "").strip().lower() != "bubblewrap":
        print("FAIL: 请设置 AI_WORK_OS_SANDBOX_MODE=bubblewrap")
        return 2
    os.environ.setdefault("AI_WORK_OS_SANDBOX_NETWORK", "host")

    with tempfile.TemporaryDirectory(prefix="awos-managed-execution-") as temp:
        temp_path = Path(temp)
        source = temp_path / "source-repository"
        source.mkdir()
        storage = temp_path / "storage"
        storage.mkdir()
        os.environ["AI_WORK_OS_DB"] = f"sqlite:///{temp_path / 'awos.db'}"
        os.environ["AI_WORK_OS_STORAGE"] = str(storage)
        os.environ["AI_WORK_OS_WORKTREE_ROOT"] = str(storage / "worktrees")

        git_env = {
            **os.environ,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "AI Work OS Acceptance",
            "GIT_AUTHOR_EMAIL": "acceptance@example.invalid",
            "GIT_COMMITTER_NAME": "AI Work OS Acceptance",
            "GIT_COMMITTER_EMAIL": "acceptance@example.invalid",
        }
        _git(source, "init", "-b", "main", env=git_env)
        (source / "README.md").write_text("managed workspace acceptance fixture\n", encoding="utf-8")
        _git(source, "add", "README.md", env=git_env)
        _git(source, "commit", "-m", "acceptance fixture", env=git_env)
        original_head = _git(source, "rev-parse", "HEAD")

        from sqlalchemy import select
        from fastapi.testclient import TestClient
        from ai_work_os.api import app
        from ai_work_os.db import Base, SessionLocal, engine
        from ai_work_os.models import ExecutionApproval, Project, Task, TaskEvent
        from ai_work_os import worker, workspaces

        Base.metadata.create_all(bind=engine)
        client = TestClient(app)
        with SessionLocal() as db:
            project = Project(
                name="Managed worktree execution acceptance",
                slug=f"managed-execution-{uuid4().hex[:8]}",
                workspace_path=str(source),
                status="active",
            )
            db.add(project)
            db.commit()
            project_id = project.id

        registered = client.post("/repositories", json={
            "name": "managed execution fixture", "path": str(source),
        })
        if registered.status_code != 201:
            raise RuntimeError(f"仓库登记失败：{registered.status_code} {registered.text}")
        repository_id = registered.json()["id"]
        attached = client.post(f"/projects/{project_id}/repositories", json={
            "repository_id": repository_id, "is_default": True,
        })
        if attached.status_code != 201:
            raise RuntimeError(f"项目关联仓库失败：{attached.status_code} {attached.text}")

        target_name = "managed-approval-proof.txt"
        target_content = "仅写入任务专属 worktree"
        created = client.post("/tasks", json={
            "project_id": project_id,
            "title": "managed worktree approved write",
            "prompt": (
                f"请只在当前任务工作区根目录创建 {target_name}。"
                f"文件内容必须严格为：{target_content}\n"
                "只使用 Claude Code 文件编辑工具，不要运行 Shell/Bash，"
                "不要调用 MCP，不要修改或创建其他文件。完成后用简体中文报告。"
            ),
            "workspace_path": str(source),
            "permission_mode": "configured",
            "max_attempts": 1,
            "acceptance_criteria": "目标文件只存在于任务专属 worktree，源仓库保持不变。",
            "verification_commands": _verification_commands(target_name, target_content),
        })
        if created.status_code != 201:
            raise RuntimeError(f"创建任务失败：{created.status_code} {created.text}")
        task_id = created.json()["id"]

        provisioned = workspaces.provision_task_workspace(task_id, repository_id)
        managed_path = Path(provisioned["workspace_path"])
        if provisioned["status"] != "ready" or managed_path == source or not managed_path.is_dir():
            raise RuntimeError(f"任务专属 worktree 未就绪：{provisioned}")
        if _git(managed_path, "rev-parse", "--show-toplevel") != str(managed_path):
            raise RuntimeError("TaskWorkspace 路径不是独立 Git worktree")
        if _git(managed_path, "rev-parse", "HEAD") != original_head:
            raise RuntimeError("managed worktree 未从登记仓库的预期 HEAD 创建")

        requested = client.post(f"/execution-approvals/request/{task_id}")
        if requested.status_code != 200:
            raise RuntimeError(f"managed workspace 审批申请失败：{requested.status_code} {requested.text}")
        approval = requested.json()
        if approval["workspace_path"] != str(managed_path) or not approval.get("scope_valid"):
            raise RuntimeError(f"审批未绑定 task-specific worktree：{approval}")
        worker_id = f"managed-acceptance-{uuid4().hex[:8]}"
        if worker.claim_task(worker_id) is not None:
            raise RuntimeError("待审批任务被 Worker 提前领取")

        approved = client.post(
            f"/execution-approvals/{approval['id']}/approve",
            json={"note": "真实 Claude CLI + Bubblewrap managed-worktree 验收"},
        )
        if approved.status_code != 200 or not approved.json().get("scope_valid"):
            raise RuntimeError(f"managed workspace 审批失败：{approved.status_code} {approved.text}")
        with SessionLocal() as db:
            approval_record = db.get(ExecutionApproval, approval["id"])
            task_record = db.get(Task, task_id)
            if approval_record.workspace_path != task_record.workspace_path:
                raise RuntimeError("持久化审批路径与任务工作区不一致")

        claimed = worker.claim_task(worker_id)
        if claimed != task_id:
            raise RuntimeError(f"批准任务未被 Worker 领取：expected={task_id} actual={claimed}")
        asyncio.run(worker.execute_task(claimed, worker_id))

        with SessionLocal() as db:
            finished = db.get(Task, task_id)
            workspace_record = db.scalar(
                select(workspaces.TaskWorkspace).where(workspaces.TaskWorkspace.task_id == task_id)
            )
            events = list(db.scalars(
                select(TaskEvent).where(TaskEvent.task_id == task_id).order_by(TaskEvent.id)
            ))
        target = managed_path / target_name
        if finished is None or finished.status != "succeeded":
            raise RuntimeError(
                f"Worker 执行未成功：status={finished.status if finished else 'missing'} "
                f"error={finished.error_summary if finished else ''}"
            )
        if finished.verification_status != "passed":
            raise RuntimeError(f"验证未通过：{finished.verification_status}")
        if not target.is_file() or target.read_text(encoding="utf-8").strip() != target_content:
            raise RuntimeError("预期文件未写入 task-specific worktree")
        if (source / target_name).exists() or _git(source, "status", "--porcelain"):
            raise RuntimeError("源仓库被修改；变更未限定在任务 worktree")
        if _git(managed_path, "status", "--porcelain") != f"?? {target_name}":
            raise RuntimeError("任务 worktree 的变更归属不符合预期")
        if _git(source, "rev-parse", "HEAD") != original_head:
            raise RuntimeError("源仓库 HEAD 发生变化")
        if workspace_record is None or workspace_record.status != "ready":
            raise RuntimeError("任务工作区记录未保持 ready 状态")

        event_types = {event.event_type for event in events}
        required = {
            "workspace.provisioning", "workspace.ready",
            "execution.approval_requested", "execution.approval_approved",
            "executor.claimed", "executor.started", "verification.finished", "executor.finished",
        }
        missing = sorted(required - event_types)
        if missing:
            raise RuntimeError(f"缺少工作区/审批/执行审计事件：{missing}")
        start = next((event for event in events if event.event_type == "executor.started"), None)
        command = str((start.payload or {}).get("command", "")) if start else ""
        if (
            start is None
            or (start.payload or {}).get("permission_mode") != "configured"
            or (start.payload or {}).get("mcp_policy") != "deny_all"
            or "acceptEdits" not in command
            or "bypassPermissions" in command
            or "--dangerously-skip-permissions" in command
        ):
            raise RuntimeError("Worker 命令不符合 configured / acceptEdits / deny-all MCP 安全策略")

        print("PASS: managed worktree + execution approval + real Claude CLI + Bubblewrap")
        print(f"task_status={finished.status} verification={finished.verification_status}")
        print(f"workspace_status={workspace_record.status} branch={workspace_record.branch_name}")
        print(f"source_repository_unchanged=true task_changes={_git(managed_path, 'status', '--porcelain')}")
        print(f"audit_events={len(events)} approval_workspace=task-specific")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
