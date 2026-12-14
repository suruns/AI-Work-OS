from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import os
import shutil
import socket
import stat
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import DateTime, ForeignKey, String, Text, UniqueConstraint, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base, SessionLocal
from .models import Task, TaskEvent, utcnow
from .repositories import ProjectRepository, Repository, inspect_repository

router = APIRouter(tags=["task-workspaces"])


class TaskWorkspace(Base):
    __tablename__ = "task_workspaces"
    __table_args__ = (
        UniqueConstraint("task_id", name="uq_task_workspaces_task"),
        UniqueConstraint("repository_id", "branch_name", name="uq_task_workspaces_repo_branch"),
        UniqueConstraint("workspace_path", name="uq_task_workspaces_path"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    task_id: Mapped[str] = mapped_column(ForeignKey("tasks.id", ondelete="RESTRICT"), nullable=False)
    repository_id: Mapped[str] = mapped_column(ForeignKey("repositories.id", ondelete="RESTRICT"), nullable=False)
    operation_id: Mapped[str] = mapped_column(String(36), nullable=False, unique=True)
    owner_task_id: Mapped[str] = mapped_column(String(36), nullable=False)
    execution_host_id: Mapped[str] = mapped_column(String(160), nullable=False)
    workspace_path: Mapped[str] = mapped_column(Text, nullable=False)
    branch_name: Mapped[str] = mapped_column(String(255), nullable=False)
    base_branch: Mapped[str] = mapped_column(String(255), nullable=False)
    base_commit: Mapped[str] = mapped_column(String(64), nullable=False)
    common_dir: Mapped[str] = mapped_column(Text, nullable=False)
    common_dev: Mapped[int] = mapped_column(nullable=False)
    common_ino: Mapped[int] = mapped_column(nullable=False)
    root_dev: Mapped[int] = mapped_column(nullable=False)
    root_ino: Mapped[int] = mapped_column(nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="provisioning")
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)
    ready_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class WorkspaceProvisionRequest(BaseModel):
    repository_id: str = Field(min_length=1, max_length=36)


def _git_environment() -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_PROTOCOL_FROM_USER": "0",
        "GIT_ALLOW_PROTOCOL": "file",
        "LC_ALL": "C",
    }


def _git_bin() -> str:
    configured = os.environ.get("AI_WORK_OS_GIT_BIN")
    candidate = configured or shutil.which("git")
    if not candidate:
        raise RuntimeError("Git executable unavailable")
    resolved = Path(candidate).resolve(strict=True)
    if not resolved.is_file() or not os.access(resolved, os.X_OK):
        raise RuntimeError("Git executable unavailable")
    return str(resolved)


def _git(path: Path, *args: str) -> str:
    timeout = min(60, max(1, int(os.environ.get("AI_WORK_OS_GIT_PROBE_TIMEOUT_SECONDS", "8"))))
    result = subprocess.run(
        [_git_bin(), "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "-C", str(path), *args],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace", timeout=timeout,
        check=False, shell=False, env=_git_environment(),
    )
    if result.returncode:
        raise RuntimeError("Git workspace operation failed")
    return result.stdout.strip()


def _inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _reject_symlink_components(path: Path) -> None:
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current = current / part
        try:
            mode = current.lstat().st_mode
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(mode):
            raise RuntimeError("workspace path traverses a symbolic link")


def _worktree_root() -> Path:
    configured = os.environ.get("AI_WORK_OS_WORKTREE_ROOT")
    if configured:
        root = Path(configured).expanduser()
    else:
        storage = Path(os.environ.get("AI_WORK_OS_STORAGE", "./storage")).expanduser()
        root = storage / "worktrees"
    if not root.is_absolute():
        root = Path.cwd() / root
    root = Path(os.path.abspath(root))
    _reject_symlink_components(root)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    root = root.resolve(strict=True)
    storage = Path(os.environ.get("AI_WORK_OS_STORAGE", "./storage")).resolve()
    if not _inside(root, storage) or root == storage:
        raise RuntimeError("worktree root must be a strict child of AI_WORK_OS_STORAGE")
    return root


def _payload(record: TaskWorkspace) -> dict:
    return {
        "id": record.id, "task_id": record.task_id, "repository_id": record.repository_id,
        "operation_id": record.operation_id, "owner_task_id": record.owner_task_id,
        "execution_host_id": record.execution_host_id, "workspace_path": record.workspace_path,
        "branch_name": record.branch_name, "base_branch": record.base_branch,
        "base_commit": record.base_commit, "status": record.status,
        "last_error": record.last_error, "created_at": record.created_at,
        "updated_at": record.updated_at, "ready_at": record.ready_at,
    }


def _verify_registered_repository(repository: Repository) -> dict:
    observed = inspect_repository(repository.canonical_path)
    identity_matches = (
        observed["execution_host_id"] == repository.execution_host_id
        and observed["git_common_dir"] == repository.git_common_dir
        and observed["common_dev"] == repository.common_dev
        and observed["common_ino"] == repository.common_ino
        and observed["root_dev"] == repository.root_dev
        and observed["root_ino"] == repository.root_ino
    )
    if not identity_matches:
        raise RuntimeError("registered repository identity changed; explicit re-registration is required")
    if repository.execution_host_id != (os.environ.get("AI_WORK_OS_EXECUTION_HOST_ID") or socket.gethostname()):
        raise RuntimeError("repository belongs to a different execution host")
    return observed


def _verify_worktree(record: TaskWorkspace, repository: Repository, *, require_base_head: bool = True) -> bool:
    path = Path(record.workspace_path)
    if not path.exists() or path.is_symlink() or not path.is_dir():
        return False
    _reject_symlink_components(path)
    root = _worktree_root()
    resolved = path.resolve(strict=True)
    if not _inside(resolved, root) or resolved == root:
        raise RuntimeError("worktree path escaped managed root")
    common = Path(_git(resolved, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve(strict=True)
    top = Path(_git(resolved, "rev-parse", "--show-toplevel")).resolve(strict=True)
    branch = _git(resolved, "symbolic-ref", "--quiet", "--short", "HEAD")
    head = _git(resolved, "rev-parse", "--verify", "HEAD")
    info = resolved.stat()
    listed = _git(Path(repository.canonical_path), "worktree", "list", "--porcelain", "-z")
    registered_paths = {
        entry.removeprefix("worktree ") for entry in listed.split("\0")
        if entry.startswith("worktree ")
    }
    return (
        top == resolved and str(resolved) in registered_paths
        and common == Path(repository.git_common_dir)
        and branch == record.branch_name
        and (not require_base_head or head == record.base_commit)
        and (record.root_dev == 0 or int(info.st_dev) == record.root_dev)
        and (record.root_ino == 0 or int(info.st_ino) == record.root_ino)
    )


@contextmanager
def _task_workspace_provisioning_lock(task_id: str):
    """Serialize all provisioning attempts for one task before its DB intent is created."""
    lock_root = _worktree_root() / ".locks"
    _reject_symlink_components(lock_root)
    lock_root.mkdir(mode=0o700, exist_ok=True)
    _reject_symlink_components(lock_root)
    lock_name = hashlib.sha256(task_id.encode("utf-8")).hexdigest()
    lock_path = lock_root / f"task-{lock_name}.lock"
    _reject_symlink_components(lock_path)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    acquired = False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        acquired = True
        yield
    finally:
        if acquired:
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def provision_task_workspace(
    task_id: str, repository_id: str, *,
    allow_preparing: bool = False, queue_on_ready: bool = True,
) -> dict:
    # The repository lock below protects Git operations across tasks. This task lock
    # must be acquired earlier so duplicate deliveries cannot race to insert the
    # unique TaskWorkspace row and incorrectly block the winning provisioner.
    with _task_workspace_provisioning_lock(task_id):
        return _provision_task_workspace_locked(
            task_id, repository_id,
            allow_preparing=allow_preparing, queue_on_ready=queue_on_ready,
        )


def _provision_task_workspace_locked(
    task_id: str, repository_id: str, *,
    allow_preparing: bool = False, queue_on_ready: bool = True,
) -> dict:
    with SessionLocal() as db:
        task = db.get(Task, task_id)
        repository = db.get(Repository, repository_id)
        if task is None:
            raise HTTPException(status_code=404, detail="任务不存在。")
        if repository is None or repository.status != "active":
            raise HTTPException(status_code=404, detail="仓库不存在或不可用。")
        if task.project_id is None:
            raise HTTPException(status_code=409, detail="任务必须属于一个项目才能启用仓库工作区。")
        link = db.scalar(select(ProjectRepository).where(
            ProjectRepository.project_id == task.project_id,
            ProjectRepository.repository_id == repository_id,
        ))
        if link is None:
            raise HTTPException(status_code=409, detail="该仓库尚未关联到任务所属项目。")
        existing = db.scalar(select(TaskWorkspace).where(TaskWorkspace.task_id == task_id))
        if existing is not None:
            if existing.repository_id != repository_id:
                raise HTTPException(status_code=409, detail="任务已经绑定其他仓库工作区。")
            if existing.status == "ready":
                try:
                    _verify_registered_repository(repository)
                    identity_valid = (
                        task.workspace_path == existing.workspace_path
                        and _verify_worktree(existing, repository, require_base_head=False)
                    )
                except Exception:
                    identity_valid = False
                if not identity_valid:
                    existing.status = "retained"
                    existing.last_error = "已就绪工作区的路径或 Git 身份发生变化；资源已保留供人工检查。"
                    if task.status in {"queued", "preparing_workspace"}:
                        task.status = "blocked"
                        task.blocked_reason = "隔离工作区身份校验失败；任务未退回共享目录执行。"
                    db.add(TaskEvent(task_id=task.id, event_type="workspace.identity_lost", payload={
                        "workspace_id": existing.id,
                        "operation_id": existing.operation_id,
                        "reason": existing.last_error,
                    }))
                    db.commit()
                    raise HTTPException(status_code=409, detail="工作区身份校验失败；任务已阻止执行，资源已保留。")
                return _payload(existing)
            if existing.status != "provisioning":
                raise HTTPException(status_code=409, detail="工作区处于不可自动恢复状态，请先人工检查。")
            record_id = existing.id
        else:
            if task.status == "queued":
                changed = db.execute(
                    update(Task).where(Task.id == task_id, Task.status == "queued")
                    .values(status="preparing_workspace")
                ).rowcount
                if changed != 1:
                    raise HTTPException(status_code=409, detail="任务状态已变化，请刷新后重试。")
            elif not (allow_preparing and task.status == "preparing_workspace"):
                raise HTTPException(status_code=409, detail="只有尚未执行或由 Master Agent 持有准备锁的任务可以创建隔离工作区。")
            record_id = str(uuid4())
            try:
                observed = _verify_registered_repository(repository)
                if not repository.default_branch:
                    raise RuntimeError("repository has no verified default branch")
                base_commit = _git(Path(repository.canonical_path), "rev-parse", "--verify", f"refs/heads/{repository.default_branch}^{{commit}}")
                root = _worktree_root()
                target = root / repository.id / task.id
                if not _inside(target, root) or target.exists() or target.is_symlink():
                    raise RuntimeError("managed worktree target already exists or is unsafe")
                record = TaskWorkspace(
                    id=record_id, task_id=task.id, repository_id=repository.id,
                    operation_id=str(uuid4()), owner_task_id=task.id,
                    execution_host_id=repository.execution_host_id,
                    workspace_path=str(target), branch_name=f"ai-work-os/task/{task.id}",
                    base_branch=repository.default_branch, base_commit=base_commit,
                    common_dir=observed["git_common_dir"], common_dev=observed["common_dev"],
                    common_ino=observed["common_ino"], root_dev=0, root_ino=0,
                    status="provisioning",
                )
                db.add(record)
                db.add(TaskEvent(task_id=task.id, event_type="workspace.provisioning", payload={
                    "workspace_id": record.id, "operation_id": record.operation_id,
                    "repository_id": repository.id,
                }))
                db.commit()
            except HTTPException:
                db.rollback()
                raise
            except Exception as exc:
                db.rollback()
                db.execute(update(Task).where(Task.id == task_id, Task.status == "preparing_workspace").values(
                    status="blocked", blocked_reason="隔离工作区准备失败；任务未退回共享目录执行。"
                ))
                db.commit()
                raise HTTPException(status_code=422, detail="无法安全准备任务工作区；任务已阻止执行。") from exc

    # The durable provisioning intent is committed before invoking Git.
    with SessionLocal() as db:
        record = db.get(TaskWorkspace, record_id)
        repository = db.get(Repository, repository_id)
        task = db.get(Task, task_id)
        if record is None or repository is None or task is None:
            raise HTTPException(status_code=409, detail="工作区准备记录不完整。")
        if task.status not in {"preparing_workspace", "queued"}:
            raise HTTPException(status_code=409, detail="任务已离开工作区准备状态。")
        fd: int | None = None
        lock_acquired = False
        try:
            lock_root = _worktree_root() / ".locks"
            _reject_symlink_components(lock_root)
            lock_root.mkdir(mode=0o700, exist_ok=True)
            lock_path = lock_root / f"{repository.id}.lock"
            _reject_symlink_components(lock_path)
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
            lock_acquired = True
            target = Path(record.workspace_path)
            if not target.exists():
                _reject_symlink_components(target.parent)
                target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                _reject_symlink_components(target.parent)
                _git(Path(repository.canonical_path), "worktree", "add", "-b", record.branch_name, str(target), record.base_commit)
            if not _verify_worktree(record, repository):
                raise RuntimeError("created worktree identity did not match provisioning intent")
            info = target.stat()
            record.root_dev = int(info.st_dev)
            record.root_ino = int(info.st_ino)
            record.status = "ready"
            record.last_error = None
            record.ready_at = datetime.now(timezone.utc)
            record.updated_at = record.ready_at
            task.workspace_path = str(target)
            if queue_on_ready:
                task.status = "queued"
            task.blocked_reason = None
            db.add(TaskEvent(task_id=task.id, event_type="workspace.ready", payload={
                "workspace_id": record.id, "operation_id": record.operation_id,
                "repository_id": repository.id, "branch_name": record.branch_name,
                "base_commit": record.base_commit,
            }))
            db.commit()
            return _payload(record)
        except HTTPException:
            raise
        except Exception as exc:
            db.rollback()
            current = db.get(TaskWorkspace, record_id)
            current.status = "retained"
            current.last_error = "工作区状态无法确认；资源已保留供人工检查。"
            failed_task = db.get(Task, task_id)
            if failed_task and failed_task.status in {"preparing_workspace", "queued"}:
                failed_task.status = "blocked"
                failed_task.blocked_reason = "隔离工作区状态无法确认；任务未退回共享目录执行。"
            db.add(TaskEvent(task_id=task_id, event_type="workspace.provisioning_failed", payload={
                "workspace_id": record_id, "operation_id": current.operation_id,
                "reason": current.last_error,
            }))
            db.commit()
            raise HTTPException(status_code=422, detail="工作区准备结果无法确认；任务已阻止执行，资源已保留。") from exc
        finally:
            if fd is not None:
                if lock_acquired:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)


@router.post("/tasks/{task_id}/workspace", status_code=201)
def create_task_workspace(task_id: str, body: WorkspaceProvisionRequest) -> dict:
    return provision_task_workspace(task_id, body.repository_id)


@router.get("/tasks/{task_id}/workspace")
def get_task_workspace(task_id: str) -> dict:
    with SessionLocal() as db:
        record = db.scalar(select(TaskWorkspace).where(TaskWorkspace.task_id == task_id))
        if record is None:
            raise HTTPException(status_code=404, detail="任务尚未创建隔离工作区。")
        return _payload(record)
