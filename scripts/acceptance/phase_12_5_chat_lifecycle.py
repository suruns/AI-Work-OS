from __future__ import annotations

import asyncio
import atexit
import json
import os
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

from playwright.sync_api import sync_playwright


def _git(path: Path, *args: str, env: dict[str, str] | None = None) -> str:
    result = subprocess.run(
        ["git", "-C", str(path), *args],
        text=True, capture_output=True, check=False, env=env,
    )
    if result.returncode:
        raise RuntimeError(f"git {' '.join(args)} failed: {result.stderr}")
    return result.stdout.strip()


def _walk(value):
    if isinstance(value, dict):
        if value.get("type") == "tool_use" and isinstance(value.get("name"), str):
            yield value["name"]
        for item in value.get("tool_activity") or []:
            if isinstance(item, dict) and isinstance(item.get("name"), str):
                yield item["name"]
        for child in value.values():
            yield from _walk(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk(child)


def _stop_server(server: subprocess.Popen) -> None:
    if server.poll() is None:
        server.terminate()
        try:
            server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait(timeout=5)


def _run_turn(turn_id: str, *, claim_turn, execute_turn) -> None:
    worker_id = f"phase-12-5-master-{uuid.uuid4().hex[:8]}"
    claimed = claim_turn(worker_id)
    if claimed != turn_id:
        raise RuntimeError(f"expected to claim Master Agent turn {turn_id}, claimed {claimed}")
    asyncio.run(execute_turn(turn_id, worker_id))


def _enqueue_turn(conversation_id: str, content: str, *, SessionLocal, AgentTurn, ConversationMessage) -> str:
    with SessionLocal() as db:
        message = ConversationMessage(
            conversation_id=conversation_id, role="user", content=content,
            message_metadata={},
        )
        db.add(message)
        db.flush()
        turn = AgentTurn(
            conversation_id=conversation_id, user_message_id=message.id,
            status="queued", adapter="claude-code",
        )
        db.add(turn)
        db.commit()
        return turn.id


def _verification_commands(filename: str, content: str) -> list[str]:
    return [
        f"test -f {shlex.quote(filename)}",
        f"grep -Fx {shlex.quote(content)} {shlex.quote(filename)}",
    ]


def main() -> int:
    root = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(root / "src"))

    claude_bin = os.getenv("AI_WORK_OS_CLAUDE_BIN", "claude")
    bwrap_bin = os.getenv("AI_WORK_OS_BWRAP_BIN", "bwrap")
    if os.getuid() == 0:
        print("FAIL: Phase 12.5 Bubblewrap acceptance cannot run as root")
        return 2
    if shutil.which(claude_bin) is None or shutil.which(bwrap_bin) is None:
        print("FAIL: Claude Code CLI and Bubblewrap must both be available on PATH")
        return 2
    if not os.getenv("AI_WORK_OS_CLAUDE_MODEL", "").strip():
        print("FAIL: set AI_WORK_OS_CLAUDE_MODEL to a model available through this CLI gateway")
        return 2
    if os.getenv("AI_WORK_OS_SANDBOX_MODE", "").strip().lower() != "bubblewrap":
        print("FAIL: set AI_WORK_OS_SANDBOX_MODE=bubblewrap")
        return 2
    os.environ.setdefault("AI_WORK_OS_SANDBOX_NETWORK", "host")
    os.environ.setdefault("AI_WORK_OS_MASTER_MAX_TURNS", "40")

    with tempfile.TemporaryDirectory(prefix="awos-phase-12-5-e2e-") as temp:
        temp_path = Path(temp)
        source = temp_path / "source-repository"
        source.mkdir()
        storage = temp_path / "storage"
        storage.mkdir()
        db_path = temp_path / "awos.db"
        os.environ["AI_WORK_OS_DB"] = f"sqlite:///{db_path}"
        os.environ["AI_WORK_OS_STORAGE"] = str(storage)
        os.environ["AI_WORK_OS_WORKTREE_ROOT"] = str(storage / "worktrees")

        git_env = {
            **os.environ,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "AI Work OS Phase 12.5 Acceptance",
            "GIT_AUTHOR_EMAIL": "phase-12-5@example.invalid",
            "GIT_COMMITTER_NAME": "AI Work OS Phase 12.5 Acceptance",
            "GIT_COMMITTER_EMAIL": "phase-12-5@example.invalid",
        }
        _git(source, "init", "-b", "main", env=git_env)
        (source / "README.md").write_text("Phase 12.5 isolated acceptance fixture\n", encoding="utf-8")
        _git(source, "add", "README.md", env=git_env)
        _git(source, "commit", "-m", "Phase 12.5 isolated fixture", env=git_env)
        source_head = _git(source, "rev-parse", "HEAD")

        from sqlalchemy import select
        from fastapi.testclient import TestClient
        from ai_work_os.api import app
        from ai_work_os.db import Base, SessionLocal, engine
        from ai_work_os.models import (
            AgentTurn, AgentTurnEvent, Conversation, ConversationMessage,
            ConversationTask, ExecutionApproval, MCPToolInvocation, Project, Task, TaskEvent,
        )
        from ai_work_os.master_agent import _claim_turn, execute_turn
        from ai_work_os.execution_approval import execution_workspace_path
        from ai_work_os.repositories import ProjectRepository, Repository
        from ai_work_os.workspaces import TaskWorkspace
        from ai_work_os import worker

        Base.metadata.create_all(bind=engine)
        client = TestClient(app)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            api_port = probe.getsockname()[1]
        base_url = f"http://127.0.0.1:{api_port}"
        server_env = {
            **os.environ,
            "PYTHONPATH": os.pathsep.join([str(root / "src"), os.environ.get("PYTHONPATH", "")]).rstrip(os.pathsep),
        }
        server = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "ai_work_os.api:app",
             "--host", "127.0.0.1", "--port", str(api_port), "--log-level", "warning"],
            cwd=root, env=server_env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        atexit.register(_stop_server, server)
        for _ in range(200):
            if server.poll() is not None:
                raise RuntimeError("isolated Chat API server exited during startup")
            try:
                with urllib.request.urlopen(base_url + "/health", timeout=0.5) as response:
                    if response.status == 200:
                        break
            except (OSError, urllib.error.URLError):
                time.sleep(0.1)
        else:
            raise RuntimeError("isolated Chat API server did not become healthy")
        with SessionLocal() as db:
            project = Project(
                name="Phase 12.5 real MCP managed workflow",
                slug=f"phase-12-5-{uuid.uuid4().hex[:10]}",
                workspace_path=str(source),
                status="active",
            )
            conversation = Conversation(
                project_id=None, title="Phase 12.5 real end-to-end acceptance", status="active",
            )
            db.add_all([project, conversation])
            db.flush()
            conversation.project_id = project.id
            db.commit()
            project_id, conversation_id = project.id, conversation.id

        registered = client.post("/repositories", json={
            "name": "Phase 12.5 isolated source repository", "path": str(source),
        })
        if registered.status_code != 201:
            raise RuntimeError(f"temporary repository registration failed: {registered.status_code} {registered.text}")
        repository_id = registered.json()["id"]
        attached = client.post(f"/projects/{project_id}/repositories", json={
            "repository_id": repository_id, "is_default": True,
        })
        if attached.status_code != 201:
            raise RuntimeError(f"default repository binding failed: {attached.status_code} {attached.text}")

        filename = "phase-12-5-proof.txt"
        file_content = "phase-12-5 managed execution proof"
        first_prompt = f"""Use the connected ai-work-os MCP tools now; do not merely describe actions.
Call get_project_overview and list_tasks first.
Then call request_execution exactly once with title "Phase 12.5 approved managed write" and prompt:
"Create exactly one file named {filename} at the root of the current task workspace. Its complete content must be exactly: {file_content}
Use Claude Code file editing tools only. Do not use Shell/Bash, do not call MCP tools, and do not create or modify any other file."
Set acceptance_criteria to "The file exists only in this task's managed worktree and the source repository remains unchanged."
Set verification_commands to ["test -f {filename}", "grep -Fx '{file_content}' {filename}"].
Do not call create_task or create_workflow. Do not approve the request.
After the tool succeeds, report the returned task ID and approval ID. Do not use shell commands or file-editing tools in this Master Agent turn."""

        first_turn_id = _enqueue_turn(
            conversation_id, first_prompt,
            SessionLocal=SessionLocal, AgentTurn=AgentTurn, ConversationMessage=ConversationMessage,
        )
        _run_turn(first_turn_id, claim_turn=_claim_turn, execute_turn=execute_turn)

        with SessionLocal() as db:
            first_turn = db.get(AgentTurn, first_turn_id)
            first_events = list(db.scalars(select(AgentTurnEvent).where(
                AgentTurnEvent.turn_id == first_turn_id
            )))
            project_record = db.get(Project, project_id)
            repository_record = db.get(Repository, repository_id)
            default_link = db.scalar(select(ProjectRepository).where(
                ProjectRepository.project_id == project_id,
                ProjectRepository.repository_id == repository_id,
                ProjectRepository.is_default.is_(True),
            ))
            tasks = list(db.scalars(select(Task).where(Task.project_id == project_id)))
            invocations = list(db.scalars(select(MCPToolInvocation).where(
                MCPToolInvocation.turn_id == first_turn_id
            )))
            if len(tasks) != 1:
                raise RuntimeError(f"expected exactly one MCP-created task, found {len(tasks)}")
            task = tasks[0]
            task_id = task.id
            conversation_link = db.scalar(select(ConversationTask).where(
                ConversationTask.conversation_id == conversation_id,
                ConversationTask.task_id == task_id,
            ))
            if conversation_link is None:
                raise RuntimeError("MCP-created task was not linked to its originating Chat conversation")
            workspace = db.scalar(select(TaskWorkspace).where(TaskWorkspace.task_id == task_id))
            approval = db.scalar(select(ExecutionApproval).where(ExecutionApproval.task_id == task_id))
            approval_id = approval.id if approval else None
            scope_valid = execution_workspace_path(db, task, project_record) is not None
            called_first = {
                name.removeprefix("mcp__awos__")
                for event in first_events for name in _walk(event.payload)
            }
            first_start = next((event for event in first_events if event.event_type == "turn.executor_started"), None)
            sandbox_first = (first_start.payload or {}).get("sandbox", {}) if first_start else {}
            first_session_id = first_turn.cli_session_id if first_turn else None
            first_status = first_turn.status if first_turn else "missing"
            invocation_names = [item.tool_name for item in invocations]

            if (
                first_status != "succeeded"
                or not {"get_project_overview", "list_tasks", "request_execution"}.issubset(called_first)
                or invocation_names.count("request_execution") != 1
                or default_link is None
                or repository_record is None
                or task.status != "queued"
                or task.permission_mode != "configured"
                or not task.requires_approval
                or workspace is None
                or workspace.status != "ready"
                or workspace.repository_id != repository_id
                or workspace.owner_task_id != task_id
                or task.workspace_path != workspace.workspace_path
                or Path(task.workspace_path) == source
                or not workspace.branch_name.endswith(task_id)
                or approval is None
                or approval.status != "pending"
                or approval.workspace_path != workspace.workspace_path
                or not scope_valid
                or sandbox_first.get("backend") != "bubblewrap"
                or sandbox_first.get("mcp_broker_socket") != "/run/awos-mcp.sock"
                or sandbox_first.get("workspace_access") != "read_only"
                or not sandbox_first.get("mcp_runtime_mounts")
            ):
                raise RuntimeError(
                    "Master Agent MCP did not create exactly one correctly bound, pending managed-workspace approval; "
                    f"turn={first_status} tools={sorted(called_first)} invocation_names={invocation_names} "
                    f"task_status={task.status} workspace={workspace.status if workspace else None} "
                    f"approval={approval.status if approval else None} sandbox={sandbox_first}"
                )
            managed_path = Path(workspace.workspace_path)
            if _git(managed_path, "rev-parse", "HEAD") != source_head:
                raise RuntimeError("managed worktree does not start at the registered source repository HEAD")

        # The user approves from Chat; the harness never calls the approval API directly.
        worker_id = f"phase-12-5-worker-{uuid.uuid4().hex[:8]}"
        if worker.claim_task(worker_id) is not None:
            raise RuntimeError("Worker claimed the task before Chat approval")
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            page = browser.new_page()
            page.on("dialog", lambda dialog: dialog.accept())
            try:
                page.goto(base_url, wait_until="domcontentloaded")
                page.locator("#connection").filter(has_text="API 已连接").wait_for(timeout=15_000)
                page.locator("#project-context").select_option(project_id)
                page.locator(".conversation").filter(has_text="Phase 12.5 real end-to-end acceptance").click()
                card = page.locator(".task-card").filter(has_text="Phase 12.5 approved managed write")
                card.wait_for(timeout=15_000)
                card.get_by_role("button", name="批准执行").click()
                page.wait_for_function(
                    """async (approvalId) => {
                      const response = await fetch('/execution-approvals/' + approvalId);
                      if (!response.ok) return false;
                      const approval = await response.json();
                      return approval.status === 'approved' && approval.scope_valid === true;
                    }""",
                    arg=approval_id, timeout=15_000,
                )
                if client.get(f"/tasks/{task_id}").json()["status"] != "queued":
                    raise RuntimeError("Chat approval incorrectly implied Worker execution had started")
            finally:
                browser.close()
        with SessionLocal() as db:
            approved_record = db.get(ExecutionApproval, approval_id)
            approved_task = db.get(Task, task_id)
            if (
                approved_record is None
                or approved_record.status != "approved"
                or approved_record.workspace_path != approved_task.workspace_path
                or execution_workspace_path(db, approved_task) is None
            ):
                raise RuntimeError("approved execution scope no longer matches the managed task worktree")

        claimed = worker.claim_task(worker_id)
        if claimed != task_id:
            raise RuntimeError(f"Worker did not claim the approved task: expected={task_id}, actual={claimed}")
        asyncio.run(worker.execute_task(claimed, worker_id))

        with SessionLocal() as db:
            finished = db.get(Task, task_id)
            workspace_record = db.scalar(select(TaskWorkspace).where(TaskWorkspace.task_id == task_id))
            approval_record = db.get(ExecutionApproval, approval_id)
            task_events = list(db.scalars(select(TaskEvent).where(
                TaskEvent.task_id == task_id
            ).order_by(TaskEvent.id)))
            event_types = {event.event_type for event in task_events}
            worker_start = next((event for event in task_events if event.event_type == "executor.started"), None)
            worker_command = str((worker_start.payload or {}).get("command", "")) if worker_start else ""
            expected_events = {
                "workspace.preparation_requested", "workspace.provisioning", "workspace.ready",
                "execution.approval_requested", "execution.approval_approved",
                "executor.claimed", "executor.started", "verification.finished", "executor.finished",
            }
            missing_events = sorted(expected_events - event_types)
            if (
                finished is None
                or finished.status != "succeeded"
                or finished.verification_status != "passed"
                or workspace_record is None
                or workspace_record.status != "ready"
                or approval_record is None
                or approval_record.status != "approved"
                or missing_events
                or worker_start is None
                or (worker_start.payload or {}).get("permission_mode") != "configured"
                or (worker_start.payload or {}).get("mcp_policy") != "deny_all"
                or "acceptEdits" not in worker_command
                or "bypassPermissions" in worker_command
                or "--dangerously-skip-permissions" in worker_command
            ):
                raise RuntimeError(
                    "Worker execution or audit/sandbox policy assertions failed: "
                    f"task={finished.status if finished else None}/"
                    f"{finished.verification_status if finished else None} "
                    f"workspace={workspace_record.status if workspace_record else None} "
                    f"approval={approval_record.status if approval_record else None} "
                    f"missing_events={missing_events} command={worker_command}"
                )
            target = Path(workspace_record.workspace_path) / filename
            if not target.is_file() or target.read_text(encoding="utf-8").strip() != file_content:
                raise RuntimeError("Worker did not create the exact expected file in the managed worktree")
            if (source / filename).exists() or _git(source, "status", "--porcelain"):
                raise RuntimeError("source repository was modified by managed task execution")
            if _git(source, "rev-parse", "HEAD") != source_head:
                raise RuntimeError("source repository HEAD changed during managed task execution")
            managed_changes = _git(Path(workspace_record.workspace_path), "status", "--porcelain")
            if managed_changes != f"?? {filename}":
                raise RuntimeError(f"unexpected managed worktree changes: {managed_changes!r}")
            audit_count = len(task_events)
            final_workspace_path = workspace_record.workspace_path
            final_branch = workspace_record.branch_name
            final_task_status = finished.status
            final_verification = finished.verification_status

        # Reload Chat after Worker completion and inspect persisted events, artifacts and diff.
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            page = browser.new_page()
            try:
                page.goto(base_url, wait_until="domcontentloaded")
                page.locator("#connection").filter(has_text="API 已连接").wait_for(timeout=15_000)
                card = page.locator(".task-card").filter(has_text="Phase 12.5 approved managed write")
                card.wait_for(timeout=15_000)
                card.get_by_text("已成功").wait_for(timeout=15_000)
                card.get_by_role("button", name="查看执行日志、事件与文件差异").click()
                card.get_by_role("button", name=filename).click()
                card.locator(".task-diff pre").filter(has_text=file_content).wait_for(timeout=15_000)
            finally:
                browser.close()

        second_prompt = f"""Use the connected ai-work-os MCP tools now.
Call get_task with task_id "{task_id}" and call list_tasks filtered to status "succeeded".
Use the returned persisted state, not assumptions. Confirm the task status and verification status.
Reply in Simplified Chinese and include this exact marker: PHASE_12_5_RESULT_SUCCEEDED
Do not create tasks, request execution, approve anything, or use shell/file-editing tools."""
        second_turn_id = _enqueue_turn(
            conversation_id, second_prompt,
            SessionLocal=SessionLocal, AgentTurn=AgentTurn, ConversationMessage=ConversationMessage,
        )
        _run_turn(second_turn_id, claim_turn=_claim_turn, execute_turn=execute_turn)

        with SessionLocal() as db:
            second_turn = db.get(AgentTurn, second_turn_id)
            second_events = list(db.scalars(select(AgentTurnEvent).where(
                AgentTurnEvent.turn_id == second_turn_id
            )))
            conversation = db.get(Conversation, conversation_id)
            assistant_message = db.get(ConversationMessage, second_turn.assistant_message_id) if second_turn else None
            second_text = assistant_message.content if assistant_message else ""
            called_second = {
                name.removeprefix("mcp__awos__")
                for event in second_events for name in _walk(event.payload)
            }
            second_start = next((event for event in second_events if event.event_type == "turn.executor_started"), None)
            sandbox_second = (second_start.payload or {}).get("sandbox", {}) if second_start else {}
            second_session_id = second_turn.cli_session_id if second_turn else None
            if (
                second_turn is None
                or second_turn.status != "succeeded"
                or not {"get_task", "list_tasks"}.issubset(called_second)
                or "PHASE_12_5_RESULT_SUCCEEDED" not in second_text
                or not first_session_id
                or first_session_id != second_session_id
                or conversation.cli_session_id != first_session_id
                or sandbox_second.get("backend") != "bubblewrap"
                or sandbox_second.get("mcp_broker_socket") != "/run/awos-mcp.sock"
                or sandbox_second.get("workspace_access") != "read_only"
            ):
                raise RuntimeError(
                    "second Master Agent turn did not resume the same session and summarize persisted task state: "
                    f"status={second_turn.status if second_turn else None} tools={sorted(called_second)} "
                    f"session_ids={first_session_id}/{second_session_id} reply={second_text[-800:]!r}"
                )

        first_socket = Path("/tmp") / f"awos-mcp-{first_turn_id}.sock"
        second_socket = Path("/tmp") / f"awos-mcp-{second_turn_id}.sock"
        if first_socket.exists() or second_socket.exists():
            raise RuntimeError("Master Agent MCP broker socket was not cleaned up")

        print("PASS: Phase 12.5 real MCP -> managed workspace -> Chat approval -> Worker -> Chat evidence -> Master summary")
        print(f"master_turns=2 session_continuity=true session_id={first_session_id}")
        print(f"task_status={final_task_status} verification={final_verification} workspace_status=ready")
        print(f"approval_workspace=task-specific source_repository_unchanged=true approval_surface=Chat")
        print(f"workspace_branch={final_branch} task_changes=?? {filename}")
        print("sandbox=master:bubblewrap worker:bubblewrap")
        print(f"master_tools_first={','.join(sorted(called_first))}")
        print(f"master_tools_second={','.join(sorted(called_second))}")
        print(f"audit_events={audit_count} broker_socket_cleanup=passed")
        _stop_server(server)
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
