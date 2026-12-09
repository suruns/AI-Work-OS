import os
import subprocess
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from ai_work_os.api import app
from ai_work_os import repositories as repository_module
from ai_work_os.db import SessionLocal
from ai_work_os.models import Project, Task

client = TestClient(app)


def make_git_repo(path, *, branch="main"):
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-b", branch, str(path)], check=True, capture_output=True)
    (path / "README.md").write_text("repository fixture\n", encoding="utf-8")
    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "AI Work OS Tests",
        "GIT_AUTHOR_EMAIL": "tests@example.invalid",
        "GIT_COMMITTER_NAME": "AI Work OS Tests",
        "GIT_COMMITTER_EMAIL": "tests@example.invalid",
    }
    subprocess.run(
        ["git", "-C", str(path), "add", "README.md"],
        check=True, capture_output=True, env=env,
    )
    subprocess.run(
        ["git", "-C", str(path), "commit", "-m", "initial"],
        check=True, capture_output=True, env=env,
    )
    return path


def test_register_repository_is_read_only_and_returns_identity(tmp_path, monkeypatch):
    repo_path = make_git_repo(tmp_path / "repo")
    monkeypatch.setenv("AI_WORK_OS_STORAGE", str(tmp_path / "storage"))

    before = subprocess.check_output(
        ["git", "-C", str(repo_path), "rev-parse", "HEAD"], text=True
    ).strip()
    response = client.post("/repositories", json={"name": "测试仓库", "path": str(repo_path)})

    assert response.status_code == 201, response.text
    payload = response.json()
    assert payload["name"] == "测试仓库"
    assert payload["path"] == str(repo_path)
    assert payload["current_head"] == before
    assert payload["current_branch"] == "main"
    assert payload["default_branch"] == "main"
    assert payload["default_branch_source"] == "current_branch_fallback"
    assert payload["execution_host_id"]
    assert payload["status"] == "active"
    after = subprocess.check_output(
        ["git", "-C", str(repo_path), "rev-parse", "HEAD"], text=True
    ).strip()
    assert after == before


def test_register_repository_supports_sha256_object_format(tmp_path, monkeypatch):
    repo_path = tmp_path / "sha256-repo"
    repo_path.mkdir()
    initialized = subprocess.run(
        ["git", "init", "--object-format=sha256", "-b", "main", str(repo_path)],
        capture_output=True,
    )
    if initialized.returncode != 0:
        pytest.skip("installed Git does not support SHA-256 object format")
    (repo_path / "README.md").write_text("sha256 repository\\n", encoding="utf-8")
    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "AI Work OS Tests",
        "GIT_AUTHOR_EMAIL": "tests@example.invalid",
        "GIT_COMMITTER_NAME": "AI Work OS Tests",
        "GIT_COMMITTER_EMAIL": "tests@example.invalid",
    }
    subprocess.run(["git", "-C", str(repo_path), "add", "README.md"], check=True, capture_output=True, env=env)
    subprocess.run(["git", "-C", str(repo_path), "commit", "-m", "initial"], check=True, capture_output=True, env=env)
    monkeypatch.setenv("AI_WORK_OS_STORAGE", str(tmp_path / "storage"))

    response = client.post("/repositories", json={"name": "sha256", "path": str(repo_path)})
    assert response.status_code == 201, response.text
    assert len(response.json()["current_head"]) == 64


def test_register_repository_rejects_nul_path():
    response = client.post("/repositories", content=b'{"name":"bad","path":"/tmp/bad\\u0000path"}', headers={"Content-Type":"application/json"})
    assert response.status_code == 422


def test_register_repository_rejects_path_inside_storage(tmp_path, monkeypatch):
    storage = tmp_path / "storage"
    repo_path = make_git_repo(storage / "repo")
    monkeypatch.setenv("AI_WORK_OS_STORAGE", str(storage))
    response = client.post("/repositories", json={"name": "managed", "path": str(repo_path)})
    assert response.status_code == 422


def test_register_repository_rejects_relative_path(tmp_path):
    response = client.post("/repositories", json={"name": "relative", "path": "relative/repo"})
    assert response.status_code == 422


def test_register_repository_rejects_symlink_entry(tmp_path):
    repo_path = make_git_repo(tmp_path / "repo")
    link = tmp_path / "repo-link"
    link.symlink_to(repo_path, target_is_directory=True)
    response = client.post("/repositories", json={"name": "symlink", "path": str(link)})
    assert response.status_code == 422
    assert "符号链接" in response.json()["detail"]


def test_register_repository_rejects_parent_traversal_even_with_symlink(tmp_path):
    repo_path = make_git_repo(tmp_path / "repo")
    link = tmp_path / "link"
    link.symlink_to(tmp_path, target_is_directory=True)
    supplied = link / ".." / "repo"
    response = client.post("/repositories", json={"name": "traversal", "path": str(supplied)})
    assert response.status_code == 422
    assert "上级目录跳转" in response.json()["detail"]


def test_register_repository_rejects_repository_subdirectory(tmp_path):
    repo_path = make_git_repo(tmp_path / "repo")
    nested = repo_path / "nested"
    nested.mkdir()
    response = client.post("/repositories", json={"name": "nested", "path": str(nested)})
    assert response.status_code == 422


def test_register_repository_rejects_bare_repository(tmp_path):
    bare = tmp_path / "bare.git"
    subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
    response = client.post("/repositories", json={"name": "bare", "path": str(bare)})
    assert response.status_code == 422
    assert "bare" in response.json()["detail"]


def test_register_repository_rejects_duplicate_common_git_identity(tmp_path, monkeypatch):
    repo_path = make_git_repo(tmp_path / "repo")
    linked_path = tmp_path / "linked"
    subprocess.run(
        ["git", "-C", str(repo_path), "worktree", "add", "-b", "linked-branch", str(linked_path)],
        check=True, capture_output=True,
    )
    monkeypatch.setenv("AI_WORK_OS_STORAGE", str(tmp_path / "storage"))

    first = client.post("/repositories", json={"name": "primary", "path": str(repo_path)})
    assert first.status_code == 201, first.text
    second = client.post("/repositories", json={"name": "linked", "path": str(linked_path)})
    assert second.status_code == 409


def test_project_repository_binding_default_and_active_task_guard(tmp_path, monkeypatch):
    repo_path = make_git_repo(tmp_path / "repo")
    monkeypatch.setenv("AI_WORK_OS_STORAGE", str(tmp_path / "storage"))
    repository = client.post(
        "/repositories", json={"name": "project repo", "path": str(repo_path)}
    ).json()
    project_response = client.post("/projects", json={
        "name": "Repository project",
        "slug": f"repository-project-{uuid4().hex[:8]}",
        "workspace_path": str(tmp_path),
    })
    assert project_response.status_code == 201
    project_id = project_response.json()["id"]

    attached = client.post(f"/projects/{project_id}/repositories", json={
        "repository_id": repository["id"], "is_default": True,
    })
    assert attached.status_code == 201, attached.text
    assert attached.json()["is_default"] is True

    listing = client.get(f"/projects/{project_id}/repositories")
    assert listing.status_code == 200
    assert listing.json()[0]["repository"]["id"] == repository["id"]
    assert listing.json()[0]["is_default"] is True

    task_response = client.post("/tasks", json={
        "project_id": project_id,
        "title": "active repository task",
        "prompt": "read only",
        "workspace_path": str(repo_path),
    })
    assert task_response.status_code == 201
    blocked = client.delete(f"/projects/{project_id}/repositories/{repository['id']}")
    assert blocked.status_code == 409

    with SessionLocal() as db:
        task = db.get(Task, task_response.json()["id"])
        task.status = "succeeded"
        db.commit()
    detached = client.delete(f"/projects/{project_id}/repositories/{repository['id']}")
    assert detached.status_code == 200
    assert detached.json()["detached"] is True


def test_project_default_repository_switches_atomically(tmp_path, monkeypatch):
    first_path = make_git_repo(tmp_path / "first")
    second_path = make_git_repo(tmp_path / "second")
    monkeypatch.setenv("AI_WORK_OS_STORAGE", str(tmp_path / "storage"))
    first = client.post("/repositories", json={"name": "first", "path": str(first_path)}).json()
    second = client.post("/repositories", json={"name": "second", "path": str(second_path)}).json()
    project = client.post("/projects", json={
        "name": "Default switch project",
        "slug": f"default-switch-{uuid4().hex[:8]}",
        "workspace_path": str(tmp_path),
    }).json()
    project_id = project["id"]

    assert client.post(f"/projects/{project_id}/repositories", json={
        "repository_id": first["id"], "is_default": True,
    }).status_code == 201
    assert client.post(f"/projects/{project_id}/repositories", json={
        "repository_id": second["id"], "is_default": True,
    }).status_code == 201

    links = client.get(f"/projects/{project_id}/repositories").json()
    assert len([link for link in links if link["is_default"]]) == 1
    assert next(link for link in links if link["is_default"])["repository"]["id"] == second["id"]


def test_project_management_page_exposes_repository_controls():
    response = client.get("/project-management")
    assert response.status_code == 200
    assert "登记新的本地 Git 仓库" in response.text
    assert 'id="project-repository-list"' in response.text
    assert 'api("/repositories")' in response.text


def test_repository_listing_does_not_expose_remote_urls_or_credentials(tmp_path):
    repo_path = make_git_repo(tmp_path / "repo")
    subprocess.run(
        ["git", "-C", str(repo_path), "remote", "add", "origin", "https://user:secret@example.invalid/repo.git"],
        check=True, capture_output=True,
    )
    response = client.post("/repositories", json={"name": "private remote", "path": str(repo_path)})
    assert response.status_code == 201, response.text
    serialized = response.text
    assert "secret" not in serialized
    assert "example.invalid" not in serialized
