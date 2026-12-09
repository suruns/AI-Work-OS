from __future__ import annotations

import os
import shutil
import socket
import stat
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base, SessionLocal
from .models import Project, Task, utcnow

router = APIRouter(tags=["repositories"])


class Repository(Base):
    __tablename__ = "repositories"
    __table_args__ = (
        UniqueConstraint("execution_host_id", "canonical_path", name="uq_repositories_host_path"),
        UniqueConstraint(
            "execution_host_id", "git_common_dir", "common_dev", "common_ino",
            name="uq_repositories_host_git_identity",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    canonical_path: Mapped[str] = mapped_column(Text, nullable=False)
    git_common_dir: Mapped[str] = mapped_column(Text, nullable=False)
    common_dev: Mapped[int] = mapped_column(Integer, nullable=False)
    common_ino: Mapped[int] = mapped_column(Integer, nullable=False)
    root_dev: Mapped[int] = mapped_column(Integer, nullable=False)
    root_ino: Mapped[int] = mapped_column(Integer, nullable=False)
    execution_host_id: Mapped[str] = mapped_column(String(160), nullable=False)
    default_branch: Mapped[str | None] = mapped_column(String(255), nullable=True)
    default_branch_source: Mapped[str] = mapped_column(String(32), nullable=False)
    current_branch: Mapped[str | None] = mapped_column(String(255), nullable=True)
    current_head: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="active")
    last_verified_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)


class ProjectRepository(Base):
    __tablename__ = "project_repositories"
    __table_args__ = (
        UniqueConstraint("project_id", "repository_id", name="uq_project_repositories_pair"),
        Index(
            "uq_project_repositories_one_default",
            "project_id",
            unique=True,
            sqlite_where=text("is_default = 1"),
            postgresql_where=text("is_default = true"),
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True)
    repository_id: Mapped[str] = mapped_column(ForeignKey("repositories.id", ondelete="RESTRICT"), nullable=False, index=True)
    is_default: Mapped[bool] = mapped_column(nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class RepositoryCreate(BaseModel):
    name: str = Field(min_length=1, max_length=160)
    path: str = Field(min_length=1, max_length=4096)

    @field_validator("name", "path")
    @classmethod
    def reject_nul(cls, value: str) -> str:
        if chr(0) in value:
            raise ValueError("字段不能包含 NUL 字符")
        return value


class ProjectRepositoryCreate(BaseModel):
    repository_id: str = Field(min_length=1, max_length=36)
    is_default: bool = False


def _git_environment() -> dict[str, str]:
    env = {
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
    return env


def _git_bin() -> str:
    configured = os.environ.get("AI_WORK_OS_GIT_BIN")
    candidate = configured or shutil.which("git")
    if not candidate:
        raise HTTPException(status_code=503, detail="服务器未找到 Git 可执行文件。")
    resolved = Path(candidate).resolve()
    if not resolved.is_file() or not os.access(resolved, os.X_OK):
        raise HTTPException(status_code=503, detail="配置的 Git 可执行文件不可用。")
    return str(resolved)


def _run_git(path: Path, *args: str) -> str:
    try:
        timeout = min(30, max(1, int(os.environ.get("AI_WORK_OS_GIT_PROBE_TIMEOUT_SECONDS", "8"))))
    except ValueError as exc:
        raise HTTPException(status_code=503, detail="Git 检查超时配置无效。") from exc
    try:
        result = subprocess.run(
            [_git_bin(), "-C", str(path), *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            shell=False,
            env=_git_environment(),
        )
    except subprocess.TimeoutExpired as exc:
        raise HTTPException(status_code=422, detail="Git 仓库检查超时。") from exc
    except OSError as exc:
        raise HTTPException(status_code=503, detail="无法启动 Git 仓库检查。") from exc
    if result.returncode != 0:
        # stderr can contain repository paths or configuration details; do not echo it to API clients.
        raise HTTPException(status_code=422, detail="指定路径不是可读取的 Git 仓库，或仓库状态不可验证。")
    return result.stdout.strip()


def _reject_symlink_components(path: Path) -> None:
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current = current / part
        try:
            mode = current.lstat().st_mode
        except OSError as exc:
            raise HTTPException(status_code=422, detail="仓库路径不存在或不可访问。") from exc
        if stat.S_ISLNK(mode):
            raise HTTPException(status_code=422, detail="仓库路径不能经过符号链接。")


def _inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def inspect_repository(raw_path: str) -> dict:
    try:
        supplied = Path(raw_path)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail="仓库路径格式无效。") from exc
    if not supplied.is_absolute():
        raise HTTPException(status_code=422, detail="仓库路径必须是服务器上的绝对路径。")
    if ".." in supplied.parts:
        raise HTTPException(status_code=422, detail="仓库路径不能包含上级目录跳转。")
    lexical = Path(os.path.abspath(str(supplied)))
    _reject_symlink_components(lexical)
    try:
        canonical = lexical.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise HTTPException(status_code=422, detail="仓库路径不存在或不可访问。") from exc
    if not canonical.is_dir():
        raise HTTPException(status_code=422, detail="仓库路径必须是目录。")

    storage = Path(os.environ.get("AI_WORK_OS_STORAGE", "./storage")).resolve()
    managed_root = (storage / "worktrees").resolve()
    if _inside(canonical, storage) or _inside(canonical, managed_root):
        raise HTTPException(status_code=422, detail="不能登记 AI Work OS 自身的存储或工作区管理目录。")

    if _run_git(canonical, "rev-parse", "--is-bare-repository") == "true":
        raise HTTPException(status_code=422, detail="暂不支持 bare Git 仓库。")
    top = Path(_run_git(canonical, "rev-parse", "--show-toplevel")).resolve()
    if top != canonical:
        raise HTTPException(status_code=422, detail="请登记 Git 仓库根目录，而不是仓库内的子目录。")

    head = _run_git(canonical, "rev-parse", "--verify", "HEAD")
    if len(head) not in {40, 64} or any(ch not in "0123456789abcdef" for ch in head.lower()):
        raise HTTPException(status_code=422, detail="无法验证仓库 HEAD。")

    common_raw = _run_git(canonical, "rev-parse", "--path-format=absolute", "--git-common-dir")
    common_dir = Path(common_raw)
    if not common_dir.is_absolute():
        common_dir = canonical / common_dir
    try:
        common_dir = common_dir.resolve(strict=True)
        common_stat = common_dir.stat()
        root_stat = canonical.stat()
    except (OSError, RuntimeError) as exc:
        raise HTTPException(status_code=422, detail="Git 仓库元数据身份不可验证。") from exc

    default_branch = None
    default_source = "unavailable"
    try:
        default_branch = _run_git(canonical, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD")
        if default_branch.startswith("origin/"):
            default_branch = default_branch.removeprefix("origin/")
            default_source = "origin_head"
    except HTTPException:
        pass
    current_branch = None
    try:
        current_branch = _run_git(canonical, "symbolic-ref", "--quiet", "--short", "HEAD") or None
    except HTTPException:
        pass
    if default_branch is None and current_branch:
        default_branch = current_branch
        default_source = "current_branch_fallback"

    return {
        "canonical_path": str(canonical),
        "git_common_dir": str(common_dir),
        "common_dev": int(common_stat.st_dev),
        "common_ino": int(common_stat.st_ino),
        "root_dev": int(root_stat.st_dev),
        "root_ino": int(root_stat.st_ino),
        "execution_host_id": os.environ.get("AI_WORK_OS_EXECUTION_HOST_ID") or socket.gethostname(),
        "default_branch": default_branch,
        "default_branch_source": default_source,
        "current_branch": current_branch,
        "current_head": head.lower(),
        "last_verified_at": datetime.now(timezone.utc),
    }


def repository_payload(repository: Repository) -> dict:
    return {
        "id": repository.id,
        "name": repository.name,
        "path": repository.canonical_path,
        "execution_host_id": repository.execution_host_id,
        "default_branch": repository.default_branch,
        "default_branch_source": repository.default_branch_source,
        "current_branch": repository.current_branch,
        "current_head": repository.current_head,
        "status": repository.status,
        "last_verified_at": repository.last_verified_at,
        "last_error": repository.last_error,
        "created_at": repository.created_at,
        "updated_at": repository.updated_at,
    }


@router.post("/repositories", status_code=201)
def create_repository(body: RepositoryCreate) -> dict:
    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=422, detail="仓库名称不能为空。")
    inspected = inspect_repository(body.path)
    with SessionLocal() as db:
        existing = db.scalar(select(Repository).where(
            (Repository.canonical_path == inspected["canonical_path"])
            | (
                (Repository.execution_host_id == inspected["execution_host_id"])
                & (Repository.git_common_dir == inspected["git_common_dir"])
                & (Repository.common_dev == inspected["common_dev"])
                & (Repository.common_ino == inspected["common_ino"])
            )
        ))
        if existing:
            raise HTTPException(status_code=409, detail="该 Git 仓库已登记；请从仓库列表中管理现有记录。")
        repository = Repository(name=name, **inspected)
        db.add(repository)
        try:
            db.commit()
        except IntegrityError as exc:
            db.rollback()
            raise HTTPException(status_code=409, detail="该 Git 仓库已被并发登记。") from exc
        db.refresh(repository)
        return repository_payload(repository)


@router.get("/repositories")
def list_repositories() -> list[dict]:
    with SessionLocal() as db:
        records = list(db.scalars(select(Repository).order_by(Repository.created_at.desc())))
        return [repository_payload(item) for item in records]


@router.get("/repositories/{repository_id}")
def get_repository(repository_id: str) -> dict:
    with SessionLocal() as db:
        repository = db.get(Repository, repository_id)
        if repository is None:
            raise HTTPException(status_code=404, detail="仓库登记不存在。")
        return repository_payload(repository)


@router.post("/projects/{project_id}/repositories", status_code=201)
def attach_project_repository(project_id: str, body: ProjectRepositoryCreate) -> dict:
    with SessionLocal() as db:
        if db.get(Project, project_id) is None:
            raise HTTPException(status_code=404, detail="项目不存在。")
        repository = db.get(Repository, body.repository_id)
        if repository is None or repository.status != "active":
            raise HTTPException(status_code=404, detail="仓库不存在或不可用。")
        link = db.scalar(select(ProjectRepository).where(
            ProjectRepository.project_id == project_id,
            ProjectRepository.repository_id == body.repository_id,
        ))
        if link is None:
            link = ProjectRepository(project_id=project_id, repository_id=body.repository_id)
            db.add(link)
        if body.is_default:
            for previous in db.scalars(select(ProjectRepository).where(
                ProjectRepository.project_id == project_id
            )):
                previous.is_default = False
            link.is_default = True
        try:
            db.commit()
        except IntegrityError as exc:
            db.rollback()
            raise HTTPException(status_code=409, detail="项目默认仓库发生并发冲突，请刷新后重试。") from exc
        db.refresh(link)
        return {
            "project_id": link.project_id,
            "repository": repository_payload(repository),
            "is_default": link.is_default,
            "created_at": link.created_at,
        }


@router.get("/projects/{project_id}/repositories")
def list_project_repositories(project_id: str) -> list[dict]:
    with SessionLocal() as db:
        if db.get(Project, project_id) is None:
            raise HTTPException(status_code=404, detail="项目不存在。")
        rows = db.execute(
            select(ProjectRepository, Repository)
            .join(Repository, Repository.id == ProjectRepository.repository_id)
            .where(ProjectRepository.project_id == project_id)
            .order_by(ProjectRepository.is_default.desc(), Repository.name)
        ).all()
        return [{
            "project_id": link.project_id,
            "repository": repository_payload(repository),
            "is_default": link.is_default,
            "created_at": link.created_at,
        } for link, repository in rows]


@router.delete("/projects/{project_id}/repositories/{repository_id}")
def detach_project_repository(project_id: str, repository_id: str) -> dict:
    with SessionLocal() as db:
        link = db.scalar(select(ProjectRepository).where(
            ProjectRepository.project_id == project_id,
            ProjectRepository.repository_id == repository_id,
        ))
        if link is None:
            raise HTTPException(status_code=404, detail="项目尚未关联该仓库。")
        repository = db.get(Repository, repository_id)
        if repository is not None:
            active_tasks = list(db.scalars(select(Task).where(
                Task.project_id == project_id,
                Task.status.in_(["queued", "running"]),
                Task.workspace_path == repository.canonical_path,
            )))
            if active_tasks:
                raise HTTPException(status_code=409, detail="仍有活动任务使用该仓库，暂不能解除关联。")
        was_default = link.is_default
        db.delete(link)
        db.commit()
        return {"project_id": project_id, "repository_id": repository_id, "detached": True, "was_default": was_default}
