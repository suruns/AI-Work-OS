import subprocess
from uuid import uuid4

from playwright.sync_api import expect


def test_project_can_register_and_unlink_existing_git_repository(dashboard, tmp_path):
    page = dashboard["page"]
    base_url = dashboard["base_url"]
    project_name = f"仓库管理 E2E {uuid4().hex[:8]}"
    project_slug = f"repository-e2e-{uuid4().hex[:8]}"
    workspace = tmp_path / "project-workspace"
    workspace.mkdir()
    created = page.request.post(base_url + "/projects", data={
        "name": project_name,
        "slug": project_slug,
        "workspace_path": str(workspace),
    })
    assert created.status == 201, created.text()

    repository_path = tmp_path / "source-repository"
    repository_path.mkdir()
    subprocess.run(
        ["git", "init", "-b", "main", str(repository_path)],
        check=True, capture_output=True,
    )
    (repository_path / "README.md").write_text("E2E fixture\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(repository_path), "add", "README.md"],
        check=True, capture_output=True,
    )
    subprocess.run(
        [
            "git", "-C", str(repository_path),
            "-c", "user.name=AI Work OS E2E",
            "-c", "user.email=e2e@example.invalid",
            "commit", "-m", "initial",
        ],
        check=True, capture_output=True,
    )

    page.goto(base_url + "/project-management", wait_until="domcontentloaded")
    project_button = page.locator("#project-list .project").filter(has_text=project_name)
    expect(project_button).to_be_visible(timeout=10_000)
    project_button.click()
    expect(page.locator("#project-repository-list")).to_be_visible()

    page.locator("details summary").filter(has_text="登记新的本地 Git 仓库").click()
    page.locator("#repository-name").fill("E2E 本地仓库")
    page.locator("#repository-path").fill(str(repository_path))
    page.locator("#new-repository-default").check()
    page.get_by_role("button", name="只读登记并关联").click()

    expect(page.locator("#project-repository-list")).to_contain_text("E2E 本地仓库", timeout=10_000)
    expect(page.locator("#project-repository-list")).to_contain_text("默认仓库")
    expect(page.locator("#project-repository-list")).to_contain_text("main")
    expect(page.locator("#project-repository-list")).to_contain_text("HEAD")

    page.once("dialog", lambda dialog: dialog.accept())
    page.get_by_role("button", name="解除关联").click()
    expect(page.locator("#project-repository-list")).to_contain_text("此项目尚未关联仓库", timeout=10_000)
