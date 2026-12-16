from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select

from ai_work_os import api as api_module
from ai_work_os.api import app
from ai_work_os.db import SessionLocal
from ai_work_os.models import DeliveryReview, Task
from ai_work_os.workspaces import TaskWorkspace
from fastapi.testclient import TestClient

client = TestClient(app)


def _git(path: Path, *args: str, env: dict | None = None) -> str:
    result = subprocess.run(
        ["git", "-C", str(path), *args],
        capture_output=True, text=True, check=True, env=env,
    )
    return result.stdout.strip()


def _ready_task(tmp_path: Path, monkeypatch):
    storage = tmp_path / "storage"
    storage.mkdir()
    monkeypatch.setenv("AI_WORK_OS_STORAGE", str(storage))
    monkeypatch.setenv("AI_WORK_OS_WORKTREE_ROOT", str(storage / "worktrees"))
    monkeypatch.setattr(api_module, "STORAGE", storage)

    source = tmp_path / "source"
    source.mkdir()
    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Delivery Review Test",
        "GIT_AUTHOR_EMAIL": "delivery-review@example.invalid",
        "GIT_COMMITTER_NAME": "Delivery Review Test",
        "GIT_COMMITTER_EMAIL": "delivery-review@example.invalid",
    }
    _git(source, "init", "-b", "main", env=env)
    (source / "README.md").write_text("baseline\n", encoding="utf-8")
    (source / "preexisting.txt").write_text("baseline\n", encoding="utf-8")
    _git(source, "add", ".", env=env)
    _git(source, "commit", "-m", "baseline", env=env)

    project_response = client.post("/projects", json={
        "name": "交付审查测试", "slug": f"delivery-review-{uuid4().hex}",
        "workspace_path": str(source),
    })
    assert project_response.status_code == 201, project_response.text
    project = project_response.json()
    repository_response = client.post("/repositories", json={
        "name": "delivery-review-fixture", "path": str(source),
    })
    assert repository_response.status_code == 201, repository_response.text
    repository = repository_response.json()
    attached = client.post(
        f"/projects/{project['id']}/repositories",
        json={"repository_id": repository["id"], "is_default": True},
    )
    assert attached.status_code == 201, attached.text

    task_response = client.post("/tasks", json={
        "project_id": project["id"], "title": "交付审查任务",
        "prompt": "生成一个文件并完成验证。",
        "workspace_path": str(source), "permission_mode": "plan",
    })
    assert task_response.status_code == 201, task_response.text
    task = task_response.json()
    provisioned = client.post(
        f"/tasks/{task['id']}/workspace", json={"repository_id": repository["id"]},
    )
    assert provisioned.status_code == 201, provisioned.text
    workspace = Path(provisioned.json()["workspace_path"])
    (workspace / "new.txt").write_text("task output\n", encoding="utf-8")
    (workspace / "preexisting.txt").write_text("preexisting edit\n", encoding="utf-8")
    task_dir = storage / "tasks" / task["id"]
    task_dir.mkdir(parents=True)
    (task_dir / "workspace_changes.json").write_text(json.dumps({
        "available": True,
        "changed_during_task": ["new.txt", "preexisting.txt", "../escape"],
        "preexisting_changes": ["preexisting.txt"],
        "final_changes": ["new.txt", "preexisting.txt"],
    }), encoding="utf-8")
    with SessionLocal() as db:
        record = db.get(Task, task["id"])
        record.status = "succeeded"
        record.verification_status = "passed"
        db.commit()
    return task["id"], source, workspace, storage


def test_delivery_review_defaults_unselected_and_persists_selection(tmp_path, monkeypatch):
    task_id, source, workspace, storage = _ready_task(tmp_path, monkeypatch)
    before_head = _git(workspace, "rev-parse", "HEAD")
    before_source_head = _git(source, "rev-parse", "HEAD")
    before_source_branch = _git(source, "branch", "--show-current")
    before_source_status = _git(source, "status", "--porcelain")
    before_branch = _git(workspace, "branch", "--show-current")
    before_index = _git(workspace, "diff", "--cached", "--name-only")

    created = client.post(f"/tasks/{task_id}/delivery-review", json={})
    assert created.status_code == 201, created.text
    review = created.json()
    assert review["git_writes_performed"] is False
    assert review["selected_paths"] == []
    files = {item["path"]: item for item in review["files"]}
    assert files["new.txt"]["selectable"] is True
    assert files["new.txt"]["selected"] is False
    assert files["preexisting.txt"]["selectable"] is False
    assert "任务开始前已有修改" in files["preexisting.txt"]["excluded_reason"]
    assert "../escape" not in files

    selected = client.put(
        f"/tasks/{task_id}/delivery-review/selection",
        json={"manifest_hash": review["manifest_hash"], "selected_paths": ["new.txt"]},
    )
    assert selected.status_code == 200, selected.text
    assert selected.json()["selected_paths"] == ["new.txt"]
    restored = client.get(f"/tasks/{task_id}/delivery-review")
    assert restored.status_code == 200
    assert restored.json()["selected_paths"] == ["new.txt"]
    assert restored.json()["files"][0]["selected"] is True

    assert _git(workspace, "rev-parse", "HEAD") == before_head
    assert _git(workspace, "branch", "--show-current") == before_branch
    assert _git(workspace, "diff", "--cached", "--name-only") == before_index == ""
    assert _git(source, "rev-parse", "HEAD") == before_source_head
    assert _git(source, "branch", "--show-current") == before_source_branch
    assert _git(source, "status", "--porcelain") == before_source_status == ""


def test_delivery_review_invalidates_selection_when_file_changes(tmp_path, monkeypatch):
    task_id, _, workspace, _ = _ready_task(tmp_path, monkeypatch)
    created = client.post(f"/tasks/{task_id}/delivery-review", json={})
    review = created.json()
    selected = client.put(
        f"/tasks/{task_id}/delivery-review/selection",
        json={"manifest_hash": review["manifest_hash"], "selected_paths": ["new.txt"]},
    )
    assert selected.status_code == 200

    (workspace / "new.txt").write_text("changed after review\n", encoding="utf-8")
    refreshed = client.get(f"/tasks/{task_id}/delivery-review")
    assert refreshed.status_code == 200
    assert refreshed.json()["status"] == "stale"
    assert refreshed.json()["refresh_required"] is True
    assert refreshed.json()["selected_paths"] == []
    stale_selection = client.put(
        f"/tasks/{task_id}/delivery-review/selection",
        json={"manifest_hash": review["manifest_hash"], "selected_paths": ["new.txt"]},
    )
    assert stale_selection.status_code == 409


def test_delivery_review_rejects_symlink_files_without_following_targets(tmp_path, monkeypatch):
    task_id, _, workspace, storage = _ready_task(tmp_path, monkeypatch)
    outside = tmp_path / "outside-secret.txt"
    outside.write_text("must not be read\\n", encoding="utf-8")
    (workspace / "linked.txt").symlink_to(outside)
    report_path = storage / "tasks" / task_id / "workspace_changes.json"
    report = json.loads(report_path.read_text(encoding="utf-8"))
    report["changed_during_task"].append("linked.txt")
    report["final_changes"].append("linked.txt")
    report_path.write_text(json.dumps(report), encoding="utf-8")

    created = client.post(f"/tasks/{task_id}/delivery-review", json={})
    assert created.status_code == 201, created.text
    linked = next(item for item in created.json()["files"] if item["path"] == "linked.txt")
    assert linked["selectable"] is False
    assert linked["fingerprint"] is None
    assert "符号链接" in linked["excluded_reason"]
    assert "must not be read" not in json.dumps(created.json(), ensure_ascii=False)


def test_delivery_review_requires_verified_success_and_managed_workspace(tmp_path, monkeypatch):
    task_id, _, _, _ = _ready_task(tmp_path, monkeypatch)
    with SessionLocal() as db:
        task = db.get(Task, task_id)
        task.verification_status = "failed"
        db.commit()
    failed = client.post(f"/tasks/{task_id}/delivery-review", json={})
    assert failed.status_code == 409

    with SessionLocal() as db:
        task = db.get(Task, task_id)
        task.verification_status = "passed"
        workspace = db.scalar(select(TaskWorkspace).where(TaskWorkspace.task_id == task_id))
        workspace.status = "retained"
        db.commit()
    retained = client.post(f"/tasks/{task_id}/delivery-review", json={})
    assert retained.status_code == 409


def test_delivery_review_rejects_selection_outside_manifest(tmp_path, monkeypatch):
    task_id, _, _, _ = _ready_task(tmp_path, monkeypatch)
    review = client.post(f"/tasks/{task_id}/delivery-review", json={}).json()
    response = client.put(
        f"/tasks/{task_id}/delivery-review/selection",
        json={"manifest_hash": review["manifest_hash"], "selected_paths": ["README.md", "../../outside"]},
    )
    assert response.status_code == 422
