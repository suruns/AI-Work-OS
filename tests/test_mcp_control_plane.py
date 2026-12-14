from concurrent.futures import ThreadPoolExecutor
import os
import subprocess
import time
import threading
import sys
from pathlib import Path

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from ai_work_os import mcp_control_plane as mcp
from ai_work_os import workspaces  # register TaskWorkspace metadata before isolated DB creation
from ai_work_os.db import Base
from ai_work_os.models import (AgentTurn, Conversation, ConversationMessage, ConversationTask, ExecutionApproval, MCPToolInvocation, MasterRun, MasterRunTask, MasterRunWorkflow, Project, Task, TaskEvent, Workflow)


def isolated(monkeypatch, tmp_path):
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(mcp, "SessionLocal", factory)
    project = Project(
        name="Scoped project", slug="scoped-project",
        workspace_path=str(tmp_path), status="active",
    )
    other = Project(
        name="Other project", slug="other-project",
        workspace_path=str(tmp_path), status="active",
    )
    with factory() as db:
        db.add_all([project, other])
        db.commit()
        db.refresh(project)
        db.refresh(other)
        ids = (project.id, other.id)
    monkeypatch.setattr(mcp, "PROJECT_ID", ids[0])
    conversation = Conversation(project_id=ids[0], title="MCP idempotency", status="active")
    with factory() as db:
        db.add(conversation)
        db.flush()
        message = ConversationMessage(
            conversation_id=conversation.id, role="user", content="Create a task",
            message_metadata={},
        )
        db.add(message)
        db.flush()
        turn = AgentTurn(
            conversation_id=conversation.id, user_message_id=message.id,
            status="running", adapter="claude-code",
        )
        db.add(turn)
        db.commit()
        turn_id = turn.id
    monkeypatch.setattr(mcp, "TURN_ID", turn_id)
    return engine, factory, ids


def test_tool_schemas_do_not_accept_project_or_workspace_authority():
    tools = {item["name"]: item["inputSchema"] for item in mcp._tools()}
    for schema in tools.values():
        assert schema["additionalProperties"] is False
        assert "project_id" not in schema["properties"]
        assert "workspace_path" not in schema["properties"]
    assert "create_task" in tools
    assert "create_workflow" in tools



def _attach_default_repository(factory, project_id, tmp_path, monkeypatch):
    from datetime import datetime, timezone
    from ai_work_os import workspaces
    from ai_work_os.repositories import ProjectRepository, Repository, inspect_repository

    monkeypatch.setenv("AI_WORK_OS_STORAGE", str(tmp_path / "storage"))
    monkeypatch.setenv("AI_WORK_OS_WORKTREE_ROOT", str(tmp_path / "storage" / "worktrees"))
    source = tmp_path / "source"
    source.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(source)], check=True, capture_output=True)
    (source / "README.md").write_text("master workspace fixture\n", encoding="utf-8")
    env = {
        **os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "AI Work OS Tests", "GIT_AUTHOR_EMAIL": "tests@example.invalid",
        "GIT_COMMITTER_NAME": "AI Work OS Tests", "GIT_COMMITTER_EMAIL": "tests@example.invalid",
    }
    subprocess.run(["git", "-C", str(source), "add", "README.md"], check=True, capture_output=True, env=env)
    subprocess.run(["git", "-C", str(source), "commit", "-m", "initial"], check=True, capture_output=True, env=env)
    observed = inspect_repository(str(source))
    repository = Repository(
        name="default fixture", canonical_path=observed["canonical_path"],
        git_common_dir=observed["git_common_dir"], common_dev=observed["common_dev"],
        common_ino=observed["common_ino"], root_dev=observed["root_dev"],
        root_ino=observed["root_ino"], execution_host_id=observed["execution_host_id"],
        default_branch=observed["default_branch"],
        default_branch_source=observed["default_branch_source"],
        current_branch=observed["current_branch"], current_head=observed["current_head"],
        status="active", last_verified_at=datetime.now(timezone.utc),
    )
    with factory() as db:
        db.add(repository)
        db.flush()
        db.add(ProjectRepository(project_id=project_id, repository_id=repository.id, is_default=True))
        db.commit()
        repository_id = repository.id
    monkeypatch.setattr(workspaces, "SessionLocal", factory)
    return repository_id, source


def test_master_agent_create_task_uses_default_repository_worktree_and_is_idempotent(monkeypatch, tmp_path):
    from ai_work_os.workspaces import TaskWorkspace

    engine, factory, (project_id, _) = isolated(monkeypatch, tmp_path)
    try:
        repository_id, source = _attach_default_repository(factory, project_id, tmp_path, monkeypatch)
        args = {"title": "Inspect isolated repo", "prompt": "Read README.md"}
        first = mcp.call_tool("create_task", args, request_id="managed-task-once")
        retry = mcp.call_tool("create_task", args, request_id="managed-task-once")
        assert first == retry
        with factory() as db:
            task = db.get(Task, first["id"])
            workspace = db.query(TaskWorkspace).filter_by(task_id=task.id).one()
            assert task.status == "queued"
            assert task.workspace_path == workspace.workspace_path
            assert task.workspace_path != str(tmp_path)
            assert workspace.status == "ready"
            assert Path(workspace.workspace_path, "README.md").read_text() == "master workspace fixture\n"
            assert db.query(Task).filter_by(project_id=project_id).count() == 1
            assert db.query(TaskWorkspace).filter_by(task_id=task.id).count() == 1
            turn = db.scalar(select(AgentTurn))
            association = db.scalar(select(ConversationTask).where(
                ConversationTask.conversation_id == turn.conversation_id,
                ConversationTask.task_id == task.id,
            ))
            assert association is not None
            assert db.query(ConversationTask).count() == 1
            assert db.query(MCPToolInvocation).filter_by(request_id="s:managed-task-once").one().result["id"] == task.id
        assert (source / "README.md").read_text() == "master workspace fixture\n"
    finally:
        engine.dispose()





def test_cancellation_before_git_provisioning_returns_cancelled_not_blocked(monkeypatch, tmp_path):
    from ai_work_os import workspaces
    from ai_work_os.workspaces import TaskWorkspace

    engine, factory, (project_id, _) = isolated(monkeypatch, tmp_path)
    try:
        _attach_default_repository(factory, project_id, tmp_path, monkeypatch)
        mcp.call_tool("start_goal", {"goal": "准备前取消"}, request_id="cancel-before-provision-start")
        original = workspaces.provision_task_workspace

        def cancel_before_provision(task_id, repository_id, **kwargs):
            mcp.call_tool("cancel_goal", {}, request_id="cancel-before-provision-goal")
            return original(task_id, repository_id, **kwargs)

        monkeypatch.setattr(workspaces, "provision_task_workspace", cancel_before_provision)
        result = mcp.call_tool("create_task", {
            "title": "Cancelled before Git", "prompt": "Must not provision or execute",
        }, request_id="cancel-before-provision-task")
        assert result["status"] == "cancelled"
        assert result["workspace_retained"] is False
        with factory() as db:
            task = db.get(Task, result["id"])
            assert task.status == "cancelled"
            assert db.query(TaskWorkspace).filter_by(task_id=task.id).count() == 0
            assert db.query(MCPToolInvocation).filter_by(
                request_id="s:cancel-before-provision-task"
            ).one().result["status"] == "cancelled"
    finally:
        engine.dispose()


def test_workflow_creation_rejected_when_default_repository_is_configured(monkeypatch, tmp_path):
    engine, factory, (project_id, _) = isolated(monkeypatch, tmp_path)
    try:
        _attach_default_repository(factory, project_id, tmp_path, monkeypatch)
        try:
            mcp.call_tool("create_workflow", {
                "title": "Unsupported shared DAG",
                "tasks": [{"key": "a", "title": "A", "prompt": "A"}],
            }, request_id="managed-workflow-rejected")
        except mcp.ToolError as exc:
            assert "代码交接尚未实现" in str(exc)
        else:
            raise AssertionError("workflow creation must not bypass the configured default repository")
        with factory() as db:
            assert db.query(Workflow).filter_by(project_id=project_id).count() == 0
            assert db.query(Task).filter_by(project_id=project_id).count() == 0
            assert db.query(MCPToolInvocation).filter_by(
                request_id="s:managed-workflow-rejected"
            ).count() == 0
    finally:
        engine.dispose()


def test_cancelling_goal_during_workspace_preparation_never_requeues_task(monkeypatch, tmp_path):
    from ai_work_os import workspaces
    from ai_work_os.workspaces import TaskWorkspace

    engine, factory, (project_id, _) = isolated(monkeypatch, tmp_path)
    try:
        _attach_default_repository(factory, project_id, tmp_path, monkeypatch)
        mcp.call_tool("start_goal", {"goal": "可取消的隔离任务"}, request_id="managed-cancel-start")
        original = workspaces.provision_task_workspace

        def provision_then_cancel(task_id, repository_id, **kwargs):
            result = original(task_id, repository_id, **kwargs)
            cancelled = mcp.call_tool("cancel_goal", {}, request_id="managed-cancel-during-prepare")
            assert cancelled["status"] == "cancelled"
            return result

        monkeypatch.setattr(workspaces, "provision_task_workspace", provision_then_cancel)
        result = mcp.call_tool("create_task", {
            "title": "Will be cancelled", "prompt": "Do not execute after cancellation",
        }, request_id="managed-cancel-task")
        assert result["status"] == "cancelled"
        assert result["workspace_retained"] is True
        with factory() as db:
            task = db.get(Task, result["id"])
            workspace = db.query(TaskWorkspace).filter_by(task_id=task.id).one()
            receipt = db.query(MCPToolInvocation).filter_by(request_id="s:managed-cancel-task").one()
            assert task.status == "cancelled"
            assert workspace.status == "retained"
            assert receipt.result["status"] == "cancelled"
            assert not db.query(TaskEvent).filter_by(
                task_id=task.id, event_type="task.queued"
            ).count()
    finally:
        engine.dispose()


def test_master_agent_request_execution_approval_binds_managed_workspace(monkeypatch, tmp_path):
    from ai_work_os.workspaces import TaskWorkspace

    engine, factory, (project_id, _) = isolated(monkeypatch, tmp_path)
    try:
        _attach_default_repository(factory, project_id, tmp_path, monkeypatch)
        result = mcp.call_tool("request_execution", {
            "title": "Controlled change", "prompt": "Modify a file",
        }, request_id="managed-approval-once")
        with factory() as db:
            task = db.get(Task, result["id"])
            workspace = db.query(TaskWorkspace).filter_by(task_id=task.id).one()
            approval = db.query(ExecutionApproval).filter_by(task_id=task.id).one()
            assert task.status == "queued"
            assert task.requires_approval
            assert task.workspace_path == workspace.workspace_path
            assert approval.workspace_path == workspace.workspace_path
            assert approval.workspace_path != str(tmp_path)
            assert result["approval_status"] == "pending"
            assert approval.status == "pending"
            turn = db.scalar(select(AgentTurn))
            assert db.scalar(select(ConversationTask.id).where(
                ConversationTask.conversation_id == turn.conversation_id,
                ConversationTask.task_id == task.id,
            )) is not None
    finally:
        engine.dispose()


def test_task_creation_is_project_bound_plan_only_and_only_queues(monkeypatch, tmp_path):
    engine, factory, (project_id, _) = isolated(monkeypatch, tmp_path)
    try:
        result = mcp.call_tool("create_task", {
            "title": "Inspect API", "prompt": "Review API behavior",
            "verification_commands": ["python -m pytest -q tests/test_api.py"],
        })
        with factory() as db:
            task = db.get(Task, result["id"])
            assert task.project_id == project_id
            assert task.workspace_path == str(tmp_path)
            assert task.permission_mode == "plan"
            assert task.status == "queued"
            assert task.verification_commands == ["python -m pytest -q tests/test_api.py"]
            assert task.verification_status == "pending"
            assert not task.auto_repair
            events = list(db.scalars(select(TaskEvent).where(TaskEvent.task_id == task.id)))
            assert [event.event_type for event in events] == ["task.queued"]
    finally:
        engine.dispose()


def test_cross_project_task_and_workflow_ids_are_not_disclosed(monkeypatch, tmp_path):
    engine, factory, (project_id, other_id) = isolated(monkeypatch, tmp_path)
    try:
        with factory() as db:
            task = Task(project_id=other_id, title="Secret", prompt="secret",
                        workspace_path=str(tmp_path), permission_mode="plan")
            workflow = Workflow(project_id=other_id, title="Secret workflow")
            db.add_all([task, workflow])
            db.commit()
            task_id, workflow_id = task.id, workflow.id
        for name, args in (
            ("get_task", {"task_id": task_id}),
            ("get_workflow", {"workflow_id": workflow_id}),
        ):
            try:
                mcp.call_tool(name, args)
            except mcp.ToolError as exc:
                assert "不存在" in str(exc)
            else:
                raise AssertionError("cross-project object was exposed")
        overview = mcp.call_tool("get_project_overview", {})
        assert overview["id"] == project_id
    finally:
        engine.dispose()


def test_workflow_creation_is_atomic_and_validates_dag(monkeypatch, tmp_path):
    engine, factory, (project_id, _) = isolated(monkeypatch, tmp_path)
    try:
        result = mcp.call_tool("create_workflow", {
            "title": "Build and test",
            "tasks": [
                {"key": "build", "title": "Build", "prompt": "Build the app", "verification_commands": ["python -m pytest -q"]},
                {"key": "test", "title": "Test", "prompt": "Test the app", "depends_on": ["build"]},
            ],
        })
        assert result["counts"] == {"queued": 2}
        assert len(result["tasks"]) == 2
        assert len(result["dependencies"]) == 1
        with factory() as db:
            tasks = list(db.scalars(select(Task).where(Task.project_id == project_id)))
            assert len(tasks) == 2
            assert all(task.permission_mode == "plan" for task in tasks)
            assert all(task.status == "queued" for task in tasks)
            build_task = next(task for task in tasks if task.title == "Build")
            assert build_task.verification_commands == ["python -m pytest -q"]
            assert build_task.verification_status == "pending"
            assert len(list(db.scalars(select(TaskEvent)))) == 2
        try:
            mcp.call_tool("create_workflow", {
                "title": "Cycle",
                "tasks": [
                    {"key": "a", "title": "A", "prompt": "A", "depends_on": ["b"]},
                    {"key": "b", "title": "B", "prompt": "B", "depends_on": ["a"]},
                ],
            })
        except mcp.ToolError as exc:
            assert "环" in str(exc)
        else:
            raise AssertionError("cyclic workflow was accepted")
        with factory() as db:
            assert db.scalar(select(Workflow).where(Workflow.title == "Cycle")) is None
    finally:
        engine.dispose()


def test_mcp_json_rpc_initialize_and_tool_listing():
    init = mcp._reply({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    assert init["result"]["capabilities"]["tools"] == {}
    listed = mcp._reply({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    names = {tool["name"] for tool in listed["result"]["tools"]}
    request_schema = next(
        tool["inputSchema"] for tool in listed["result"]["tools"]
        if tool["name"] == "request_execution"
    )
    assert "verification_commands" in request_schema["properties"]
    assert request_schema["properties"]["verification_commands"]["maxItems"] == 5
    assert all(any("\u4e00" <= char <= "\u9fff" for char in tool["description"]) for tool in listed["result"]["tools"])
    assert names == {
        "get_project_overview", "list_tasks", "get_task", "list_workflows",
        "get_workflow", "create_task", "create_workflow", "request_execution",
        "start_goal", "get_goal", "update_goal", "cancel_goal",
    }



def test_start_goal_is_persisted_and_idempotent(monkeypatch, tmp_path):
    engine, factory, (project_id, _) = isolated(monkeypatch, tmp_path)
    try:
        request = {
            "jsonrpc": "2.0", "id": "goal-start-1", "method": "tools/call",
            "params": {"name": "start_goal", "arguments": {
                "goal": "完成一个功能并验证",
                "max_steps": 12,
                "deadline_hours": 3,
            }},
        }
        first = mcp._reply(request)
        retry = mcp._reply(request)
        assert first["result"]["isError"] is False
        first_value = __import__("json").loads(first["result"]["content"][0]["text"])
        retry_value = __import__("json").loads(retry["result"]["content"][0]["text"])
        assert first_value["id"] == retry_value["id"]
        assert first_value["status"] == "planning"
        with factory() as db:
            runs = list(db.scalars(select(MasterRun)))
            assert len(runs) == 1
            assert runs[0].conversation_id
            assert runs[0].project_id == project_id
            assert runs[0].max_steps == 12
            assert len(list(db.scalars(select(MCPToolInvocation)))) == 1
    finally:
        engine.dispose()


def test_goal_tools_do_not_leak_session_factory_to_master_run(monkeypatch, tmp_path):
    from ai_work_os import master_run as goal_service

    original_factory = goal_service.SessionLocal
    engine, factory, _ = isolated(monkeypatch, tmp_path)
    try:
        started = mcp.call_tool(
            "start_goal", {"goal": "验证会话工厂隔离"},
            request_id="session-isolation-start",
        )
        assert goal_service.SessionLocal is original_factory
        goal = mcp.call_tool("get_goal", {})
        assert goal["id"] == started["id"]
        assert goal_service.SessionLocal is original_factory
    finally:
        engine.dispose()


def test_goal_checkpoint_update_is_idempotent_across_retries(monkeypatch, tmp_path):
    engine, factory, _ = isolated(monkeypatch, tmp_path)
    try:
        started = mcp.call_tool(
            "start_goal", {"goal": "跨轮次持续推进"},
            request_id="goal-create-once",
        )
        args = {
            "plan": {"steps": [{"id": "inspect", "status": "pending"}]},
            "checkpoint": {"last_completed_step": "none"},
            "increment_step": True,
        }
        first = mcp.call_tool("update_goal", args, request_id="goal-checkpoint-once")
        retry = mcp.call_tool("update_goal", args, request_id="goal-checkpoint-once")
        assert first["id"] == started["id"] == retry["id"]
        with factory() as db:
            run = db.get(MasterRun, started["id"])
            assert run.step_count == 1
            assert run.checkpoint == {"last_completed_step": "none"}
            assert run.plan["steps"][0]["id"] == "inspect"
            assert len(list(db.scalars(select(MCPToolInvocation)))) == 2
    finally:
        engine.dispose()


def test_tasks_created_during_active_goal_are_linked_automatically(monkeypatch, tmp_path):
    engine, factory, _ = isolated(monkeypatch, tmp_path)
    try:
        started = mcp._reply({
            "jsonrpc": "2.0", "id": "goal-start", "method": "tools/call",
            "params": {"name": "start_goal", "arguments": {"goal": "修复并验证"}},
        })
        assert started["result"]["isError"] is False
        created = mcp._reply({
            "jsonrpc": "2.0", "id": "goal-task", "method": "tools/call",
            "params": {"name": "create_task", "arguments": {
                "title": "检查代码", "prompt": "检查项目代码并给出发现",
            }},
        })
        assert created["result"]["isError"] is False
        task_value = __import__("json").loads(created["result"]["content"][0]["text"])
        with factory() as db:
            run = db.scalar(select(MasterRun))
            link = db.scalar(select(MasterRunTask).where(
                MasterRunTask.master_run_id == run.id,
                MasterRunTask.task_id == task_value["id"],
            ))
            assert link is not None and link.required
    finally:
        engine.dispose()




def test_goal_budget_guards_block_task_and_workflow_creation(monkeypatch, tmp_path):
    from datetime import datetime, timedelta, timezone

    engine, factory, _ = isolated(monkeypatch, tmp_path)
    try:
        started = mcp.call_tool("start_goal", {"goal": "预算受限目标"}, request_id="blocked-goal-start")
        cases = (
            ("blocked", {"stop_reason": "step_budget_exceeded"}, 0, None),
            ("running", {}, 20, None),
            ("running", {}, 0, datetime.now(timezone.utc) - timedelta(seconds=1)),
        )
        for index, (status, checkpoint, step_count, deadline) in enumerate(cases):
            with factory() as db:
                run = db.get(MasterRun, started["id"])
                run.status = status
                run.checkpoint = checkpoint
                run.step_count = step_count
                run.max_steps = 20
                run.deadline_at = deadline
                db.commit()
            for name, args in (
                ("create_task", {"title": f"禁止任务 {index}", "prompt": "预算已耗尽"}),
                ("create_workflow", {"title": f"禁止工作流 {index}", "tasks": [
                    {"key": "a", "title": "A", "prompt": "预算已耗尽"},
                ]}),
            ):
                try:
                    mcp.call_tool(name, args, request_id=f"budget-guard-{index}-{name}")
                except mcp.ToolError as exc:
                    assert "预算上限" in str(exc)
                else:
                    raise AssertionError(f"{name} was allowed after goal budget exhaustion")
        with factory() as db:
            assert db.scalar(select(Task)) is None
            assert db.scalar(select(Workflow)) is None
    finally:
        engine.dispose()

def test_cancel_goal_cancels_queued_tasks_and_is_idempotent(monkeypatch, tmp_path):
    engine, factory, _ = isolated(monkeypatch, tmp_path)
    try:
        started = mcp.call_tool(
            "start_goal", {"goal": "需要可取消的目标"},
            request_id="cancel-goal-start",
        )
        task = mcp.call_tool("create_task", {
            "title": "待执行任务", "prompt": "执行只读检查",
        }, request_id="cancel-goal-task")
        args = {"reason": "用户要求停止"}
        cancelled = mcp.call_tool("cancel_goal", args, request_id="cancel-goal-once")
        retry = mcp.call_tool("cancel_goal", args, request_id="cancel-goal-once")
        assert cancelled == retry
        assert cancelled["id"] == started["id"]
        assert cancelled["status"] == "cancelled"
        assert cancelled["cancelled_tasks"] == 1
        with factory() as db:
            run = db.get(MasterRun, started["id"])
            task_row = db.get(Task, task["id"])
            assert run.active_key is None
            assert task_row.status == "cancelled"
            assert task_row.cancel_requested == 1
            events = list(db.scalars(select(TaskEvent).where(TaskEvent.task_id == task["id"])))
            assert any(event.event_type == "task.cancelled" for event in events)
    finally:
        engine.dispose()


def test_goal_tools_require_request_ids(monkeypatch, tmp_path):
    engine, _, _ = isolated(monkeypatch, tmp_path)
    try:
        response = mcp._reply({
            "jsonrpc": "2.0", "method": "tools/call",
            "params": {"name": "start_goal", "arguments": {"goal": "No request id"}},
        })
        assert response["result"]["isError"] is True
        assert "request id" in response["result"]["content"][0]["text"]
    finally:
        engine.dispose()


def test_create_task_json_rpc_retry_returns_original_result(monkeypatch, tmp_path):
    engine, factory, (project_id, _) = isolated(monkeypatch, tmp_path)
    try:
        request = {
            "jsonrpc": "2.0", "id": "task-call-1", "method": "tools/call",
            "params": {"name": "create_task", "arguments": {
                "title": "Exactly once", "prompt": "Create this task once",
            }},
        }
        first = mcp._reply(request)
        retry = mcp._reply(request)
        first_value = __import__("json").loads(first["result"]["content"][0]["text"])
        retry_value = __import__("json").loads(retry["result"]["content"][0]["text"])
        assert first_value["id"] == retry_value["id"]
        with factory() as db:
            assert db.scalar(select(Task.id).where(Task.project_id == project_id)) == first_value["id"]
            assert len(list(db.scalars(select(Task).where(Task.project_id == project_id)))) == 1
            records = list(db.scalars(select(MCPToolInvocation)))
            assert len(records) == 1
            assert records[0].request_id == "s:task-call-1"
            turn = db.scalar(select(AgentTurn))
            association = db.scalar(select(ConversationTask).where(
                ConversationTask.conversation_id == turn.conversation_id,
                ConversationTask.task_id == first_value["id"],
            ))
            assert association is not None
            assert len(list(db.scalars(select(ConversationTask)))) == 1
    finally:
        engine.dispose()


def test_create_workflow_json_rpc_retry_is_atomic_and_idempotent(monkeypatch, tmp_path):
    engine, factory, (project_id, _) = isolated(monkeypatch, tmp_path)
    try:
        request = {
            "jsonrpc": "2.0", "id": 52, "method": "tools/call",
            "params": {"name": "create_workflow", "arguments": {
                "title": "One workflow",
                "tasks": [
                    {"key": "a", "title": "A", "prompt": "A"},
                    {"key": "b", "title": "B", "prompt": "B", "depends_on": ["a"]},
                ],
            }},
        }
        first = mcp._reply(request)
        retry = mcp._reply(request)
        first_value = __import__("json").loads(first["result"]["content"][0]["text"])
        retry_value = __import__("json").loads(retry["result"]["content"][0]["text"])
        assert first_value["id"] == retry_value["id"]
        assert [task["id"] for task in first_value["tasks"]] == [
            task["id"] for task in retry_value["tasks"]
        ]
        with factory() as db:
            assert len(list(db.scalars(select(Workflow).where(Workflow.project_id == project_id)))) == 1
            assert len(list(db.scalars(select(Task).where(Task.project_id == project_id)))) == 2
            assert len(list(db.scalars(select(MCPToolInvocation)))) == 1
            turn = db.scalar(select(AgentTurn))
            associations = list(db.scalars(select(ConversationTask).where(
                ConversationTask.conversation_id == turn.conversation_id,
            )))
            assert {item.task_id for item in associations} == {
                task["id"] for task in first_value["tasks"]
            }
            assert len(associations) == 2
    finally:
        engine.dispose()


def test_json_rpc_request_id_cannot_be_reused_for_another_tool(monkeypatch, tmp_path):
    engine, factory, _ = isolated(monkeypatch, tmp_path)
    try:
        created = mcp._reply({
            "jsonrpc": "2.0", "id": "shared-id", "method": "tools/call",
            "params": {"name": "create_task", "arguments": {
                "title": "A", "prompt": "A",
            }},
        })
        assert created["result"]["isError"] is False
        conflict = mcp._reply({
            "jsonrpc": "2.0", "id": "shared-id", "method": "tools/call",
            "params": {"name": "create_workflow", "arguments": {
                "title": "B", "tasks": [{"key": "b", "title": "B", "prompt": "B"}],
            }},
        })
        assert conflict["result"]["isError"] is True
        assert "不同的工具参数" in conflict["result"]["content"][0]["text"]
        with factory() as db:
            assert len(list(db.scalars(select(Task)))) == 1
            assert len(list(db.scalars(select(Workflow)))) == 0
    finally:
        engine.dispose()

 
def test_json_rpc_request_id_reuse_with_different_arguments_is_rejected(monkeypatch, tmp_path):
    engine, factory, _ = isolated(monkeypatch, tmp_path)
    try:
        first = mcp._reply({
            "jsonrpc": "2.0", "id": "same-id", "method": "tools/call",
            "params": {"name": "create_task", "arguments": {
                "title": "Original", "prompt": "Original arguments",
            }},
        })
        assert first["result"]["isError"] is False
        retry = mcp._reply({
            "jsonrpc": "2.0", "id": "same-id", "method": "tools/call",
            "params": {"name": "create_task", "arguments": {
                "title": "Different", "prompt": "Different arguments",
            }},
        })
        assert retry["result"]["isError"] is True
        assert "不同的工具参数" in retry["result"]["content"][0]["text"]
        with factory() as db:
            assert len(list(db.scalars(select(Task)))) == 1
    finally:
        engine.dispose()


def test_broker_client_import_does_not_initialize_host_database(tmp_path):
    db_path = tmp_path / "host-storage" / "awos.db"
    env = os.environ.copy()
    env["AI_WORK_OS_MCP_BROKER_SOCKET"] = str(tmp_path / "missing-broker.sock")
    env["AI_WORK_OS_DB"] = str(db_path)
    code = (
        "import sys; import ai_work_os.mcp_control_plane; "
        "assert 'ai_work_os.db' not in sys.modules"
    )
    subprocess.run([sys.executable, "-c", code], check=True, env=env)
    assert not db_path.parent.exists()


def test_request_execution_creates_pending_approval_and_is_idempotent(monkeypatch, tmp_path):
    engine, factory, (project_id, _) = isolated(monkeypatch, tmp_path)
    try:
        mcp.call_tool("start_goal", {"goal": "修复登录页面并验证"}, request_id="goal-before-write")
        args = {
            "title": "修复登录页面", "prompt": "修复项目中的登录页面并运行验证",
            "acceptance_criteria": "登录流程测试通过", "verification_commands": ["pytest -q tests/test_login.py"],
        }
        first = mcp.call_tool("request_execution", args, request_id="write-request-1")
        second = mcp.call_tool("request_execution", args, request_id="write-request-1")
        assert first == second
        assert first["permission_mode"] == "configured"
        assert first["requires_approval"] is True
        assert first["approval_status"] == "pending"
        with factory() as db:
            task = db.get(Task, first["id"])
            approval = db.scalar(select(ExecutionApproval).where(ExecutionApproval.task_id == task.id))
            assert task.project_id == project_id
            assert task.status == "queued"
            assert task.verification_commands == ["pytest -q tests/test_login.py"]
            assert approval.status == "pending"
            assert approval.project_id == project_id
            assert approval.scope_hash
            run = db.scalar(select(MasterRun))
            assert db.scalar(select(MasterRunTask.id).where(
                MasterRunTask.master_run_id == run.id,
                MasterRunTask.task_id == task.id,
            )) is not None
            assert db.scalar(select(MCPToolInvocation).where(
                MCPToolInvocation.request_id == "s:write-request-1"
            )) is not None
            turn = db.scalar(select(AgentTurn))
            assert db.scalar(select(ConversationTask.id).where(
                ConversationTask.conversation_id == turn.conversation_id,
                ConversationTask.task_id == task.id,
            )) is not None
            assert db.scalar(select(ConversationTask.id).where(
                ConversationTask.task_id == task.id,
            )) is not None
    finally:
        engine.dispose()


def test_cancel_goal_requests_cancellation_of_running_tasks(monkeypatch, tmp_path):
    engine, factory, _ = isolated(monkeypatch, tmp_path)
    try:
        mcp.call_tool("start_goal", {"goal": "取消运行中的任务"}, request_id="running-cancel-start")
        workflow = mcp.call_tool("create_workflow", {
            "title": "仍在执行的工作流",
            "tasks": [{"key": "work", "title": "运行中任务", "prompt": "执行只读检查"}],
        }, request_id="running-cancel-workflow")
        task_id = workflow["tasks"][0]["id"]
        with factory() as db:
            row = db.get(Task, task_id)
            row.status = "running"
            db.commit()
        result = mcp.call_tool("cancel_goal", {}, request_id="running-cancel-goal")
        assert result["status"] == "cancelling"
        assert result["cancellation_requested_tasks"] == 1
        try:
            mcp.call_tool("create_task", {
                "title": "取消后不应创建", "prompt": "测试取消状态保护",
            }, request_id="running-cancel-create-task")
        except mcp.ToolError as exc:
            assert "正在等待关联任务停止" in str(exc)
        else:
            raise AssertionError("cancelling goal must reject new tasks")
        with factory() as db:
            row = db.get(Task, task_id)
            assert row.status == "running"
            assert row.cancel_requested == 1
            workflow_row = db.get(Workflow, workflow["id"])
            assert workflow_row.status not in {"cancelled", "succeeded", "failed"}
            events = list(db.scalars(select(TaskEvent).where(TaskEvent.task_id == task_id)))
            assert any(event.event_type == "task.cancel_requested" for event in events)
    finally:
        engine.dispose()


def test_cancel_goal_revokes_pending_execution_approval(monkeypatch, tmp_path):
    engine, factory, _ = isolated(monkeypatch, tmp_path)
    try:
        mcp.call_tool("start_goal", {"goal": "取消待审批写入"}, request_id="approval-cancel-start")
        task = mcp.call_tool("request_execution", {
            "title": "受控写入申请", "prompt": "修改指定文件",
            "verification_commands": ["python -m pytest -q"],
        }, request_id="approval-cancel-task")
        assert task["approval_status"] == "pending"
        mcp.call_tool("cancel_goal", {}, request_id="approval-cancel-goal")
        with factory() as db:
            approval = db.scalar(select(ExecutionApproval).where(
                ExecutionApproval.task_id == task["id"],
            ))
            assert approval.status == "revoked"
            assert approval.decision_source == "task_state"
    finally:
        engine.dispose()


def test_workflow_and_dag_tasks_are_linked_to_active_goal(monkeypatch, tmp_path):
    engine, factory, _ = isolated(monkeypatch, tmp_path)
    try:
        started = mcp.call_tool(
            "start_goal", {"goal": "交付一个完整功能"},
            request_id="goal-dag-start",
        )
        workflow = mcp.call_tool("create_workflow", {
            "title": "功能交付 DAG",
            "tasks": [
                {"key": "inspect", "title": "检查", "prompt": "检查现状"},
                {"key": "build", "title": "实现", "prompt": "实现功能", "depends_on": ["inspect"]},
                {"key": "verify", "title": "验证", "prompt": "验证功能",
                 "depends_on": ["build"], "verification_commands": ["python -m pytest -q"]},
            ],
        }, request_id="goal-dag-create")
        goal = mcp.call_tool("get_goal", {})
        assert goal["workflows"][0]["workflow_id"] == workflow["id"]
        with factory() as db:
            assert db.scalar(select(MasterRunWorkflow).where(
                MasterRunWorkflow.master_run_id == started["id"],
                MasterRunWorkflow.workflow_id == workflow["id"],
            )) is not None
            links = list(db.scalars(select(MasterRunTask).where(
                MasterRunTask.master_run_id == started["id"],
            )))
            assert len(links) == 3
            verify = db.get(Task, next(
                link.task_id for link in links
                if db.get(Task, link.task_id).title == "验证"
            ))
            assert verify.verification_commands == ["python -m pytest -q"]
    finally:
        engine.dispose()



class _SimulatedProcessCrash(BaseException):
    """Bypass normal exception handlers to model an abrupt process termination."""


def _assert_managed_retry_completed(factory, request_id):
    from ai_work_os.workspaces import TaskWorkspace

    with factory() as db:
        receipt = db.query(MCPToolInvocation).filter_by(
            request_id=f"s:{request_id}",
        ).one()
        task = db.get(Task, receipt.result["id"])
        workspace = db.query(TaskWorkspace).filter_by(task_id=task.id).one()
        assert receipt.result.get("_workspace_provisioning") is None
        assert task.status == "queued"
        assert task.workspace_path == workspace.workspace_path
        assert workspace.status == "ready"
        assert db.query(Task).filter_by(id=task.id).count() == 1
        assert db.query(TaskWorkspace).filter_by(task_id=task.id).count() == 1
        assert db.query(TaskEvent).filter_by(
            task_id=task.id, event_type="task.queued",
        ).count() == 1
        return task.id, workspace.workspace_path


def test_managed_task_retry_recovers_crash_before_git_worktree_add(monkeypatch, tmp_path):
    from ai_work_os import workspaces
    from ai_work_os.workspaces import TaskWorkspace

    engine, factory, (project_id, _) = isolated(monkeypatch, tmp_path)
    try:
        _attach_default_repository(factory, project_id, tmp_path, monkeypatch)
        original_git = workspaces._git
        crashed = False

        def crash_before_add(path, *args):
            nonlocal crashed
            if not crashed and args[:2] == ("worktree", "add"):
                crashed = True
                raise _SimulatedProcessCrash()
            return original_git(path, *args)

        monkeypatch.setattr(workspaces, "_git", crash_before_add)
        args = {"title": "Recover before Git", "prompt": "Resume provisioning"}
        try:
            mcp.call_tool("create_task", args, request_id="crash-before-git")
        except _SimulatedProcessCrash:
            pass
        else:
            raise AssertionError("expected simulated process termination")
        with factory() as db:
            task = db.query(Task).filter_by(project_id=project_id).one()
            receipt = db.query(MCPToolInvocation).filter_by(
                request_id="s:crash-before-git",
            ).one()
            workspace = db.query(TaskWorkspace).filter_by(task_id=task.id).one()
            assert task.status == "preparing_workspace"
            assert workspace.status == "provisioning"
            assert receipt.result["_workspace_provisioning"] is True
            assert not Path(workspace.workspace_path).exists()

        monkeypatch.setattr(workspaces, "_git", original_git)
        retried = mcp.call_tool("create_task", args, request_id="crash-before-git")
        task_id, _ = _assert_managed_retry_completed(factory, "crash-before-git")
        assert retried["id"] == task_id
    finally:
        engine.dispose()


def test_managed_task_retry_recovers_crash_after_git_worktree_add(monkeypatch, tmp_path):
    from ai_work_os import workspaces
    from ai_work_os.workspaces import TaskWorkspace

    engine, factory, (project_id, _) = isolated(monkeypatch, tmp_path)
    try:
        _attach_default_repository(factory, project_id, tmp_path, monkeypatch)
        original_verify = workspaces._verify_worktree
        crashed = False

        def crash_after_add(record, repository, **kwargs):
            nonlocal crashed
            if not crashed:
                crashed = True
                raise _SimulatedProcessCrash()
            return original_verify(record, repository, **kwargs)

        monkeypatch.setattr(workspaces, "_verify_worktree", crash_after_add)
        args = {"title": "Recover after Git", "prompt": "Verify existing worktree"}
        try:
            mcp.call_tool("create_task", args, request_id="crash-after-git")
        except _SimulatedProcessCrash:
            pass
        else:
            raise AssertionError("expected simulated process termination")
        with factory() as db:
            task = db.query(Task).filter_by(project_id=project_id).one()
            workspace = db.query(TaskWorkspace).filter_by(task_id=task.id).one()
            receipt = db.query(MCPToolInvocation).filter_by(
                request_id="s:crash-after-git",
            ).one()
            assert task.status == "preparing_workspace"
            assert workspace.status == "provisioning"
            assert Path(workspace.workspace_path, "README.md").read_text() == "master workspace fixture\n"
            assert receipt.result["_workspace_provisioning"] is True

        monkeypatch.setattr(workspaces, "_verify_worktree", original_verify)
        retried = mcp.call_tool("create_task", args, request_id="crash-after-git")
        task_id, workspace_path = _assert_managed_retry_completed(factory, "crash-after-git")
        assert retried["id"] == task_id
        assert Path(workspace_path, "README.md").read_text() == "master workspace fixture\n"
    finally:
        engine.dispose()


def test_managed_task_retry_recovers_crash_after_workspace_ready_before_queue(monkeypatch, tmp_path):
    from ai_work_os import workspaces
    from ai_work_os.workspaces import TaskWorkspace

    engine, factory, (project_id, _) = isolated(monkeypatch, tmp_path)
    try:
        _attach_default_repository(factory, project_id, tmp_path, monkeypatch)
        original_provision = workspaces.provision_task_workspace
        crashed = False

        def crash_before_master_finalization(task_id, repository_id, **kwargs):
            nonlocal crashed
            result = original_provision(task_id, repository_id, **kwargs)
            if not crashed:
                crashed = True
                raise _SimulatedProcessCrash()
            return result

        monkeypatch.setattr(workspaces, "provision_task_workspace", crash_before_master_finalization)
        args = {"title": "Recover before queue", "prompt": "Finalize the prepared workspace"}
        try:
            mcp.call_tool("create_task", args, request_id="crash-before-queue")
        except _SimulatedProcessCrash:
            pass
        else:
            raise AssertionError("expected simulated process termination")
        with factory() as db:
            task = db.query(Task).filter_by(project_id=project_id).one()
            workspace = db.query(TaskWorkspace).filter_by(task_id=task.id).one()
            receipt = db.query(MCPToolInvocation).filter_by(
                request_id="s:crash-before-queue",
            ).one()
            assert task.status == "preparing_workspace"
            assert task.workspace_path == workspace.workspace_path
            assert workspace.status == "ready"
            assert receipt.result["_workspace_provisioning"] is True
            assert db.query(TaskEvent).filter_by(
                task_id=task.id, event_type="task.queued",
            ).count() == 0

        monkeypatch.setattr(workspaces, "provision_task_workspace", original_provision)
        retried = mcp.call_tool("create_task", args, request_id="crash-before-queue")
        task_id, _ = _assert_managed_retry_completed(factory, "crash-before-queue")
        assert retried["id"] == task_id
    finally:
        engine.dispose()


def test_concurrent_duplicate_workspace_provisioning_is_serialized(monkeypatch, tmp_path):
    monkeypatch.setenv("AI_WORK_OS_STORAGE", str(tmp_path / "storage"))
    active = 0
    max_active = 0
    state_lock = threading.Lock()

    def fake_provision(task_id, repository_id, *, allow_preparing=False, queue_on_ready=True):
        nonlocal active, max_active
        with state_lock:
            active += 1
            max_active = max(max_active, active)
        try:
            time.sleep(0.05)
            return {"task_id": task_id, "repository_id": repository_id, "status": "ready"}
        finally:
            with state_lock:
                active -= 1

    monkeypatch.setattr(workspaces, "_provision_task_workspace_locked", fake_provision)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(
                workspaces.provision_task_workspace,
                "duplicate-task", "repository",
                allow_preparing=True, queue_on_ready=False,
            )
            for _ in range(2)
        ]
        results = [future.result(timeout=5) for future in futures]

    assert results == [
        {"task_id": "duplicate-task", "repository_id": "repository", "status": "ready"},
    ] * 2
    assert max_active == 1
