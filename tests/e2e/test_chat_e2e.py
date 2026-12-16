from __future__ import annotations

from pathlib import Path
import json
import subprocess
from datetime import timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from ai_work_os.db import Base
from ai_work_os.models import ConversationTask, ExecutionApproval, Task, TaskEvent, utcnow
from ai_work_os.execution_approval import task_scope_hash
from ai_work_os import workspaces as _workspaces  # register managed workspace metadata
from playwright.sync_api import Page

pytestmark = pytest.mark.e2e


def test_chat_first_project_conversation_persists_and_cancels_queued_turn(dashboard):
    page: Page = dashboard["page"]
    workspace: Path = dashboard["workspace"]
    page.goto(dashboard["base_url"], wait_until="domcontentloaded")
    page.locator("#connection").filter(has_text="API 已连接").wait_for(timeout=10_000)

    project_response = page.request.post(
        dashboard["base_url"] + "/projects",
        data={
            "name": "Chat UI project",
            "slug": "chat-ui-project",
            "description": "Chat-first browser acceptance fixture",
            "workspace_path": str(workspace),
        },
    )
    assert project_response.status == 201
    project = project_response.json()

    page.locator("#project-context").select_option(project["id"])
    page.locator("#new-conversation").click()
    page.locator("#conversation-title").filter(has_text="新对话").wait_for()
    page.locator("#message-input").fill(
        "Please inspect this project and explain the first safe next step."
    )
    page.locator("#send").click()

    user_message = page.locator(".message.user").filter(
        has_text="Please inspect this project"
    )
    user_message.wait_for(timeout=10_000)
    user_message.locator(".turn-chip").filter(has_text="排队中").wait_for(timeout=10_000)

    conversation_id = page.evaluate("activeConversationId")
    assert conversation_id
    turn_response = page.request.get(
        dashboard["base_url"] + "/conversations/" + conversation_id + "/turns"
    )
    assert turn_response.status == 200
    turns = turn_response.json()
    assert len(turns) == 1
    turn_id = turns[0]["id"]
    assert turns[0]["status"] == "queued"

    page.locator("#cancel-turn").click()
    page.wait_for_function(
        """async (turnId) => {
          const response = await fetch('/agent-turns/' + turnId);
          const turn = await response.json();
          return turn.status === 'cancelled';
        }""",
        arg=turn_id,
        timeout=10_000,
    )
    page.reload(wait_until="domcontentloaded")
    page.locator("#connection").filter(has_text="API 已连接").wait_for(timeout=10_000)
    page.locator(".message.user").filter(
        has_text="Please inspect this project"
    ).wait_for()
    assert page.locator("#project-context").input_value() == project["id"]
    assert page.locator(".turn-chip").filter(has_text="已取消").count() == 1
    assert page.locator("#event-list").get_by_text("本轮已取消").count() == 1




def test_chat_displays_scoped_tasks_and_approves_or_rejects_in_conversation(dashboard):
    page: Page = dashboard["page"]
    base_url = dashboard["base_url"]
    workspace = dashboard["workspace"] / "chat-task-repo"
    workspace.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(workspace)], check=True, capture_output=True)
    env = {
        **__import__("os").environ,
        "GIT_AUTHOR_NAME": "Chat E2E",
        "GIT_AUTHOR_EMAIL": "chat-e2e@example.invalid",
        "GIT_COMMITTER_NAME": "Chat E2E",
        "GIT_COMMITTER_EMAIL": "chat-e2e@example.invalid",
        "GIT_CONFIG_GLOBAL": __import__("os").devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    (workspace / "app.py").write_text("value = 'before'\\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(workspace), "add", "app.py"], check=True, capture_output=True, env=env)
    subprocess.run(["git", "-C", str(workspace), "commit", "-m", "initial"], check=True, capture_output=True, env=env)
    (workspace / "app.py").write_text("value = 'after'\\n", encoding="utf-8")

    page.goto(base_url, wait_until="domcontentloaded")
    page.locator("#connection").filter(has_text="API 已连接").wait_for(timeout=10_000)
    project_response = page.request.post(
        base_url + "/projects",
        data={
            "name": "Chat task lifecycle",
            "slug": "chat-task-lifecycle",
            "workspace_path": str(workspace),
        },
    )
    assert project_response.status == 201
    project = project_response.json()
    page.locator("#project-context").select_option(project["id"])
    page.locator("#new-conversation").click()
    page.wait_for_function("Boolean(activeConversationId)", timeout=10_000)
    page.locator("#conversation-title").filter(has_text="新对话").wait_for(timeout=10_000)
    conversation_id = page.evaluate("activeConversationId")
    assert conversation_id

    engine = create_engine(f"sqlite:///{dashboard['db_path']}")
    try:
        Base.metadata.create_all(engine)
        with Session(engine) as db:
            task_rows = []
            approval_ids = []
            for title in (
                "Chat approve task", "Chat reject task",
                "Chat stale scope task", "Chat expired task",
            ):
                task = Task(
                    project_id=project["id"], title=title,
                    prompt="仅修改 app.py 中的 value。",
                    workspace_path=str(workspace), status="queued",
                    permission_mode="configured", requires_approval=True,
                    acceptance_criteria="app.py 的 value 更新，验证通过。",
                    verification_commands=["python -m pytest -q"],
                    verification_status="pending",
                )
                db.add(task)
                db.flush()
                approval = ExecutionApproval(
                    task_id=task.id, project_id=project["id"],
                    workspace_path=str(workspace), scope_hash=task_scope_hash(task),
                    status="pending", expires_at=utcnow() + timedelta(hours=1),
                )
                if title == "Chat stale scope task":
                    task.prompt = "任务范围在审批后发生变化。"
                elif title == "Chat expired task":
                    approval.expires_at = utcnow() - timedelta(seconds=1)
                db.add_all([
                    approval,
                    ConversationTask(conversation_id=conversation_id, task_id=task.id),
                    TaskEvent(task_id=task.id, event_type="task.queued", payload={"status": "queued"}),
                ])
                task_rows.append(task)
                approval_ids.append(approval.id)
            db.commit()
            task_ids = [task.id for task in task_rows]
    finally:
        engine.dispose()

    task_storage = dashboard["db_path"].parent / "storage" / "tasks" / task_ids[0]
    task_storage.mkdir(parents=True)
    (task_storage / "stdout.jsonl").write_text('{"type":"result","subtype":"success"}\\n', encoding="utf-8")
    (task_storage / "workspace_changes.json").write_text(json.dumps({
        "available": True,
        "changed_during_task": ["app.py"],
        "preexisting_changes": [],
        "final_changes": ["app.py"],
        "changes_reverted_or_removed": [],
        "changed_file_count": 1,
    }), encoding="utf-8")

    page.locator(".task-card").filter(has_text="Chat approve task").wait_for(timeout=10_000)
    page.locator(".task-card").filter(has_text="Chat reject task").wait_for(timeout=10_000)
    stale_card = page.locator(".task-card").filter(has_text="Chat stale scope task")
    expired_card = page.locator(".task-card").filter(has_text="Chat expired task")
    stale_card.wait_for(timeout=10_000)
    expired_card.wait_for(timeout=10_000)
    assert page.locator("#conversation-tasks").locator(".task-card").count() == 4
    assert stale_card.get_by_text("审批：范围已变化，原授权不可用").count() == 1
    assert stale_card.get_by_role("button", name="批准执行").count() == 0
    assert expired_card.get_by_text("审批：已过期").count() == 1
    assert expired_card.get_by_role("button", name="批准执行").count() == 0
    page.on("dialog", lambda dialog: dialog.accept())

    approve_card = page.locator(".task-card").filter(has_text="Chat approve task")
    approve_card.get_by_role("button", name="批准执行").click()
    page.wait_for_function(
        """async (approvalId) => {
          const response = await fetch('/execution-approvals/' + approvalId);
          const approval = await response.json();
          return approval.status === 'approved';
        }""",
        arg=approval_ids[0],
        timeout=10_000,
    )
    approved_task = page.request.get(base_url + "/tasks/" + task_ids[0]).json()
    assert approved_task["status"] == "queued"
    assert approved_task["requires_approval"] is True

    reject_card = page.locator(".task-card").filter(has_text="Chat reject task")
    reject_card.get_by_role("button", name="拒绝").click()
    page.wait_for_function(
        """async (approvalId) => {
          const response = await fetch('/execution-approvals/' + approvalId);
          const approval = await response.json();
          return approval.status === 'rejected';
        }""",
        arg=approval_ids[1],
        timeout=10_000,
    )

    page.reload(wait_until="domcontentloaded")
    page.locator("#connection").filter(has_text="API 已连接").wait_for(timeout=10_000)
    approved_card = page.locator(".task-card").filter(has_text="Chat approve task")
    approved_card.wait_for(timeout=10_000)
    assert approved_card.get_by_role("button", name="批准执行").count() == 0
    assert approved_card.get_by_text("审批：已批准").count() == 1

    approved_card.get_by_role("button", name="查看执行日志、事件与文件差异").click()
    approved_card.get_by_text("task.queued").wait_for(timeout=10_000)
    diff_button = approved_card.get_by_role("button", name="app.py")
    diff_button.click()
    approved_card.locator(".task-diff pre").filter(has_text="value = 'after'").wait_for(timeout=10_000)

def test_chat_home_and_dashboard_routes_are_separate(dashboard):
    page: Page = dashboard["page"]
    page.goto(dashboard["base_url"], wait_until="domcontentloaded")
    page.locator("#connection").filter(has_text="API 已连接").wait_for(timeout=10_000)
    assert page.locator("#message-input").count() == 1
    page.goto(dashboard["base_url"] + "/dashboard", wait_until="domcontentloaded")
    page.locator("#create-form").wait_for()
    assert page.locator("#message-input").count() == 0



def test_project_management_create_archive_restore_and_scoped_chat(dashboard):
    page: Page = dashboard["page"]
    workspace: Path = dashboard["workspace"]
    base_url = dashboard["base_url"]

    page.goto(base_url + "/project-management", wait_until="domcontentloaded")
    page.locator("#create-btn").wait_for()

    page.locator("#create-btn").click()
    page.locator("#name").fill("项目管理验收项目")
    page.locator("#workspace").fill(str(workspace))
    page.locator("#description").fill("验证项目管理页面的完整交互")
    page.locator("#create-form button[type=submit]").click()

    project_button = page.locator(".project").filter(has_text="项目管理验收项目")
    project_button.wait_for(timeout=10_000)
    project_id = page.evaluate("selected")
    assert project_id
    page.get_by_role("heading", name="项目管理验收项目").wait_for(timeout=10_000)
    assert page.get_by_role("heading", name="项目管理验收项目").count() == 1

    page.get_by_role("button", name="Master Agent 目标").click()
    page.locator("#tab-content").wait_for()
    page.get_by_role("button", name="归档项目").click()
    page.get_by_role("button", name="恢复项目").wait_for(timeout=10_000)

    project = page.request.get(base_url + "/projects/" + project_id).json()
    assert project["status"] == "archived"
    assert page.get_by_text("在此项目中与 Master Agent 对话").count() == 0

    page.get_by_role("button", name="恢复项目").click()
    scoped_chat = page.get_by_role("link", name="在此项目中与 Master Agent 对话")
    scoped_chat.wait_for(timeout=10_000)
    scoped_chat.click()

    page.locator("#connection").filter(has_text="API 已连接").wait_for(timeout=10_000)
    page.wait_for_function("new URL(location.href).searchParams.has('project_id') === false")
    conversation_id = page.evaluate("activeConversationId")
    assert conversation_id
    conversation = page.request.get(
        base_url + "/conversations/" + conversation_id
    ).json()
    assert conversation["project_id"] == project_id
    assert page.locator("#project-context").input_value() == project_id



def test_project_management_selection_survives_refresh_and_auto_refreshes(dashboard):
    page: Page = dashboard["page"]
    workspace: Path = dashboard["workspace"]
    base_url = dashboard["base_url"]

    first_response = page.request.post(
        base_url + "/projects",
        data={"name": "项目 A", "slug": "refresh-project-a", "workspace_path": str(workspace)},
    )
    assert first_response.status == 201
    second_response = page.request.post(
        base_url + "/projects",
        data={"name": "项目 B", "slug": "refresh-project-b", "workspace_path": str(workspace)},
    )
    assert second_response.status == 201
    second = second_response.json()

    page.goto(base_url + "/project-management", wait_until="domcontentloaded")
    page.locator(".project").filter(has_text="项目 B").click()
    page.locator("#detail h2").filter(has_text="项目 B").wait_for(timeout=10_000)
    assert page.locator("#detail h2").inner_text() == "项目 B"
    assert page.evaluate("new URL(location.href).searchParams.get('project_id')") == second["id"]

    page.reload(wait_until="domcontentloaded")
    page.locator("#detail h2").filter(has_text="项目 B").wait_for(timeout=10_000)
    assert page.evaluate("new URL(location.href).searchParams.get('project_id')") == second["id"]
    assert page.locator(".project.active").get_attribute("data-id") == second["id"]

    task_response = page.request.post(
        base_url + "/tasks",
        data={
            "project_id": second["id"],
            "title": "自动刷新探针",
            "prompt": "只用于验证项目页自动刷新。",
            "workspace_path": str(workspace),
            "permission_mode": "plan",
        },
    )
    assert task_response.status == 201
    page.wait_for_function(
        """() => {
          const total = document.querySelectorAll('.stat')[0]?.querySelector('.n')?.textContent;
          return total === '1';
        }""",
        timeout=8_000,
    )

    archive_response = page.request.patch(
        base_url + "/projects/" + second["id"],
        data={"status": "archived"},
    )
    assert archive_response.status == 200
    page.locator(".project").filter(has_text="项目 B").get_by_text("已归档").wait_for(timeout=8_000)
    assert page.locator("#detail").get_by_text("已归档").count() >= 1


def test_chat_task_board_restores_pending_running_and_completed_states_after_refresh(dashboard):
    page: Page = dashboard["page"]
    base_url = dashboard["base_url"]
    workspace: Path = dashboard["workspace"]

    page.goto(base_url, wait_until="domcontentloaded")
    page.locator("#connection").filter(has_text="API 已连接").wait_for(timeout=10_000)
    project_response = page.request.post(
        base_url + "/projects",
        data={
            "name": "Chat refresh recovery",
            "slug": "chat-refresh-recovery",
            "workspace_path": str(workspace),
        },
    )
    assert project_response.status == 201
    project = project_response.json()
    page.locator("#project-context").select_option(project["id"])
    page.locator("#new-conversation").click()
    page.wait_for_function("Boolean(activeConversationId)", timeout=10_000)
    conversation_id = page.evaluate("activeConversationId")

    engine = create_engine(f"sqlite:///{dashboard['db_path']}")
    try:
        Base.metadata.create_all(engine)
        with Session(engine) as db:
            pending = Task(
                project_id=project["id"], title="Refresh pending approval",
                prompt="待审批任务刷新恢复探针。",
                workspace_path=str(workspace), status="queued",
                permission_mode="configured", requires_approval=True,
                verification_status="pending",
            )
            running = Task(
                project_id=project["id"], title="Refresh running task",
                prompt="运行中任务刷新恢复探针。",
                workspace_path=str(workspace), status="running",
                permission_mode="plan", requires_approval=False,
                verification_status="running", started_at=utcnow(),
            )
            completed = Task(
                project_id=project["id"], title="Refresh completed task",
                prompt="已完成任务刷新恢复探针。",
                workspace_path=str(workspace), status="succeeded",
                permission_mode="plan", requires_approval=False,
                verification_status="passed", exit_code=0,
                started_at=utcnow(), finished_at=utcnow(),
            )
            db.add_all([pending, running, completed])
            db.flush()
            approval = ExecutionApproval(
                task_id=pending.id, project_id=project["id"],
                workspace_path=str(workspace), scope_hash=task_scope_hash(pending),
                status="pending", expires_at=utcnow() + timedelta(hours=1),
            )
            db.add_all([
                approval,
                ConversationTask(conversation_id=conversation_id, task_id=pending.id),
                ConversationTask(conversation_id=conversation_id, task_id=running.id),
                ConversationTask(conversation_id=conversation_id, task_id=completed.id),
            ])
            db.commit()
    finally:
        engine.dispose()

    pending_card = page.locator(".task-card").filter(has_text="Refresh pending approval")
    running_card = page.locator(".task-card").filter(has_text="Refresh running task")
    completed_card = page.locator(".task-card").filter(has_text="Refresh completed task")
    pending_card.wait_for(timeout=10_000)
    running_card.wait_for(timeout=10_000)
    completed_card.wait_for(timeout=10_000)
    assert pending_card.get_by_text("审批：待审批").count() == 1
    assert pending_card.get_by_role("button", name="批准执行").count() == 1
    assert running_card.locator(".task-card-status").inner_text() == "执行中"
    assert completed_card.locator(".task-card-status").inner_text() == "已成功"
    assert completed_card.get_by_text("验证：验证通过").count() == 1

    page.reload(wait_until="domcontentloaded")
    page.locator("#connection").filter(has_text="API 已连接").wait_for(timeout=10_000)
    pending_card = page.locator(".task-card").filter(has_text="Refresh pending approval")
    running_card = page.locator(".task-card").filter(has_text="Refresh running task")
    completed_card = page.locator(".task-card").filter(has_text="Refresh completed task")
    pending_card.wait_for(timeout=10_000)
    running_card.wait_for(timeout=10_000)
    completed_card.wait_for(timeout=10_000)
    assert pending_card.get_by_text("审批：待审批").count() == 1
    assert pending_card.get_by_role("button", name="批准执行").count() == 1
    assert running_card.locator(".task-card-status").inner_text() == "执行中"
    assert completed_card.locator(".task-card-status").inner_text() == "已成功"
    assert completed_card.get_by_text("验证：验证通过").count() == 1



def test_chat_delivery_review_selection_and_refresh_are_read_only(dashboard):
    page: Page = dashboard["page"]
    base_url = dashboard["base_url"]
    source = dashboard["workspace"] / "delivery-review-repo"
    source.mkdir()
    env = {
        **__import__("os").environ,
        "GIT_AUTHOR_NAME": "Delivery Review E2E",
        "GIT_AUTHOR_EMAIL": "delivery-review-e2e@example.invalid",
        "GIT_COMMITTER_NAME": "Delivery Review E2E",
        "GIT_COMMITTER_EMAIL": "delivery-review-e2e@example.invalid",
        "GIT_CONFIG_GLOBAL": __import__("os").devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    subprocess.run(["git", "init", "-b", "main", str(source)], check=True, capture_output=True, env=env)
    (source / "README.md").write_text("baseline\\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(source), "add", "README.md"], check=True, capture_output=True, env=env)
    subprocess.run(["git", "-C", str(source), "commit", "-m", "baseline"], check=True, capture_output=True, env=env)
    source_head = subprocess.run(
        ["git", "-C", str(source), "rev-parse", "HEAD"],
        check=True, capture_output=True, text=True,
    ).stdout.strip()

    page.goto(base_url, wait_until="domcontentloaded")
    page.locator("#connection").filter(has_text="API 已连接").wait_for(timeout=10_000)
    project_response = page.request.post(
        base_url + "/projects",
        data={"name": "交付审查 Chat E2E", "slug": "delivery-review-chat-e2e", "workspace_path": str(source)},
    )
    assert project_response.status == 201, project_response.text
    project = project_response.json()
    repository_response = page.request.post(
        base_url + "/repositories", data={"name": "delivery-review-e2e", "path": str(source)},
    )
    assert repository_response.status == 201, repository_response.text
    repository = repository_response.json()
    attached = page.request.post(
        base_url + "/projects/" + project["id"] + "/repositories",
        data={"repository_id": repository["id"], "is_default": True},
    )
    assert attached.status == 201, attached.text

    page.locator("#project-context").select_option(project["id"])
    page.locator("#new-conversation").click()
    page.wait_for_function("Boolean(activeConversationId)", timeout=10_000)
    conversation_id = page.evaluate("activeConversationId")
    task_response = page.request.post(
        base_url + "/tasks",
        data={
            "project_id": project["id"], "title": "Chat delivery review",
            "prompt": "生成交付审查文件。",
            "workspace_path": str(source), "permission_mode": "plan",
        },
    )
    assert task_response.status == 201, task_response.text
    task = task_response.json()
    workspace_response = page.request.post(
        base_url + "/tasks/" + task["id"] + "/workspace",
        data={"repository_id": repository["id"]},
    )
    assert workspace_response.status == 201, workspace_response.text
    worktree = Path(workspace_response.json()["workspace_path"])
    (worktree / "delivery.txt").write_text("delivery review content\\n", encoding="utf-8")
    task_dir = dashboard["db_path"].parent / "storage" / "tasks" / task["id"]
    task_dir.mkdir(parents=True)
    (task_dir / "workspace_changes.json").write_text(json.dumps({
        "available": True,
        "changed_during_task": ["delivery.txt"],
        "preexisting_changes": [],
        "final_changes": ["delivery.txt"],
    }), encoding="utf-8")

    engine = create_engine(f"sqlite:///{dashboard['db_path']}")
    try:
        with Session(engine) as db:
            record = db.get(Task, task["id"])
            record.status = "succeeded"
            record.verification_status = "passed"
            db.add(ConversationTask(conversation_id=conversation_id, task_id=task["id"]))
            db.commit()
    finally:
        engine.dispose()

    branch_before = subprocess.run(
        ["git", "-C", str(worktree), "branch", "--show-current"],
        check=True, capture_output=True, text=True,
    ).stdout.strip()
    head_before = subprocess.run(
        ["git", "-C", str(worktree), "rev-parse", "HEAD"],
        check=True, capture_output=True, text=True,
    ).stdout.strip()

    page.reload(wait_until="domcontentloaded")
    page.locator("#connection").filter(has_text="API 已连接").wait_for(timeout=10_000)
    card = page.locator(".task-card").filter(has_text="Chat delivery review")
    card.wait_for(timeout=10_000)
    card.get_by_role("button", name="生成交付审查").click()
    review = card.locator(".delivery-review")
    review.wait_for(timeout=10_000)
    checkbox = review.locator('input[type="checkbox"][data-delivery-path="delivery.txt"]')
    assert checkbox.is_checked() is False
    checkbox.check()
    page.wait_for_function(
        """async (taskId) => {
          const response = await fetch('/tasks/' + taskId + '/delivery-review');
          const review = await response.json();
          return review.selected_paths.includes('delivery.txt');
        }""",
        arg=task["id"],
        timeout=10_000,
    )
    review.get_by_role("button", name="查看 diff").click()
    review.locator("pre").filter(has_text="delivery review content").wait_for(timeout=10_000)
    card.get_by_role("button", name="查看交付审查").click()
    assert card.locator('input[type="checkbox"][data-delivery-path="delivery.txt"]').is_checked()

    page.reload(wait_until="domcontentloaded")
    page.locator("#connection").filter(has_text="API 已连接").wait_for(timeout=10_000)
    card = page.locator(".task-card").filter(has_text="Chat delivery review")
    review = card.locator(".delivery-review")
    review.wait_for(timeout=10_000)
    assert review.locator('input[type="checkbox"][data-delivery-path="delivery.txt"]').is_checked()
    assert subprocess.run(
        ["git", "-C", str(source), "rev-parse", "HEAD"],
        check=True, capture_output=True, text=True,
    ).stdout.strip() == source_head
    assert subprocess.run(
        ["git", "-C", str(source), "branch", "--show-current"],
        check=True, capture_output=True, text=True,
    ).stdout.strip() == "main"
    assert subprocess.run(
        ["git", "-C", str(source), "status", "--porcelain"],
        check=True, capture_output=True, text=True,
    ).stdout.strip() == ""
    assert subprocess.run(
        ["git", "-C", str(worktree), "branch", "--show-current"],
        check=True, capture_output=True, text=True,
    ).stdout.strip() == branch_before
    assert subprocess.run(
        ["git", "-C", str(worktree), "rev-parse", "HEAD"],
        check=True, capture_output=True, text=True,
    ).stdout.strip() == head_before
    assert subprocess.run(
        ["git", "-C", str(worktree), "diff", "--cached", "--name-only"],
        check=True, capture_output=True, text=True,
    ).stdout.strip() == ""
