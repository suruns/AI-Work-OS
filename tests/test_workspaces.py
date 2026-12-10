import asyncio
import os
import subprocess
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient

from ai_work_os.api import app
from ai_work_os.db import SessionLocal
from ai_work_os.models import Task
from ai_work_os.workspaces import TaskWorkspace
from ai_work_os.worker import _execute_task

client = TestClient(app)


def make_repository(path):
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-b", "main", str(path)], check=True, capture_output=True)
    (path / "README.md").write_text("workspace fixture\n", encoding="utf-8")
    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "AI Work OS Tests",
        "GIT_AUTHOR_EMAIL": "tests@example.invalid",
        "GIT_COMMITTER_NAME": "AI Work OS Tests",
        "GIT_COMMITTER_EMAIL": "tests@example.invalid",
    }
    subprocess.run(["git", "-C", str(path), "add", "README.md"], check=True, capture_output=True, env=env)
    subprocess.run(["git", "-C", str(path), "commit", "-m", "initial"], check=True, capture_output=True, env=env)
    return path


def create_project_repository_task(tmp_path, monkeypatch):
    storage = tmp_path / "storage"
    monkeypatch.setenv("AI_WORK_OS_STORAGE", str(storage))
    monkeypatch.setenv("AI_WORK_OS_WORKTREE_ROOT", str(storage / "worktrees"))
    repository_path = make_repository(tmp_path / "source")
    repository_response = client.post("/repositories", json={
        "name": "workspace fixture", "path": str(repository_path),
    })
    assert repository_response.status_code == 201, repository_response.text
    repository_id = repository_response.json()["id"]

    project_workspace = tmp_path / "project"
    project_workspace.mkdir()
    project_response = client.post("/projects", json={
        "name": "Workspace project",
        "slug": f"workspace-{uuid4().hex[:10]}",
        "workspace_path": str(project_workspace),
    })
    assert project_response.status_code == 201, project_response.text
    project_id = project_response.json()["id"]
    attached = client.post(f"/projects/{project_id}/repositories", json={
        "repository_id": repository_id, "is_default": True,
    })
    assert attached.status_code == 201, attached.text

    task_response = client.post("/tasks", json={
        "project_id": project_id,
        "title": "isolated workspace task",
        "prompt": "Read README.md",
        "workspace_path": str(project_workspace),
    })
    assert task_response.status_code == 201, task_response.text
    return task_response.json(), repository_id, repository_path


def test_task_workspace_provisions_isolated_checked_out_worktree(tmp_path, monkeypatch):
    task, repository_id, source = create_project_repository_task(tmp_path, monkeypatch)
    hook_marker = tmp_path / "hook-ran"
    hooks = source / ".git" / "hooks"
    hooks.mkdir(exist_ok=True)
    hook = hooks / "post-checkout"
    hook.write_text(f"#!/bin/sh\nprintf ran > {hook_marker}\n", encoding="utf-8")
    hook.chmod(0o755)

    response = client.post(f"/tasks/{task['id']}/workspace", json={"repository_id": repository_id})
    assert response.status_code == 201, response.text
    workspace = response.json()

    assert workspace["status"] == "ready"
    assert workspace["branch_name"] == f"ai-work-os/task/{task['id']}"
    assert workspace["base_branch"] == "main"
    assert (tmp_path / "storage" / "worktrees" / repository_id / task["id"] / "README.md").read_text() == "workspace fixture\n"
    assert source.joinpath("README.md").read_text() == "workspace fixture\n"
    assert not hook_marker.exists(), "repository hook must not execute during worktree provisioning"
    assert subprocess.check_output(["git", "-C", str(source), "branch", "--show-current"], text=True).strip() == "main"

    task_after = client.get(f"/tasks/{task['id']}").json()
    assert task_after["status"] == "queued"
    assert task_after["workspace_path"] == workspace["workspace_path"]

    # A task may legitimately commit changes; that must not invalidate worktree identity.
    worktree = workspace["workspace_path"]
    (Path(worktree) / "result.txt").write_text("task output\\n", encoding="utf-8")
    git_env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "AI Work OS Tests",
        "GIT_AUTHOR_EMAIL": "tests@example.invalid",
        "GIT_COMMITTER_NAME": "AI Work OS Tests",
        "GIT_COMMITTER_EMAIL": "tests@example.invalid",
    }
    subprocess.run(["git", "-C", worktree, "add", "result.txt"], check=True, capture_output=True, env=git_env)
    subprocess.run(["git", "-C", worktree, "commit", "-m", "task result"], check=True, capture_output=True, env=git_env)

    repeated = client.post(f"/tasks/{task['id']}/workspace", json={"repository_id": repository_id})
    assert repeated.status_code == 201, repeated.text
    assert repeated.json()["id"] == workspace["id"]

    with SessionLocal() as db:
        record = db.query(TaskWorkspace).filter_by(task_id=task["id"]).one()
        assert record.status == "ready"
        assert db.get(Task, task["id"]).workspace_path == record.workspace_path


def test_task_workspace_rejects_unbound_repository_and_running_task(tmp_path, monkeypatch):
    task, repository_id, _ = create_project_repository_task(tmp_path, monkeypatch)
    unbound_path = make_repository(tmp_path / "unbound-source")
    unbound = client.post("/repositories", json={
        "name": "unbound repository", "path": str(unbound_path),
    })
    assert unbound.status_code == 201, unbound.text
    unbound_response = client.post(
        f"/tasks/{task['id']}/workspace",
        json={"repository_id": unbound.json()["id"]},
    )
    assert unbound_response.status_code == 409

    with SessionLocal() as db:
        row = db.get(Task, task["id"])
        row.status = "running"
        db.commit()

    response = client.post(f"/tasks/{task['id']}/workspace", json={"repository_id": repository_id})
    assert response.status_code == 409
    assert client.get(f"/tasks/{task['id']}/workspace").status_code == 404



def test_ready_workspace_path_replacement_is_detected_and_blocks_task(tmp_path, monkeypatch):
    task, repository_id, _ = create_project_repository_task(tmp_path, monkeypatch)
    response = client.post(
        f"/tasks/{task['id']}/workspace",
        json={"repository_id": repository_id},
    )
    assert response.status_code == 201, response.text
    workspace = response.json()
    original_path = Path(workspace["workspace_path"])
    displaced_path = original_path.with_name(original_path.name + "-displaced")
    original_path.rename(displaced_path)
    original_path.mkdir()
    (original_path / "README.md").write_text("replacement directory\\n", encoding="utf-8")

    repeated = client.post(
        f"/tasks/{task['id']}/workspace",
        json={"repository_id": repository_id},
    )
    assert repeated.status_code == 409, repeated.text
    task_after = client.get(f"/tasks/{task['id']}").json()
    assert task_after["status"] == "blocked"
    assert task_after["workspace_path"] == workspace["workspace_path"]

    with SessionLocal() as db:
        record = db.query(TaskWorkspace).filter_by(task_id=task["id"]).one()
        assert record.status == "retained"
        assert "身份" in record.last_error


def test_worker_blocks_execution_when_ready_worktree_identity_is_replaced(tmp_path, monkeypatch):
    task, repository_id, _ = create_project_repository_task(tmp_path, monkeypatch)
    response = client.post(
        f"/tasks/{task['id']}/workspace",
        json={"repository_id": repository_id},
    )
    assert response.status_code == 201, response.text
    workspace = response.json()
    original_path = Path(workspace["workspace_path"])
    displaced_path = original_path.with_name(original_path.name + "-displaced")
    original_path.rename(displaced_path)
    original_path.mkdir()
    (original_path / "README.md").write_text("replacement\\n", encoding="utf-8")

    worker_id = "workspace-preflight-test"
    with SessionLocal() as db:
        row = db.get(Task, task["id"])
        row.status = "running"
        row.worker_id = worker_id
        db.commit()

    asyncio.run(_execute_task(task["id"], worker_id))

    task_after = client.get(f"/tasks/{task['id']}").json()
    assert task_after["status"] == "blocked"
    assert "Worker 未启动 Agent" in task_after["blocked_reason"]

    with SessionLocal() as db:
        record = db.query(TaskWorkspace).filter_by(task_id=task["id"]).one()
        assert record.status == "retained"
        events = db.query(__import__("ai_work_os.models", fromlist=["TaskEvent"]).TaskEvent).filter_by(
            task_id=task["id"], event_type="workspace.execution_blocked"
        ).all()
        assert len(events) == 1
        assert events[0].payload["process_started"] is False
