import hashlib
import json
import os
import re
import stat
import subprocess
from uuid import uuid4
from pathlib import Path, PurePosixPath
from urllib.parse import quote
from fastapi.responses import FileResponse
from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from .db import Base, SessionLocal, engine, ensure_schema_compatibility
from .models import AgentTurn, AgentTurnEvent, Conversation, ConversationMessage, ConversationTask, DeliveryReview, ExecutionApproval, MasterRun, MasterRunWorkflow, Project, Task, TaskEvent, Workflow, WorkflowTaskDependency, Worker, utcnow
from .execution_approval import router as execution_approval_router, _payload as execution_approval_payload
from .repositories import Repository, router as repositories_router
from .workspaces import TaskWorkspace, _git_bin, _verify_registered_repository, _verify_worktree, router as workspaces_router
from .schemas import AgentTurnEventRead, AgentTurnRead, ConversationCreate, ConversationMessageCreate, ConversationMessageRead, ConversationUpdate, ProjectCreate, ProjectUpdate, TaskCreate, TaskRead, TaskEventRead, WorkflowCreate

Base.metadata.create_all(bind=engine)
ensure_schema_compatibility()
app = FastAPI(title="AI Work OS API", version="0.2.0")
app.include_router(execution_approval_router)
app.include_router(repositories_router)
app.include_router(workspaces_router)

WEB_DIR = Path(__file__).resolve().parent / "web"
STORAGE = Path(os.getenv("AI_WORK_OS_STORAGE", "./storage")).resolve()


@app.get("/", include_in_schema=False)
def chat_home():
    return FileResponse(WEB_DIR / "chat.html")


@app.get("/dashboard", include_in_schema=False)
def dashboard():
    return FileResponse(WEB_DIR / "index.html")

@app.get("/project-management", include_in_schema=False)
def project_management():
    return FileResponse(WEB_DIR / "projects.html")


@app.get("/stats")
def task_stats() -> dict:
    with SessionLocal() as db:
        rows = db.execute(select(Task.status, func.count()).group_by(Task.status)).all()
        counts = {status: count for status, count in rows}
        return {"total": sum(counts.values()), "by_status": counts}


def _duration_sample(start, end) -> int | None:
    if start is None or end is None:
        return None
    from datetime import timezone
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    if end.tzinfo is None:
        end = end.replace(tzinfo=timezone.utc)
    if end < start:
        return None
    return int((end - start).total_seconds() * 1000)


def _token_counts(value: object) -> dict[str, int]:
    """Extract only documented Claude usage token counters from result payloads."""
    keys = {
        "input_tokens", "output_tokens",
        "cache_read_input_tokens", "cache_creation_input_tokens",
    }
    totals = {key: 0 for key in keys}
    found = set()

    def visit(item: object) -> None:
        if isinstance(item, dict):
            for key, child in item.items():
                if key in keys and isinstance(child, (int, float)) and not isinstance(child, bool):
                    if child >= 0:
                        totals[key] += int(child)
                        found.add(key)
                elif isinstance(child, (dict, list)):
                    visit(child)
        elif isinstance(item, list):
            for child in item:
                visit(child)

    visit(value)
    return {key: totals[key] for key in sorted(found)}


@app.get("/insights")
def execution_insights(period_days: int = Query(default=30, ge=1, le=365)) -> dict:
    """Aggregate persisted task/workflow timings and Claude-reported usage; never estimate cost."""
    from datetime import timedelta
    now = utcnow()
    since = now - timedelta(days=period_days)
    with SessionLocal() as db:
        tasks = list(db.scalars(select(Task).where(Task.created_at >= since)))
        workflows = list(db.scalars(select(Workflow).where(Workflow.created_at >= since)))
        task_ids = [task.id for task in tasks]
        events = list(db.scalars(
            select(TaskEvent).where(
                TaskEvent.task_id.in_(task_ids),
                TaskEvent.event_type == "claude.result",
            ).order_by(TaskEvent.occurred_at, TaskEvent.id)
        )) if task_ids else []

        by_status: dict[str, int] = {}
        for task in tasks:
            by_status[task.status] = by_status.get(task.status, 0) + 1

        queue_samples = [
            value for task in tasks
            if (value := _duration_sample(task.created_at, task.started_at or (
                task.finished_at if task.status == "cancelled" else None
            ))) is not None
        ]
        execution_samples = [
            value for task in tasks
            if task.started_at is not None and task.finished_at is not None
            and (value := _duration_sample(task.started_at, task.finished_at)) is not None
        ]
        end_to_end_samples = [
            value for task in tasks
            if task.finished_at is not None
            and (value := _duration_sample(task.created_at, task.finished_at)) is not None
        ]
        terminal = [task for task in tasks if task.status in {"succeeded", "failed", "cancelled", "blocked"}]
        successful = sum(task.status == "succeeded" for task in terminal)

        workflow_durations = [
            value for workflow in workflows
            if workflow.started_at is not None and workflow.finished_at is not None
            and (value := _duration_sample(workflow.started_at, workflow.finished_at)) is not None
        ]
        workflow_end_to_end = [
            value for workflow in workflows
            if workflow.finished_at is not None
            and (value := _duration_sample(workflow.created_at, workflow.finished_at)) is not None
        ]
        workflow_task_durations = [
            _duration_sample(task.started_at, task.finished_at)
            for task in tasks if task.workflow_id and task.started_at and task.finished_at
        ]
        workflow_task_durations = [value for value in workflow_task_durations if value is not None]

        cost_total = 0.0
        cost_events = 0
        usage_events = 0
        token_totals = {
            "input_tokens": 0, "output_tokens": 0,
            "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0,
        }
        usage_tasks: set[str] = set()
        cost_tasks: set[str] = set()
        for event in events:
            payload = event.payload if isinstance(event.payload, dict) else {}
            cost = payload.get("total_cost_usd")
            if isinstance(cost, (int, float)) and not isinstance(cost, bool) and cost >= 0:
                cost_total += float(cost)
                cost_events += 1
                cost_tasks.add(event.task_id)
            usage = payload.get("usage")
            extracted = _token_counts(usage)
            if extracted:
                usage_events += 1
                usage_tasks.add(event.task_id)
                for key, value in extracted.items():
                    token_totals[key] += value

        def average(values: list[int]) -> float | None:
            return round(sum(values) / len(values), 1) if values else None

        worker_data = list_workers()
        worker_snapshot = {
            "observed_at": now,
            "registered": worker_data["total"],
            "by_status": worker_data["by_status"],
            "busy_slots": sum(item["active_task_count"] for item in worker_data["workers"]),
            "reported_capacity": sum(item["concurrency"] for item in worker_data["workers"]),
            "historical_utilization_available": False,
        }
        return {
            "period_days": period_days,
            "since": since,
            "until": now,
            "tasks": {
                "total": len(tasks), "by_status": by_status,
                "terminal": len(terminal),
                "success_rate": round(successful / len(terminal), 4) if terminal else None,
                "completed_per_day": round(len(terminal) / period_days, 2),
                "queue_wait_ms": {"average": average(queue_samples), "samples": len(queue_samples)},
                "execution_ms": {"average": average(execution_samples), "samples": len(execution_samples)},
                "end_to_end_ms": {"average": average(end_to_end_samples), "samples": len(end_to_end_samples)},
            },
            "workflows": {
                "total": len(workflows),
                "by_status": {status: sum(item.status == status for item in workflows)
                              for status in sorted({item.status for item in workflows})},
                "success_rate": (
                    round(sum(item.status == "succeeded" for item in workflows
                              if item.status in {"succeeded", "failed", "cancelled"}) /
                          sum(item.status in {"succeeded", "failed", "cancelled"} for item in workflows), 4)
                    if any(item.status in {"succeeded", "failed", "cancelled"} for item in workflows) else None
                ),
                "wall_clock_ms": {"average": average(workflow_durations), "samples": len(workflow_durations)},
                "end_to_end_ms": {"average": average(workflow_end_to_end), "samples": len(workflow_end_to_end)},
                "cumulative_task_execution_ms": sum(workflow_task_durations),
                "cumulative_task_execution_note": "Sum of member task execution time; parallel DAG tasks overlap and this is not workflow wall-clock duration.",
            },
            "usage": {
                "cost_usd": round(cost_total, 6) if cost_events else None,
                "cost_source": "Claude Code result.total_cost_usd",
                "cost_result_events": cost_events,
                "tasks_with_reported_cost": len(cost_tasks),
                "token_totals": token_totals,
                "tasks_with_reported_usage": len(usage_tasks),
                "usage_result_events": usage_events,
                "availability": "reported" if cost_events or usage_tasks else "not_collected",
                "note": "Only values emitted in persisted Claude Code result events are included. Missing values are not estimated; no model-price conversion is applied.",
            },
            "workers": worker_snapshot,
            "limitations": [
                "Metrics include tasks and workflows created within the selected period.",
                "Duration averages include only records with both required timestamps; queued tasks are not execution samples.",
                "Worker data is a current last-known snapshot, not historical utilization; heartbeat history is not retained.",
                "Token and cost coverage depends on Claude Code result events that contain usage and total_cost_usd.",
            ],
        }



@app.get("/workers")
def list_workers() -> dict:
    """Return registered workers with liveness and task-lease diagnostics."""
    now = utcnow()
    heartbeat_interval = max(5, int(os.getenv("AI_WORK_OS_WORKER_HEARTBEAT_SECONDS", "10")))
    offline_after = max(15, int(os.getenv(
        "AI_WORK_OS_WORKER_OFFLINE_AFTER_SECONDS", str(heartbeat_interval * 3)
    )))
    with SessionLocal() as db:
        records = list(db.scalars(select(Worker).order_by(Worker.last_heartbeat_at.desc())))
        items = []
        for record in records:
            last_seen = record.last_heartbeat_at
            if last_seen.tzinfo is None:
                last_seen = last_seen.replace(tzinfo=now.tzinfo)
            age_seconds = max(0, int((now - last_seen).total_seconds()))
            active_tasks = list(db.scalars(
                select(Task).where(Task.worker_id == record.worker_id, Task.status == "running")
                .order_by(Task.started_at, Task.id)
            ))
            task_items, expired_tasks = [], []
            for task in active_tasks:
                lease = task.lease_expires_at
                if lease is not None and lease.tzinfo is None:
                    lease = lease.replace(tzinfo=now.tzinfo)
                lease_expired = lease is not None and lease <= now
                if lease_expired:
                    expired_tasks.append(task.id)
                task_items.append({
                    "id": task.id, "title": task.title, "status": task.status,
                    "started_at": task.started_at, "lease_expires_at": task.lease_expires_at,
                    "lease_expired": lease_expired,
                })
            if expired_tasks:
                display_status = "lease_expired"
            elif record.status == "offline" or age_seconds > offline_after:
                display_status = "offline"
            elif active_tasks:
                display_status = "busy"
            else:
                display_status = "idle"
            items.append({
                "worker_id": record.worker_id, "hostname": record.hostname, "pid": record.pid,
                "started_at": record.started_at, "last_heartbeat_at": record.last_heartbeat_at,
                "heartbeat_age_seconds": age_seconds, "status": display_status,
                "reported_status": record.status, "concurrency": record.concurrency,
                "active_task_count": len(active_tasks), "active_tasks": task_items,
            })
        counts = {status: sum(1 for item in items if item["status"] == status)
                  for status in ("idle", "busy", "offline", "lease_expired")}
        return {"total": len(items), "by_status": counts, "workers": items}


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "service": "ai-work-os-api"}


def _project_counts(db, project_id: str) -> dict:
    task_rows = db.execute(
        select(Task.status, func.count()).where(Task.project_id == project_id).group_by(Task.status)
    ).all()
    workflow_rows = db.execute(
        select(Workflow.status, func.count()).where(Workflow.project_id == project_id).group_by(Workflow.status)
    ).all()
    conversation_rows = db.execute(
        select(Conversation.status, func.count()).where(
            Conversation.project_id == project_id
        ).group_by(Conversation.status)
    ).all()
    pending_approvals = db.scalar(
        select(func.count()).select_from(ExecutionApproval).where(
            ExecutionApproval.project_id == project_id,
            ExecutionApproval.status == "pending",
            ExecutionApproval.expires_at > utcnow(),
        )
    ) or 0
    return {
        "tasks": {status: count for status, count in task_rows},
        "workflows": {status: count for status, count in workflow_rows},
        "conversations": {status: count for status, count in conversation_rows},
        "approvals": {"pending": pending_approvals},
    }


def _project_payload(db, project: Project) -> dict:
    return {
        "id": project.id, "name": project.name, "slug": project.slug,
        "description": project.description, "workspace_path": project.workspace_path,
        "status": project.status, "created_at": project.created_at,
        "updated_at": project.updated_at, "archived_at": project.archived_at,
        "counts": _project_counts(db, project.id),
    }


def _project_slug(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.strip().lower()).strip("-")
    return slug[:180].strip("-")


def _validate_project_workspace(db, project_id: str | None, workspace: Path) -> Project | None:
    if project_id is None:
        return None
    project = db.get(Project, project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="项目不存在。")
    if project.status != "active":
        raise HTTPException(status_code=409, detail="已归档的项目不能接收新任务。")
    root = Path(project.workspace_path).resolve()
    try:
        workspace.relative_to(root)
    except ValueError:
        raise HTTPException(
            status_code=422,
            detail="workspace_path 必须是项目工作区本身或其子目录。",
        )
    return project


@app.post("/projects", status_code=201)
def create_project(body: ProjectCreate) -> dict:
    workspace = Path(body.workspace_path).expanduser().resolve()
    if not workspace.is_dir():
        raise HTTPException(status_code=422, detail="workspace_path 必须指向已存在的目录。")
    slug = _project_slug(body.slug or body.name) or f"project-{uuid4().hex[:8]}"
    with SessionLocal() as db:
        if db.scalar(select(Project.id).where(Project.slug == slug)) is not None:
            raise HTTPException(status_code=409, detail="项目 slug 已存在。")
        project = Project(
            name=body.name.strip(), slug=slug, description=body.description,
            workspace_path=str(workspace), status="active",
        )
        db.add(project)
        db.commit()
        db.refresh(project)
        return _project_payload(db, project)


@app.get("/projects")
def list_projects(
    limit: int = Query(default=100, ge=1, le=200),
    status: str | None = Query(default=None, pattern="^(active|archived)$"),
) -> list[dict]:
    with SessionLocal() as db:
        query = select(Project).order_by(Project.updated_at.desc(), Project.id).limit(limit)
        if status:
            query = query.where(Project.status == status)
        return [_project_payload(db, item) for item in db.scalars(query)]


@app.get("/projects/{project_id}")
def get_project(project_id: str) -> dict:
    with SessionLocal() as db:
        project = db.get(Project, project_id)
        if project is None:
            raise HTTPException(status_code=404, detail="项目不存在。")
        return _project_payload(db, project)


@app.patch("/projects/{project_id}")
def update_project(project_id: str, body: ProjectUpdate) -> dict:
    changes = body.model_dump(exclude_unset=True)
    with SessionLocal() as db:
        project = db.get(Project, project_id)
        if project is None:
            raise HTTPException(status_code=404, detail="项目不存在。")
        if "workspace_path" in changes and changes["workspace_path"] is not None:
            workspace = Path(changes["workspace_path"]).expanduser().resolve()
            if not workspace.is_dir():
                raise HTTPException(status_code=422, detail="workspace_path 必须指向已存在的目录。")
            existing_tasks = list(db.scalars(select(Task).where(Task.project_id == project_id)))
            if any(not Path(task.workspace_path).resolve().is_relative_to(workspace) for task in existing_tasks):
                raise HTTPException(
                    status_code=409,
                    detail="workspace_path 不能排除现有项目任务正在使用的目录。",
                )
            project.workspace_path = str(workspace)
        if "name" in changes and changes["name"] is not None:
            project.name = changes["name"].strip()
        if "slug" in changes and changes["slug"] is not None:
            slug = _project_slug(changes["slug"]) or f"project-{uuid4().hex[:8]}"
            duplicate = db.scalar(select(Project.id).where(Project.slug == slug, Project.id != project_id))
            if duplicate is not None:
                raise HTTPException(status_code=409, detail="项目 slug 已存在。")
            project.slug = slug
        if "description" in changes:
            project.description = changes["description"]
        if changes.get("status") is not None:
            project.status = changes["status"]
            project.archived_at = utcnow() if project.status == "archived" else None
        project.updated_at = utcnow()
        db.commit()
        db.refresh(project)
        return _project_payload(db, project)


@app.get("/projects/{project_id}/tasks", response_model=list[TaskRead])
def list_project_tasks(
    project_id: str, limit: int = Query(default=100, ge=1, le=200),
) -> list[Task]:
    with SessionLocal() as db:
        if db.get(Project, project_id) is None:
            raise HTTPException(status_code=404, detail="项目不存在。")
        return list(db.scalars(
            select(Task).where(Task.project_id == project_id)
            .order_by(Task.created_at.desc(), Task.id).limit(limit)
        ))


@app.get("/projects/{project_id}/workflows")
def list_project_workflows(
    project_id: str, limit: int = Query(default=100, ge=1, le=200),
) -> list[dict]:
    with SessionLocal() as db:
        if db.get(Project, project_id) is None:
            raise HTTPException(status_code=404, detail="项目不存在。")
        workflows = list(db.scalars(
            select(Workflow).where(Workflow.project_id == project_id)
            .order_by(Workflow.created_at.desc(), Workflow.id).limit(limit)
        ))
        return [_workflow_payload(db, workflow) for workflow in workflows]


def _conversation_payload(db, conversation: Conversation) -> dict:
    message_count = db.scalar(
        select(func.count()).select_from(ConversationMessage)
        .where(ConversationMessage.conversation_id == conversation.id)
    ) or 0
    pending_turn_count = db.scalar(
        select(func.count()).select_from(AgentTurn).where(
            AgentTurn.conversation_id == conversation.id,
            AgentTurn.status.in_(["queued", "running"]),
        )
    ) or 0
    last = db.scalar(
        select(ConversationMessage).where(
            ConversationMessage.conversation_id == conversation.id
        ).order_by(ConversationMessage.id.desc()).limit(1)
    )
    last_message = None if last is None else {
        "id": last.id, "role": last.role, "content": last.content[:240],
        "created_at": last.created_at,
    }
    return {
        "id": conversation.id, "project_id": conversation.project_id,
        "title": conversation.title, "status": conversation.status,
        "created_at": conversation.created_at, "updated_at": conversation.updated_at,
        "archived_at": conversation.archived_at, "message_count": message_count,
        "pending_turn_count": pending_turn_count, "last_message": last_message,
    }


@app.get("/projects/{project_id}/conversations")
def list_project_conversations(
    project_id: str, limit: int = Query(default=100, ge=1, le=200),
) -> list[dict]:
    with SessionLocal() as db:
        if db.get(Project, project_id) is None:
            raise HTTPException(status_code=404, detail="项目不存在。")
        conversations = list(db.scalars(
            select(Conversation).where(Conversation.project_id == project_id)
            .order_by(Conversation.updated_at.desc(), Conversation.id).limit(limit)
        ))
        return [_conversation_payload(db, item) for item in conversations]


@app.post("/conversations", status_code=201)
def create_conversation(body: ConversationCreate) -> dict:
    with SessionLocal() as db:
        if body.title is not None and not body.title.strip():
            raise HTTPException(status_code=422, detail="对话标题不能为空。")
        if body.project_id is not None:
            project = db.get(Project, body.project_id)
            if project is None:
                raise HTTPException(status_code=404, detail="项目不存在。")
            if project.status != "active":
                raise HTTPException(status_code=409, detail="已归档的项目不能接收新对话。")
        conversation = Conversation(
            project_id=body.project_id,
            title=(body.title or "New conversation").strip(),
            status="active",
        )
        db.add(conversation)
        db.commit()
        db.refresh(conversation)
        return _conversation_payload(db, conversation)


@app.get("/conversations")
def list_conversations(
    project_id: str | None = Query(default=None),
    status: str | None = Query(default="active", pattern="^(active|archived)$"),
    limit: int = Query(default=50, ge=1, le=200),
) -> list[dict]:
    with SessionLocal() as db:
        query = select(Conversation).order_by(
            Conversation.updated_at.desc(), Conversation.id
        ).limit(limit)
        if project_id is not None:
            query = query.where(Conversation.project_id == project_id)
        if status is not None:
            query = query.where(Conversation.status == status)
        return [_conversation_payload(db, item) for item in db.scalars(query)]


@app.get("/conversations/{conversation_id}")
def get_conversation(conversation_id: str) -> dict:
    with SessionLocal() as db:
        conversation = db.get(Conversation, conversation_id)
        if conversation is None:
            raise HTTPException(status_code=404, detail="对话不存在。")
        return _conversation_payload(db, conversation)



@app.get("/conversations/{conversation_id}/tasks")
def list_conversation_tasks(
    conversation_id: str,
    limit: int = Query(default=100, ge=1, le=200),
) -> dict:
    """Return only tasks explicitly and durably associated with this conversation."""
    with SessionLocal() as db:
        conversation = db.get(Conversation, conversation_id)
        if conversation is None:
            raise HTTPException(status_code=404, detail="对话不存在。")
        rows = db.execute(
            select(ConversationTask, Task)
            .join(Task, Task.id == ConversationTask.task_id)
            .where(
                ConversationTask.conversation_id == conversation.id,
                Task.project_id == conversation.project_id,
            )
            .order_by(ConversationTask.created_at.desc(), ConversationTask.id.desc())
            .limit(limit)
        ).all()
        items = []
        for link, task in rows:
            approval = db.scalar(
                select(ExecutionApproval).where(ExecutionApproval.task_id == task.id)
            )
            workspace = db.scalar(
                select(TaskWorkspace).where(TaskWorkspace.task_id == task.id)
            )
            approval_state = execution_approval_payload(db, approval) if approval else None
            items.append({
                "id": task.id,
                "title": task.title,
                "prompt": task.prompt,
                "project_id": task.project_id,
                "status": task.status,
                "permission_mode": task.permission_mode,
                "requires_approval": bool(task.requires_approval),
                "acceptance_criteria": task.acceptance_criteria,
                "verification_commands": task.verification_commands or [],
                "verification_status": task.verification_status,
                "exit_code": task.exit_code,
                "error_summary": task.error_summary,
                "created_at": task.created_at.isoformat() if task.created_at else None,
                "started_at": task.started_at.isoformat() if task.started_at else None,
                "finished_at": task.finished_at.isoformat() if task.finished_at else None,
                "conversation_linked_at": link.created_at.isoformat() if link.created_at else None,
                "workspace": ({
                    "id": workspace.id,
                    "status": workspace.status,
                    "workspace_path": workspace.workspace_path,
                    "branch_name": workspace.branch_name,
                    "base_branch": workspace.base_branch,
                    "base_commit": workspace.base_commit,
                } if workspace else {
                    "id": None,
                    "status": "not_managed",
                    "workspace_path": task.workspace_path,
                    "branch_name": None,
                    "base_branch": None,
                    "base_commit": None,
                }),
                "approval": ({
                    "id": approval.id,
                    "status": approval_state["status"],
                    "scope_valid": approval_state["scope_valid"],
                    "can_resubmit": approval_state["can_resubmit"],
                    "requested_at": approval.requested_at.isoformat() if approval.requested_at else None,
                    "decided_at": approval.decided_at.isoformat() if approval.decided_at else None,
                    "expires_at": approval.expires_at.isoformat() if approval.expires_at else None,
                    "decision_source": approval.decision_source,
                    "decision_note": approval.decision_note,
                    "scope_hash": approval.scope_hash,
                } if approval else None),
            })
        return {"conversation_id": conversation.id, "tasks": items}


@app.get("/master-runs")
def list_master_runs(
    status: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
) -> list[dict]:
    from . import master_run as goal_service
    with SessionLocal() as db:
        runs = list(db.scalars(
            select(MasterRun)
            .order_by(MasterRun.updated_at.desc(), MasterRun.id.desc())
            .limit(limit)
        ))
        result = []
        for run in runs:
            project = db.get(Project, run.project_id)
            tasks = goal_service.list_run_tasks(run.id, run.conversation_id, run.project_id)
            derived = goal_service.reported_run_status(run, tasks)
            if status and status not in {run.status, derived}:
                continue
            result.append({
                "id": run.id,
                "conversation_id": run.conversation_id,
                "project_id": run.project_id,
                "project_name": project.name if project else "未知项目",
                "goal": run.goal,
                "status": run.status,
                "derived_status": derived,
                "step_count": run.step_count,
                "max_steps": run.max_steps,
                "task_count": len(tasks),
                "required_task_count": sum(bool(task["required"]) for task in tasks),
                "completed_task_count": sum(
                    bool(task["required"]) and task["status"] == "succeeded"
                    and task.get("verification_status") in {"passed", "not_required"}
                    for task in tasks
                ),
                "updated_at": run.updated_at.isoformat() if run.updated_at else None,
            })
        return result


@app.get("/projects/{project_id}/master-runs")
def list_project_master_runs(
    project_id: str,
    status: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
) -> list[dict]:
    from . import master_run as goal_service
    with SessionLocal() as db:
        if db.get(Project, project_id) is None:
            raise HTTPException(status_code=404, detail="项目不存在。")
        runs = list(db.scalars(
            select(MasterRun).where(MasterRun.project_id == project_id)
            .order_by(MasterRun.updated_at.desc(), MasterRun.id.desc()).limit(limit)
        ))
        result = []
        for run in runs:
            tasks = goal_service.list_run_tasks(run.id, run.conversation_id, project_id)
            derived = goal_service.reported_run_status(run, tasks)
            if status and status not in {run.status, derived}:
                continue
            result.append({
                "id": run.id,
                "conversation_id": run.conversation_id,
                "project_id": run.project_id,
                "goal": run.goal,
                "status": run.status,
                "derived_status": derived,
                "step_count": run.step_count,
                "max_steps": run.max_steps,
                "deadline_at": run.deadline_at.isoformat() if run.deadline_at else None,
                "created_at": run.created_at.isoformat() if run.created_at else None,
                "updated_at": run.updated_at.isoformat() if run.updated_at else None,
                "finished_at": run.finished_at.isoformat() if run.finished_at else None,
                "task_count": len(tasks),
                "required_task_count": sum(bool(task["required"]) for task in tasks),
                "completed_task_count": sum(
                    bool(task["required"]) and task["status"] == "succeeded"
                    and task.get("verification_status") in {"passed", "not_required"}
                    for task in tasks
                ),
            })
        return result


@app.get("/projects/{project_id}/master-runs/{run_id}")
def get_project_master_run(project_id: str, run_id: str) -> dict:
    from . import master_run as goal_service
    with SessionLocal() as db:
        if db.get(Project, project_id) is None:
            raise HTTPException(status_code=404, detail="项目不存在。")
        run = db.get(MasterRun, run_id)
        if run is None or run.project_id != project_id:
            raise HTTPException(status_code=404, detail="项目中不存在该目标。")
        tasks = goal_service.list_run_tasks(run.id, run.conversation_id, project_id)
        workflows = list(db.scalars(
            select(Workflow)
            .join(MasterRunWorkflow, MasterRunWorkflow.workflow_id == Workflow.id)
            .where(
                MasterRunWorkflow.master_run_id == run.id,
                Workflow.project_id == project_id,
            ).order_by(Workflow.created_at, Workflow.id)
        ))
        required_tasks = [task for task in tasks if task["required"]]
        return {
            **goal_service._summary(run),
            "derived_status": goal_service.reported_run_status(run, tasks),
            "tasks": tasks,
            "workflows": [{
                "id": workflow.id, "title": workflow.title, "status": workflow.status,
                "counts": _workflow_counts(db, workflow.id),
                "created_at": workflow.created_at,
                "finished_at": workflow.finished_at,
            } for workflow in workflows],
            "evidence_summary": {
                "verified_tasks": sum(task.get("verification_status") in {"passed", "not_required"} for task in required_tasks),
                "unverified_tasks": sum(task.get("verification_status") not in {"passed", "not_required"} for task in required_tasks),
                "pending_approvals": sum(task.get("approval_status") == "pending" for task in required_tasks),
                "rejected_or_revoked_approvals": sum(task.get("approval_status") in {"rejected", "revoked", "expired"} for task in required_tasks),
                "failed_tasks": sum(task.get("status") in {"failed", "blocked"} for task in required_tasks),
            },
        }


@app.get("/conversations/{conversation_id}/master-run")
def get_conversation_master_run(conversation_id: str) -> dict:
    """Return the durable goal and its task evidence for Chat refresh/recovery."""
    from . import master_run as goal_service
    with SessionLocal() as db:
        conversation = db.get(Conversation, conversation_id)
        if conversation is None:
            raise HTTPException(status_code=404, detail="对话不存在。")
        if not conversation.project_id:
            return {"status": "no_active_goal", "derived_status": "no_active_goal", "tasks": []}
        run = db.scalar(select(MasterRun).where(
            MasterRun.conversation_id == conversation.id,
            MasterRun.active_key == conversation.id,
        ))
        if run is None:
            run = db.scalar(select(MasterRun).where(
                MasterRun.conversation_id == conversation.id,
            ).order_by(MasterRun.updated_at.desc(), MasterRun.id.desc()).limit(1))
        if run is None:
            return {"status": "no_active_goal", "derived_status": "no_active_goal", "tasks": []}
        tasks = goal_service.list_run_tasks(run.id, conversation.id, conversation.project_id)
        workflows = goal_service.list_run_workflows(run.id, conversation.id, conversation.project_id)
        return {
            **goal_service.get_run(run.id, conversation.id, conversation.project_id),
            "derived_status": goal_service.reported_run_status(run, tasks),
            "tasks": tasks,
            "workflows": workflows,
            "progress": {
                "required": sum(bool(item["required"]) for item in tasks),
                "completed": sum(
                    bool(item["required"]) and item["status"] == "succeeded"
                    and item.get("verification_status") in {"passed", "not_required"}
                    for item in tasks
                ),
                "running": sum(bool(item["required"]) and item["status"] == "running" for item in tasks),
                "queued": sum(bool(item["required"]) and item["status"] == "queued" for item in tasks),
                "waiting_approval": sum(bool(item["required"]) and item.get("approval_status") == "pending" for item in tasks),
                "blocked": sum(bool(item["required"]) and (
                    item["status"] in {"blocked", "failed"}
                    or item.get("approval_status") in {"rejected", "revoked", "expired", "invalidated"}
                ) for item in tasks),
            },
        }


@app.post("/conversations/{conversation_id}/master-run/cancel")
def cancel_conversation_master_run(conversation_id: str, body: dict | None = None) -> dict:
    from . import master_run as goal_service
    with SessionLocal() as db:
        conversation = db.get(Conversation, conversation_id)
        if conversation is None:
            raise HTTPException(status_code=404, detail="对话不存在。")
        if not conversation.project_id:
            raise HTTPException(status_code=404, detail="当前对话没有绑定项目目标。")
        run = db.scalar(select(MasterRun).where(
            MasterRun.conversation_id == conversation.id,
            MasterRun.active_key == conversation.id,
        ))
        if run is None:
            raise HTTPException(status_code=404, detail="当前对话没有活动目标。")
        reason = (body or {}).get("reason")
        if reason is not None and (not isinstance(reason, str) or len(reason) > 2000):
            raise HTTPException(status_code=422, detail="reason 必须是长度不超过 2000 个字符的字符串。")
        return goal_service.cancel_run(
            run.id, conversation.id, conversation.project_id, reason=reason,
        )


@app.patch("/conversations/{conversation_id}")
def update_conversation(conversation_id: str, body: ConversationUpdate) -> dict:
    changes = body.model_dump(exclude_unset=True)
    with SessionLocal() as db:
        conversation = db.get(Conversation, conversation_id)
        if conversation is None:
            raise HTTPException(status_code=404, detail="对话不存在。")
        if changes.get("title") is not None:
            if not changes["title"].strip():
                raise HTTPException(status_code=422, detail="对话标题不能为空。")
            conversation.title = changes["title"].strip()
        if changes.get("status") is not None:
            conversation.status = changes["status"]
            conversation.archived_at = utcnow() if conversation.status == "archived" else None
        conversation.updated_at = utcnow()
        db.commit()
        db.refresh(conversation)
        return _conversation_payload(db, conversation)


@app.get("/conversations/{conversation_id}/messages", response_model=list[ConversationMessageRead])
def list_conversation_messages(
    conversation_id: str,
    after_id: int = Query(default=0, ge=0),
    before_id: int = Query(default=0, ge=0),
    latest: bool = Query(default=False),
    limit: int = Query(default=100, ge=1, le=500),
) -> list[ConversationMessage]:
    with SessionLocal() as db:
        if db.get(Conversation, conversation_id) is None:
            raise HTTPException(status_code=404, detail="对话不存在。")
        if after_id and before_id:
            raise HTTPException(status_code=422, detail="after_id 和 before_id 不能同时使用。")
        query = select(ConversationMessage).where(
            ConversationMessage.conversation_id == conversation_id,
        )
        if after_id:
            query = query.where(ConversationMessage.id > after_id)
            return list(db.scalars(
                query.order_by(ConversationMessage.id).limit(limit)
            ))
        if before_id:
            query = query.where(ConversationMessage.id < before_id)
        if latest or before_id:
            rows = list(db.scalars(
                query.order_by(ConversationMessage.id.desc()).limit(limit)
            ))
            return list(reversed(rows))
        return list(db.scalars(
            query.order_by(ConversationMessage.id).limit(limit)
        ))


@app.post("/conversations/{conversation_id}/messages", status_code=202)
def create_conversation_message(conversation_id: str, body: ConversationMessageCreate) -> dict:
    content = body.content.strip()
    if not content:
        raise HTTPException(status_code=422, detail="消息内容不能为空。")
    with SessionLocal() as db:
        conversation = db.get(Conversation, conversation_id)
        if conversation is None:
            raise HTTPException(status_code=404, detail="对话不存在。")
        if body.client_message_id:
            existing = db.scalar(select(ConversationMessage).where(
                ConversationMessage.conversation_id == conversation_id,
                ConversationMessage.client_message_id == body.client_message_id,
            ))
            if existing is not None:
                turn = db.scalar(select(AgentTurn).where(AgentTurn.user_message_id == existing.id))
                return {
                    "message": ConversationMessageRead.model_validate(existing).model_dump(),
                    "turn": AgentTurnRead.model_validate(turn).model_dump() if turn else None,
                    "duplicate": True,
                }

        if conversation.status != "active":
            raise HTTPException(status_code=409, detail="已归档的对话不能接收新消息。")

        message = ConversationMessage(
            conversation_id=conversation_id, role="user", content=content,
            client_message_id=body.client_message_id, message_metadata={},
        )
        db.add(message)
        try:
            db.flush()
        except IntegrityError:
            db.rollback()
            existing = db.scalar(select(ConversationMessage).where(
                ConversationMessage.conversation_id == conversation_id,
                ConversationMessage.client_message_id == body.client_message_id,
            ))
            if existing is None:
                raise
            turn = db.scalar(select(AgentTurn).where(AgentTurn.user_message_id == existing.id))
            return {
                "message": ConversationMessageRead.model_validate(existing).model_dump(),
                "turn": AgentTurnRead.model_validate(turn).model_dump() if turn else None,
                "duplicate": True,
            }

        turn = AgentTurn(
            conversation_id=conversation_id, user_message_id=message.id,
            status="queued", adapter="claude-code",
        )
        db.add(turn)
        db.flush()
        db.add(AgentTurnEvent(
            turn_id=turn.id, event_type="turn.queued",
            payload={"conversation_id": conversation_id, "message_id": message.id},
        ))
        if conversation.title in {"New conversation", "新对话"}:
            first_line = content.splitlines()[0].strip()
            conversation.title = first_line[:72] or "New conversation"
        conversation.updated_at = utcnow()
        db.commit()
        db.refresh(message)
        db.refresh(turn)
        return {
            "message": ConversationMessageRead.model_validate(message).model_dump(),
            "turn": AgentTurnRead.model_validate(turn).model_dump(),
            "duplicate": False,
        }


@app.get("/conversations/{conversation_id}/turns", response_model=list[AgentTurnRead])
def list_conversation_turns(
    conversation_id: str,
    latest: bool = Query(default=False),
    limit: int = Query(default=100, ge=1, le=500),
) -> list[AgentTurn]:
    with SessionLocal() as db:
        if db.get(Conversation, conversation_id) is None:
            raise HTTPException(status_code=404, detail="对话不存在。")
        query = select(AgentTurn).where(AgentTurn.conversation_id == conversation_id)
        if latest:
            rows = list(db.scalars(
                query.order_by(AgentTurn.created_at.desc(), AgentTurn.id.desc()).limit(limit)
            ))
            return list(reversed(rows))
        return list(db.scalars(
            query.order_by(AgentTurn.created_at, AgentTurn.id).limit(limit)
        ))


@app.get("/agent-turns/{turn_id}", response_model=AgentTurnRead)
def get_agent_turn(turn_id: str) -> AgentTurn:
    with SessionLocal() as db:
        turn = db.get(AgentTurn, turn_id)
        if turn is None:
            raise HTTPException(status_code=404, detail="Agent 轮次不存在。")
        return turn


@app.get("/agent-turns/{turn_id}/events", response_model=list[AgentTurnEventRead])
def list_agent_turn_events(
    turn_id: str,
    after_id: int = Query(default=0, ge=0),
    latest: bool = Query(default=False),
    limit: int = Query(default=500, ge=1, le=1000),
) -> list[AgentTurnEvent]:
    with SessionLocal() as db:
        if db.get(AgentTurn, turn_id) is None:
            raise HTTPException(status_code=404, detail="Agent 轮次不存在。")
        query = select(AgentTurnEvent).where(
            AgentTurnEvent.turn_id == turn_id, AgentTurnEvent.id > after_id,
        )
        if latest and after_id == 0:
            rows = list(db.scalars(
                query.order_by(AgentTurnEvent.id.desc()).limit(limit)
            ))
            return list(reversed(rows))
        return list(db.scalars(
            query.order_by(AgentTurnEvent.id).limit(limit)
        ))


@app.post("/tasks", response_model=TaskRead, status_code=201)
def create_task(body: TaskCreate) -> Task:
    if body.permission_mode != "plan" and body.project_id is None:
        raise HTTPException(status_code=422, detail="受控写入任务必须绑定项目，并在本机控制台审批后才能执行")
    workspace = Path(body.workspace_path).expanduser().resolve()
    if not workspace.is_dir():
        raise HTTPException(status_code=422, detail="workspace_path 必须指向已存在的目录。")
    with SessionLocal() as db:
        _validate_project_workspace(db, body.project_id, workspace)
        if body.permission_mode != "plan":
            project = db.get(Project, body.project_id)
            if project is None or Path(project.workspace_path).expanduser().resolve() != workspace:
                raise HTTPException(status_code=422, detail="受控写入任务当前必须使用项目根目录作为工作区")
        task = Task(
            project_id=body.project_id,
            title=body.title.strip(), prompt=body.prompt, workspace_path=str(workspace),
            permission_mode=body.permission_mode, priority=body.priority,
            max_attempts=body.max_attempts,
            acceptance_criteria=body.acceptance_criteria,
            verification_commands=body.verification_commands,
            auto_repair=body.auto_repair,
            max_repair_attempts=body.max_repair_attempts if body.auto_repair else 0,
            verification_status="pending" if body.verification_commands else "not_configured",
        )
        db.add(task)
        db.commit()
        db.refresh(task)
        db.add(TaskEvent(task_id=task.id, event_type="task.queued", payload={
            "status": "queued", "project_id": body.project_id,
        }))
        db.commit()
        db.refresh(task)
        return task


@app.get("/tasks", response_model=list[TaskRead])
def list_tasks(
    limit: int = Query(default=50, ge=1, le=200),
    project_id: str | None = Query(default=None),
) -> list[Task]:
    with SessionLocal() as db:
        query = select(Task).order_by(Task.created_at.desc()).limit(limit)
        if project_id:
            query = query.where(Task.project_id == project_id)
        return list(db.scalars(query))


@app.get("/tasks/{task_id}", response_model=TaskRead)
def get_task(task_id: str) -> Task:
    with SessionLocal() as db:
        task = db.get(Task, task_id)
        if not task:
            raise HTTPException(status_code=404, detail="任务不存在。")
        return task


@app.get("/tasks/{task_id}/events", response_model=list[TaskEventRead])
def get_task_events(
    task_id: str,
    include_thinking_tokens: bool = Query(default=True),
) -> list[TaskEvent | dict]:
    thinking_filter = (
        (TaskEvent.event_type == "claude.system")
        & (TaskEvent.payload["subtype"].as_string() == "thinking_tokens")
    )
    with SessionLocal() as db:
        if not db.get(Task, task_id):
            raise HTTPException(status_code=404, detail="任务不存在。")
        base_query = select(TaskEvent).where(TaskEvent.task_id == task_id)
        if include_thinking_tokens:
            return list(db.scalars(base_query.order_by(TaskEvent.id)))

        # Exclude noisy token updates in SQL rather than loading every raw event.
        visible = list(db.scalars(
            base_query.where(~thinking_filter).order_by(TaskEvent.id)
        ))
        token_query = select(TaskEvent).where(
            TaskEvent.task_id == task_id, thinking_filter
        )
        sample_count = db.scalar(
            select(func.count(TaskEvent.id)).where(
                TaskEvent.task_id == task_id, thinking_filter
            )
        ) or 0
        if sample_count:
            first = db.scalar(token_query.order_by(TaskEvent.id.asc()).limit(1))
            latest = db.scalar(token_query.order_by(TaskEvent.id.desc()).limit(1))
            assert first is not None and latest is not None
            visible.append({
                "id": latest.id,
                "task_id": latest.task_id,
                "occurred_at": latest.occurred_at,
                "event_type": "claude.system.thinking_tokens_summary",
                "payload": {
                    "sample_count": sample_count,
                    "first_seen": first.occurred_at.isoformat(),
                    "last_seen": latest.occurred_at.isoformat(),
                    "latest_estimated_tokens": latest.payload.get("estimated_tokens"),
                },
            })
    visible.sort(key=lambda event: event.id if isinstance(event, TaskEvent) else event["id"])
    return visible



def _diagnose_task(task: Task, events: list[TaskEvent]) -> dict:
    """Build a read-only, evidence-linked diagnosis from persisted task state."""
    event_types = [event.event_type for event in events]
    payloads = [event.payload or {} for event in events]
    terminal_reasons = [p.get("terminal_reason") for p in payloads if p.get("terminal_reason")]
    timed_out = any(
        p.get("timed_out") is True
        or p.get("reason") == "timeout"
        or any(
            result.get("timed_out") is True
            for key in ("commands", "verification")
            for result in p.get(key, [])
            if isinstance(result, dict)
        )
        for p in payloads
    ) or "timeout" in terminal_reasons or any("timeout" in name for name in event_types)
    worker_lost = any(
        name in {
            "worker.orphaned_task_recovered", "worker.lease_expired",
            "executor.lease_lost", "executor.interrupted",
        }
        for name in event_types
    )
    verification_failed = (
        task.verification_status == "failed"
        or "verification_failed" in terminal_reasons
        or any(name == "verification.finished" and p.get("status") == "failed"
               for name, p in zip(event_types, payloads))
    )
    blocked = task.status == "blocked" or bool(task.blocked_reason)
    cancelled = task.status == "cancelled" or any(
        name in {"task.cancelled", "task.cancel_requested", "task.cancellation_requested"} for name in event_types
    )

    if blocked:
        classification, confidence = "dependency_blocked", "high"
    elif worker_lost:
        classification, confidence = "worker_lost", "high"
    elif timed_out:
        classification, confidence = "timeout", "high"
    elif cancelled:
        classification, confidence = "cancelled", "high"
    elif verification_failed:
        classification, confidence = "verification_failed", "high"
    elif task.status == "failed":
        classification, confidence = "execution_failed", "medium"
    else:
        classification, confidence = None, "unknown"

    facts = [
        {"key": "task_status", "value": task.status, "source": "tasks.status"},
        {"key": "attempt_count", "value": task.attempt_count, "source": "tasks.attempt_count"},
        {"key": "max_attempts", "value": task.max_attempts, "source": "tasks.max_attempts"},
        {"key": "verification_status", "value": task.verification_status, "source": "tasks.verification_status"},
        {"key": "exit_code", "value": task.exit_code, "source": "tasks.exit_code"},
    ]
    if task.error_summary:
        facts.append({"key": "error_summary", "value": task.error_summary, "source": "tasks.error_summary"})
    if task.blocked_reason:
        facts.append({"key": "blocked_reason", "value": task.blocked_reason, "source": "tasks.blocked_reason"})

    hypotheses = []
    if classification == "verification_failed":
        evidence = [e.id for e in events if e.event_type == "verification.finished"
                    and (e.payload or {}).get("status") == "failed"]
        hypotheses.append({
            "message": "The agent execution reached verification, but one or more configured checks failed.",
            "evidence_event_ids": evidence,
            "recommendation": "Inspect the verification command result and decide whether the task requirements or implementation need correction.",
        })
    elif classification == "worker_lost":
        evidence = [e.id for e in events if e.event_type in {"worker.orphaned_task_recovered", "worker.lease_expired", "executor.lease_lost", "executor.interrupted"}]
        hypotheses.append({
            "message": "The worker owning this task was considered lost or its lease expired.",
            "evidence_event_ids": evidence,
            "recommendation": "Check worker process and host availability before manually deciding whether to run the task again.",
        })
    elif classification == "timeout":
        evidence = [e.id for e, p in zip(events, payloads)
                    if p.get("timed_out") is True or p.get("reason") == "timeout"
                    or any(
                        result.get("timed_out") is True
                        for key in ("commands", "verification")
                        for result in p.get(key, [])
                        if isinstance(result, dict)
                    )
                    or "timeout" in e.event_type]
        hypotheses.append({
            "message": "A recorded execution or verification step timed out.",
            "evidence_event_ids": evidence,
            "recommendation": "Review the timed-out step and its configured time limit; do not retry until repeating its side effects is safe.",
        })
    elif classification == "execution_failed":
        evidence = [e.id for e in events if e.event_type == "executor.finished"]
        hypotheses.append({
            "message": "The task ended in a failed state. The available structured records do not identify a more specific failure category.",
            "evidence_event_ids": evidence,
            "recommendation": "Inspect the task error summary and relevant attempt artifacts to identify the failing command or agent response.",
        })
    elif classification == "dependency_blocked":
        hypotheses.append({
            "message": "The task was blocked by workflow dependency state.",
            "evidence_event_ids": [e.id for e in events if e.event_type in {"workflow.task_blocked", "task.blocked"}],
            "recommendation": "Inspect the upstream workflow tasks and their terminal states.",
        })
    elif classification == "cancelled":
        hypotheses.append({
            "message": "The task was cancelled or had cancellation requested.",
            "evidence_event_ids": [e.id for e in events if e.event_type in {"task.cancelled", "task.cancel_requested", "task.cancellation_requested"}],
            "recommendation": "Confirm why cancellation was requested before deciding whether to create a new task.",
        })

    phase_names = {
        "task.queued": "queued", "executor.claimed": "claimed",
        "executor.started": "executing", "claude.started": "agent_running",
        "verification.started": "verifying", "verification.finished": "verification_finished",
        "repair.started": "repairing", "executor.finished": "finished",
        "task.cancelled": "cancelled", "worker.orphaned_task_recovered": "worker_recovery",
    }
    replay = [{
        "event_id": event.id,
        "occurred_at": event.occurred_at,
        "event_type": event.event_type,
        "phase": phase_names.get(event.event_type, "event"),
        "payload": event.payload or {},
        "evidence_type": "recorded_event",
    } for event in events]

    return {
        "task": {
            "id": task.id, "title": task.title, "status": task.status,
            "prompt": task.prompt, "workspace_path": task.workspace_path,
            "created_at": task.created_at, "started_at": task.started_at,
            "finished_at": task.finished_at, "exit_code": task.exit_code,
            "error_summary": task.error_summary,
            "verification_status": task.verification_status,
            "verification_commands": task.verification_commands,
            "attempt_count": task.attempt_count, "max_attempts": task.max_attempts,
        },
        "classification": classification,
        "confidence": confidence,
        "facts": facts,
        "hypotheses": hypotheses,
        "replay": replay,
        "event_count": len(events),
        "limitations": [
            "Replay contains persisted structured events only; missing events are not reconstructed.",
            "Diagnostic explanations are evidence-based hypotheses, not proof of root cause.",
            "Raw stdout/stderr contents are intentionally not included.",
        ],
    }


@app.get("/tasks/{task_id}/diagnostics")
def get_task_diagnostics(task_id: str) -> dict:
    """Return a read-only failure analysis and chronological execution replay."""
    with SessionLocal() as db:
        task = db.get(Task, task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="任务不存在。")
        events = list(db.scalars(
            select(TaskEvent).where(TaskEvent.task_id == task_id)
            .order_by(TaskEvent.occurred_at, TaskEvent.id)
        ))
        return _diagnose_task(task, events)


@app.get("/tasks/{task_id}/workspace-changes")
def get_workspace_changes(task_id: str) -> dict:
    with SessionLocal() as db:
        if not db.get(Task, task_id):
            raise HTTPException(status_code=404, detail="任务不存在。")
    report_path = STORAGE / "tasks" / task_id / "workspace_changes.json"
    try:
        return json.loads(report_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"available": False, "reason": "Workspace change report is not available yet."}
    except (OSError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=500, detail=f"无法读取工作区变更报告：{type(exc).__name__}") from exc


@app.get("/tasks/{task_id}/workspace-diff")
def get_workspace_diff(task_id: str, path: str = Query(min_length=1, max_length=1000)) -> dict:
    with SessionLocal() as db:
        task = db.get(Task, task_id)
        if not task:
            raise HTTPException(status_code=404, detail="任务不存在。")
        workspace = Path(task.workspace_path).resolve()

    task_storage_root = STORAGE / "tasks"
    task_storage_dir = task_storage_root / task_id
    report_path = task_storage_dir / "workspace_changes.json"
    if any(item.is_symlink() for item in (task_storage_root, task_storage_dir, report_path)):
        raise HTTPException(status_code=409, detail="任务报告存储路径包含符号链接，已阻止交付审查。")
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise HTTPException(status_code=409, detail="工作区变更报告尚不可用。")
    except (OSError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=500, detail=f"无法读取工作区变更报告：{type(exc).__name__}") from exc
    if not report.get("available"):
        raise HTTPException(status_code=409, detail=report.get("reason", "工作区差异不可用。"))

    rel_path = PurePosixPath(path)
    if rel_path.is_absolute() or ".." in rel_path.parts or not rel_path.parts or "\x00" in path:
        raise HTTPException(status_code=400, detail="path 必须是安全的工作区相对路径。")
    allowed_groups = {
        "changed_during_task": report.get("changed_during_task", []),
        "preexisting_changes": report.get("preexisting_changes", []),
        "final_changes": report.get("final_changes", []),
        "changes_reverted_or_removed": report.get("changes_reverted_or_removed", []),
    }
    if not any(path in values for values in allowed_groups.values()):
        raise HTTPException(status_code=404, detail="该路径未包含在此任务的工作区变更报告中。")

    try:
        root_result = subprocess.run(
            ["git", "-C", str(workspace), "rev-parse", "--show-toplevel"],
            capture_output=True, timeout=10, check=True,
        )
        root = Path(os.fsdecode(root_result.stdout).strip()).resolve()
        lexical_candidate = root / Path(*rel_path.parts)
        if lexical_candidate.is_symlink():
            raise HTTPException(status_code=400, detail="暂不支持查看符号链接的差异。")
        candidate = lexical_candidate.resolve(strict=False)
        if candidate != root and root not in candidate.parents:
            raise HTTPException(status_code=400, detail="该路径解析后位于 Git 工作区之外。")
        tracked_check = subprocess.run(
            ["git", "-C", str(root), "ls-files", "--error-unmatch", "--", path],
            capture_output=True, timeout=10,
        )
        if tracked_check.returncode == 0:
            diff_result = subprocess.run(
                ["git", "-C", str(root), "diff", "--no-ext-diff", "--unified=4", "HEAD", "--", path],
                capture_output=True, timeout=10,
            )
            diff_bytes = diff_result.stdout
        elif candidate.is_file():
            diff_result = subprocess.run(
                ["git", "-C", str(root), "diff", "--no-index", "--no-ext-diff", "--unified=4", "--", os.devnull, str(candidate)],
                capture_output=True, timeout=10,
            )
            # git diff --no-index returns 1 when differences exist.
            if diff_result.returncode not in (0, 1):
                raise RuntimeError("git could not generate the file diff")
            diff_bytes = diff_result.stdout
        else:
            diff_bytes = b""
    except subprocess.TimeoutExpired as exc:
        raise HTTPException(status_code=504, detail="Git diff 执行超时。") from exc
    except subprocess.CalledProcessError as exc:
        raise HTTPException(status_code=422, detail="工作区不是可读取的 Git 仓库。") from exc
    except OSError as exc:
        raise HTTPException(status_code=422, detail="无法执行 Git 来读取差异。") from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    binary = b"\x00" in diff_bytes
    diff_text = "" if binary else diff_bytes.decode("utf-8", errors="replace")
    truncated = len(diff_text) > 200_000
    if truncated:
        diff_text = diff_text[:200_000] + "\n… diff truncated at 200,000 characters …"
    categories = [name for name, values in allowed_groups.items() if path in values]
    return {
        "path": path,
        "categories": categories,
        "diff": diff_text,
        "binary": binary,
        "truncated": truncated,
        "note": "Diff is the current workspace compared with HEAD; it can include edits that existed before the task.",
    }


class DeliveryReviewSelection(BaseModel):
    manifest_hash: str = Field(min_length=64, max_length=64)
    selected_paths: list[str] = Field(max_length=500)


def _delivery_git(root: Path, *args: str) -> bytes:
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
    try:
        result = subprocess.run(
            [_git_bin(), "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-C", str(root), *args],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=10, check=False, shell=False, env=env,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise HTTPException(status_code=422, detail="无法安全读取任务工作区的 Git 状态。") from exc
    if result.returncode:
        raise HTTPException(status_code=409, detail="任务工作区 Git 状态不可验证，请重新检查工作区。")
    return result.stdout


def _delivery_review_context(db, task_id: str):
    task = db.get(Task, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="任务不存在。")
    if task.status != "succeeded" or task.verification_status != "passed":
        raise HTTPException(status_code=409, detail="只有执行成功且验证通过的任务可以进入交付审查。")
    workspace = db.scalar(select(TaskWorkspace).where(TaskWorkspace.task_id == task_id))
    if workspace is None or workspace.status != "ready":
        raise HTTPException(status_code=409, detail="交付审查仅支持已就绪的托管工作区。")
    repository = db.get(Repository, workspace.repository_id)
    if repository is None or repository.status != "active":
        raise HTTPException(status_code=409, detail="关联仓库不可用，无法进行交付审查。")
    if (
        workspace.owner_task_id != task.id
        or workspace.task_id != task.id
        or task.workspace_path != workspace.workspace_path
    ):
        raise HTTPException(status_code=409, detail="任务与托管工作区身份不匹配。")
    try:
        _verify_registered_repository(repository)
        if not _verify_worktree(workspace, repository, require_base_head=False):
            raise RuntimeError("managed worktree identity mismatch")
        root = Path(workspace.workspace_path).resolve(strict=True)
        head = _delivery_git(root, "rev-parse", "--verify", "HEAD").decode("ascii").strip()
    except Exception as exc:
        raise HTTPException(status_code=409, detail="仓库或任务工作区身份校验失败；交付审查已阻止。") from exc
    return task, workspace, repository, root, head


def _delivery_manifest(db, task_id: str) -> tuple[dict, str, str, str, str]:
    task, workspace, repository, root, head = _delivery_review_context(db, task_id)
    report_path = STORAGE / "tasks" / task_id / "workspace_changes.json"
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=409, detail="任务变更报告尚不可用，暂不能生成交付清单。") from exc
    if not isinstance(report, dict) or report.get("available") is not True:
        raise HTTPException(status_code=409, detail="任务变更报告不可用，暂不能生成交付清单。")

    changed = report.get("changed_during_task")
    preexisting = report.get("preexisting_changes")
    if not isinstance(changed, list) or not isinstance(preexisting, list):
        raise HTTPException(status_code=409, detail="任务变更报告格式不完整，暂不能生成交付清单。")
    changed_paths = {item for item in changed if isinstance(item, str)}
    preexisting_paths = {item for item in preexisting if isinstance(item, str)}
    paths = sorted(changed_paths | preexisting_paths)
    if len(paths) > 500:
        raise HTTPException(status_code=409, detail="任务变更文件超过 500 项，首版暂不支持生成交付清单。")
    tracked = {
        os.fsdecode(item) for item in _delivery_git(root, "ls-files", "-z").split(b"\0") if item
    }
    files = []
    for raw in paths:
        rel = PurePosixPath(raw)
        if (
            not raw or rel.is_absolute() or rel.as_posix() != raw
            or any(part in {"", ".", ".."} for part in rel.parts)
            or "\x00" in raw or raw.startswith(":")
        ):
            continue
        candidate = root.joinpath(*rel.parts)
        cursor = root
        unsafe = False
        missing = False
        leaf_info = None
        for index, part in enumerate(rel.parts):
            cursor = cursor / part
            try:
                info = cursor.lstat()
            except FileNotFoundError:
                missing = True
                if index != len(rel.parts) - 1:
                    unsafe = True
                break
            except OSError:
                unsafe = True
                break
            leaf_info = info
            if stat.S_ISLNK(info.st_mode) or (index < len(rel.parts) - 1 and not stat.S_ISDIR(info.st_mode)):
                unsafe = True
                break
        is_tracked = raw in tracked
        exists = not missing and not unsafe
        file_mode = stat.S_IMODE(leaf_info.st_mode) if exists and leaf_info is not None else None
        file_size = leaf_info.st_size if exists and leaf_info is not None else 0
        if unsafe:
            files.append({
                "path": raw, "change_type": "unsupported", "fingerprint": None,
                "selectable": False, "excluded_reason": "路径包含符号链接或不安全的目录组件。",
            })
            continue
        if not is_tracked and not exists:
            continue
        if is_tracked and not exists:
            change_type, payload = "deleted", b"<deleted>"
        elif exists and (not stat.S_ISREG(candidate.lstat().st_mode) or file_size > 1_000_000):
            change_type, payload = "unsupported", b""
        elif not is_tracked and exists:
            change_type = "added"
            try:
                payload = candidate.read_bytes()
            except OSError:
                payload = b""
                change_type = "unsupported"
        else:
            change_type = "modified"
            try:
                payload = candidate.read_bytes()
            except OSError:
                payload = b""
                change_type = "unsupported"
        reason = None
        if raw in preexisting_paths:
            reason = "任务开始前已有修改，默认排除，不纳入本次交付。"
        elif change_type == "unsupported":
            reason = "文件无法安全读取。"
        elif change_type == "unsupported" and file_size > 1_000_000:
            reason = "文件超过 1 MB，首版暂不支持。"
        elif change_type == "unsupported":
            reason = "仅支持普通文件；特殊文件或无法安全读取的文件不可交付。"
        elif exists and (b"\x00" in payload):
            change_type, reason = "unsupported", "二进制文件首版暂不支持。"
        elif exists:
            try:
                payload.decode("utf-8")
            except UnicodeDecodeError:
                change_type, reason = "unsupported", "非 UTF-8 文件首版暂不支持。"
        selectable = reason is None and raw in changed_paths and change_type in {"added", "modified", "deleted"}
        files.append({
            "path": raw,
            "change_type": change_type,
            "fingerprint": hashlib.sha256(payload + b"\\0mode:" + str(file_mode).encode("ascii")).hexdigest(),
            "mode": file_mode,
            "size_bytes": file_size,
            "selectable": selectable,
            "excluded_reason": reason,
        })

    manifest = {
        "task_id": task.id,
        "project_id": task.project_id,
        "task_workspace_id": workspace.id,
        "base_commit": workspace.base_commit,
        "branch": workspace.branch_name,
        "head": head,
        "files": files,
    }
    encoded = json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return manifest, hashlib.sha256(encoded).hexdigest(), workspace.id, workspace.branch_name, head


def _delivery_review_payload(review: DeliveryReview, *, refresh_required: bool = False) -> dict:
    selected = set(review.selected_paths or [])
    files = []
    for item in (review.manifest or {}).get("files", []):
        files.append({**item, "selected": item.get("path") in selected})
    return {
        "exists": True,
        "id": review.id,
        "task_id": review.task_id,
        "status": review.status,
        "manifest_hash": review.manifest_hash,
        "base_commit": review.base_commit,
        "branch": review.expected_branch,
        "head": review.expected_head,
        "files": files,
        "selected_paths": sorted(selected),
        "selected_count": len(selected),
        "refresh_required": refresh_required,
        "updated_at": review.updated_at.isoformat() if review.updated_at else None,
        "git_writes_performed": False,
    }


@app.post("/tasks/{task_id}/delivery-review", status_code=201)
def create_delivery_review(task_id: str) -> dict:
    with SessionLocal() as db:
        task, workspace, repository, root, head = _delivery_review_context(db, task_id)
        manifest, manifest_hash, workspace_id, branch_name, head = _delivery_manifest(db, task_id)
        review = db.scalar(select(DeliveryReview).where(DeliveryReview.task_id == task_id))
        if review is None:
            review = DeliveryReview(
                task_id=task.id, project_id=task.project_id, task_workspace_id=workspace_id,
                status="reviewing", base_commit=workspace.base_commit,
                expected_branch=branch_name, expected_head=head,
                manifest_hash=manifest_hash, manifest=manifest, selected_paths=[],
            )
            db.add(review)
        else:
            review.status = "reviewing"
            review.project_id = task.project_id
            review.task_workspace_id = workspace_id
            review.base_commit = workspace.base_commit
            review.expected_branch = branch_name
            review.expected_head = head
            review.manifest_hash = manifest_hash
            review.manifest = manifest
            review.selected_paths = []
            review.updated_at = utcnow()
        db.commit()
        db.refresh(review)
        return _delivery_review_payload(review)


@app.get("/tasks/{task_id}/delivery-review")
def get_delivery_review(task_id: str) -> dict:
    with SessionLocal() as db:
        task = db.get(Task, task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="任务不存在。")
        review = db.scalar(select(DeliveryReview).where(DeliveryReview.task_id == task_id))
        if review is None:
            return {"exists": False, "task_id": task_id, "git_writes_performed": False}
        manifest, current_hash, workspace_id, branch_name, head = _delivery_manifest(db, task_id)
        stale = (
            current_hash != review.manifest_hash
            or workspace_id != review.task_workspace_id
            or branch_name != review.expected_branch
            or head != review.expected_head
        )
        if stale and review.status != "stale":
            review.status = "stale"
            review.selected_paths = []
            review.updated_at = utcnow()
            db.commit()
            db.refresh(review)
        return _delivery_review_payload(review, refresh_required=stale)


@app.put("/tasks/{task_id}/delivery-review/selection")
def update_delivery_review_selection(task_id: str, body: DeliveryReviewSelection) -> dict:
    if len(set(body.selected_paths)) != len(body.selected_paths):
        raise HTTPException(status_code=422, detail="交付文件列表不能包含重复路径。")
    with SessionLocal() as db:
        review = db.scalar(select(DeliveryReview).where(DeliveryReview.task_id == task_id))
        if review is None:
            raise HTTPException(status_code=404, detail="请先生成交付审查清单。")
        manifest, current_hash, workspace_id, branch_name, head = _delivery_manifest(db, task_id)
        if (
            current_hash != review.manifest_hash
            or workspace_id != review.task_workspace_id
            or branch_name != review.expected_branch
            or head != review.expected_head
        ):
            review.status = "stale"
            review.selected_paths = []
            review.updated_at = utcnow()
            db.commit()
            raise HTTPException(status_code=409, detail="工作区内容或 Git 状态已变化，原选择已失效。请重新生成审查清单。")
        if review.status == "stale" or body.manifest_hash != review.manifest_hash:
            raise HTTPException(status_code=409, detail="审查清单版本已失效，请重新生成。")
        allowed = {
            item["path"] for item in manifest["files"] if item.get("selectable") is True
        }
        if not set(body.selected_paths).issubset(allowed):
            raise HTTPException(status_code=422, detail="只能选择当前清单中可交付的文件。")
        review.selected_paths = sorted(body.selected_paths)
        review.status = "reviewing"
        review.updated_at = utcnow()
        db.commit()
        db.refresh(review)
        return _delivery_review_payload(review)


@app.get("/tasks/{task_id}/artifacts")
def list_task_artifacts(task_id: str) -> dict:
    """List task-owned logs/reports and workspace files changed during execution."""
    with SessionLocal() as db:
        task = db.get(Task, task_id)
        if not task:
            raise HTTPException(status_code=404, detail="任务不存在。")
        workspace = Path(task.workspace_path).resolve()

    task_storage_root = STORAGE / "tasks"
    task_dir = task_storage_root / task_id
    artifacts = []
    storage_path_safe = not task_storage_root.is_symlink() and not task_dir.is_symlink()
    for name, kind in (
        ("stdout.jsonl", "execution_log"),
        ("stderr.log", "error_log"),
        ("workspace_changes.json", "workspace_change_report"),
        ("verification.json", "verification_report"),
    ):
        candidate = task_dir / name
        if not storage_path_safe or candidate.is_symlink() or not candidate.is_file():
            continue
        artifacts.append({
            "name": name,
            "kind": kind,
            "size_bytes": candidate.stat().st_size,
            "download_url": f"/tasks/{task_id}/artifacts/{name}",
        })

    if storage_path_safe and task_dir.is_dir():
        for candidate in sorted(task_dir.iterdir()):
            match = re.fullmatch(r"(stdout|stderr)\.attempt-(\d{3})\.(jsonl|log)", candidate.name)
            repair_match = re.fullmatch(r"repair-(\d{2})\.(stdout\.jsonl|stderr\.log)", candidate.name)
            if candidate.is_symlink() or not candidate.is_file():
                continue
            if match:
                kind = "execution_log" if match.group(1) == "stdout" else "error_log"
                attempt = int(match.group(2))
            elif repair_match:
                kind = "repair_execution_log" if repair_match.group(2).startswith("stdout") else "repair_error_log"
                attempt = int(repair_match.group(1))
            else:
                continue
            artifacts.append({
                "name": candidate.name,
                "kind": kind,
                "attempt": attempt,
                "size_bytes": candidate.stat().st_size,
                "download_url": f"/tasks/{task_id}/artifacts/{candidate.name}",
            })

    report_path = task_dir / "workspace_changes.json"
    workspace_files = []
    report_available = False
    try:
        if not storage_path_safe or report_path.is_symlink():
            raise OSError("task artifact storage path is not safe")
        report = json.loads(report_path.read_text(encoding="utf-8"))
        report_available = bool(report.get("available"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        report = {}

    if report_available:
        try:
            root_result = subprocess.run(
                ["git", "-C", str(workspace), "rev-parse", "--show-toplevel"],
                capture_output=True, timeout=10, check=True,
            )
            root = Path(os.fsdecode(root_result.stdout).strip()).resolve()
            for rel in sorted(set(report.get("changed_during_task", []))):
                rel_path = PurePosixPath(rel)
                if rel_path.is_absolute() or ".." in rel_path.parts or not rel_path.parts or "\x00" in rel:
                    continue
                lexical = root / Path(*rel_path.parts)
                # Refuse symlinks anywhere in the path, not only at the leaf.
                chain = [lexical, *lexical.parents]
                if any(item.is_symlink() for item in chain if item == root or root in item.parents):
                    continue
                try:
                    candidate = lexical.resolve(strict=True)
                except (FileNotFoundError, OSError):
                    continue
                if candidate == root or root not in candidate.parents or not candidate.is_file():
                    continue
                workspace_files.append({
                    "path": rel,
                    "size_bytes": candidate.stat().st_size,
                    "download_url": f"/tasks/{task_id}/workspace-file?path={quote(rel, safe='/')}",
                })
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
            # Artifact logs remain available even if the workspace can no longer be inspected.
            pass

    return {
        "task_id": task_id,
        "artifacts": artifacts,
        "workspace_files": workspace_files,
        "workspace_files_available": report_available,
    }


@app.get("/artifacts")
def list_artifact_inventory(
    limit: int = Query(default=100, ge=1, le=500),
    task_limit: int = Query(default=100, ge=1, le=500),
    before_task_id: str | None = Query(default=None, min_length=1, max_length=36),
    task_id: str | None = None,
    kind: str | None = Query(default=None, min_length=1, max_length=80),
    q: str | None = Query(default=None, max_length=200),
) -> dict:
    """Search a bounded, stable page of the read-only artifact inventory."""
    if task_id and before_task_id:
        raise HTTPException(status_code=400, detail="task_id 和 before_task_id 不能同时使用。")
    with SessionLocal() as db:
        statement = select(Task)
        if task_id:
            statement = statement.where(Task.id == task_id)
        if before_task_id:
            cursor_task = db.get(Task, before_task_id)
            if not cursor_task:
                raise HTTPException(status_code=404, detail="产物分页游标对应的任务不存在。")
            statement = statement.where(
                (Task.created_at < cursor_task.created_at)
                | ((Task.created_at == cursor_task.created_at) & (Task.id < cursor_task.id))
            )
        statement = statement.order_by(Task.created_at.desc(), Task.id.desc()).limit(task_limit + 1)
        page = db.scalars(statement).all()
        has_more_tasks = len(page) > task_limit
        tasks = page[:task_limit]
        if task_id and not tasks:
            raise HTTPException(status_code=404, detail="任务不存在。")

    needle = q.casefold().strip() if q else None
    items = []
    for task in tasks:
        inventory = list_task_artifacts(task.id)
        for artifact in [*inventory["artifacts"], *inventory["workspace_files"]]:
            item_kind = artifact.get("kind", "workspace_file")
            if kind and item_kind != kind:
                continue
            item_name = artifact.get("name") or artifact.get("path") or ""
            searchable = " ".join((item_name, task.title, task.workspace_path, task.id)).casefold()
            if needle and needle not in searchable:
                continue
            items.append({
                **artifact,
                "kind": item_kind,
                "task_id": task.id,
                "task_title": task.title,
                "task_status": task.status,
                "workspace_path": task.workspace_path,
                "task_created_at": task.created_at,
            })
    return {
        "items": items[:limit],
        "count": len(items),
        "scanned_tasks": len(tasks),
        "truncated": len(items) > limit,
        "has_more_tasks": has_more_tasks,
        "next_cursor_task_id": tasks[-1].id if has_more_tasks and tasks and len(items) <= limit else None,
        "read_only": True,
        "note": "Inventory is derived from existing task artifacts and workspace-change reports. It does not move, rename, or delete files.",
    }


@app.get("/tasks/{task_id}/artifacts/{name}")
def download_task_artifact(task_id: str, name: str):
    allowed = {
        "stdout.jsonl": "application/x-ndjson",
        "stderr.log": "text/plain; charset=utf-8",
        "workspace_changes.json": "application/json",
        "verification.json": "application/json",
    }
    if name not in allowed:
        match = re.fullmatch(r"(stdout|stderr)\.attempt-(\d{3})\.(jsonl|log)", name)
        repair_match = re.fullmatch(r"repair-(\d{2})\.(stdout\.jsonl|stderr\.log)", name)
        if match:
            if (match.group(1) == "stdout" and match.group(3) != "jsonl") or (match.group(1) == "stderr" and match.group(3) != "log"):
                raise HTTPException(status_code=404, detail="产物不存在。")
            allowed[name] = "application/x-ndjson" if match.group(1) == "stdout" else "text/plain; charset=utf-8"
        elif repair_match:
            allowed[name] = "application/x-ndjson" if repair_match.group(2).startswith("stdout") else "text/plain; charset=utf-8"
        else:
            raise HTTPException(status_code=404, detail="产物不存在。")
    with SessionLocal() as db:
        if not db.get(Task, task_id):
            raise HTTPException(status_code=404, detail="任务不存在。")
    task_storage_root = STORAGE / "tasks"
    task_dir = task_storage_root / task_id
    candidate = task_dir / name
    if task_storage_root.is_symlink() or task_dir.is_symlink() or candidate.is_symlink() or not candidate.is_file() or task_dir.resolve() not in candidate.resolve().parents:
        raise HTTPException(status_code=404, detail="产物不存在。")
    return FileResponse(candidate, media_type=allowed[name], filename=name)


@app.get("/tasks/{task_id}/workspace-file")
def download_workspace_file(task_id: str, path: str = Query(min_length=1, max_length=1000)):
    with SessionLocal() as db:
        task = db.get(Task, task_id)
        if not task:
            raise HTTPException(status_code=404, detail="任务不存在。")
        workspace = Path(task.workspace_path).resolve()

    rel_path = PurePosixPath(path)
    if rel_path.is_absolute() or ".." in rel_path.parts or not rel_path.parts or "\x00" in path:
        raise HTTPException(status_code=400, detail="path 必须是安全的工作区相对路径。")

    task_storage_root = STORAGE / "tasks"
    task_dir = task_storage_root / task_id
    report_path = task_dir / "workspace_changes.json"
    try:
        if task_storage_root.is_symlink() or task_dir.is_symlink() or report_path.is_symlink():
            raise OSError("task artifact storage path is not safe")
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise HTTPException(status_code=409, detail="工作区变更报告尚不可用。") from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=500, detail="无法读取工作区变更报告。") from exc
    if not report.get("available"):
        raise HTTPException(status_code=409, detail=report.get("reason", "工作区文件下载暂不可用。"))
    if path not in report.get("changed_during_task", []):
        raise HTTPException(status_code=404, detail="该路径在此任务执行期间未发生变更。")

    try:
        root_result = subprocess.run(
            ["git", "-C", str(workspace), "rev-parse", "--show-toplevel"],
            capture_output=True, timeout=10, check=True,
        )
        root = Path(os.fsdecode(root_result.stdout).strip()).resolve()
        lexical = root / Path(*rel_path.parts)
        chain = [lexical, *lexical.parents]
        if any(item.is_symlink() for item in chain if item == root or root in item.parents):
            raise HTTPException(status_code=400, detail="暂不支持下载符号链接。")
        candidate = lexical.resolve(strict=True)
        if candidate == root or root not in candidate.parents or not candidate.is_file():
            raise HTTPException(status_code=404, detail="工作区文件不存在。")
    except subprocess.TimeoutExpired as exc:
        raise HTTPException(status_code=504, detail="Git 工作区查询超时。") from exc
    except subprocess.CalledProcessError as exc:
        raise HTTPException(status_code=422, detail="工作区不是可读取的 Git 仓库。") from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="工作区文件不存在。") from exc
    except OSError as exc:
        raise HTTPException(status_code=422, detail="无法检查工作区文件。") from exc
    return FileResponse(candidate, media_type="application/octet-stream", filename=candidate.name)


@app.post("/tasks/{task_id}/cancel", response_model=TaskRead)
def cancel_task(task_id: str) -> Task:
    with SessionLocal() as db:
        task = db.get(Task, task_id)
        if not task:
            raise HTTPException(status_code=404, detail="任务不存在。")
        if task.status in {"queued", "running"}:
            timestamp = utcnow()
            queued_result = db.execute(
                update(Task)
                .where(Task.id == task_id, Task.status == "queued")
                .values(
                    status="cancelled", cancel_requested=1, finished_at=timestamp,
                    error_summary="Cancelled before task execution",
                )
            )
            if queued_result.rowcount == 1:
                approval = db.scalar(select(ExecutionApproval).where(ExecutionApproval.task_id == task_id))
                if approval is not None and approval.status in {"pending", "approved"}:
                    approval.status = "revoked"
                    approval.decided_at = timestamp
                    approval.decision_source = "task_state"
                    approval.decision_note = "任务在开始执行前已取消。"
                    db.add(TaskEvent(task_id=task_id, event_type="execution.approval_revoked", payload={
                        "approval_id": approval.id, "reason": "task_cancelled_before_start",
                    }))
                db.add(TaskEvent(
                    task_id=task_id, event_type="task.cancelled",
                    payload={
                        "status": "cancelled",
                        "action": "cancel",
                        "reason": "cancelled_before_start",
                        "cancelled_before_start": True,
                        "requested_by": "api_client",
                        "control_surface": "task_api",
                        "note": "The API does not authenticate callers; requested_by identifies the interface, not a verified human identity.",
                    },
                ))
            else:
                running_result = db.execute(
                    update(Task)
                    .where(Task.id == task_id, Task.status == "running", Task.cancel_requested == 0)
                    .values(cancel_requested=1)
                )
                if running_result.rowcount == 1:
                    db.add(TaskEvent(
                        task_id=task_id, event_type="task.cancel_requested",
                        payload={
                            "status": "requested",
                            "action": "cancel",
                            "requested_by": "api_client",
                            "control_surface": "task_api",
                            "note": "The API does not authenticate callers; requested_by identifies the interface, not a verified human identity.",
                        },
                    ))
            db.commit()
            db.refresh(task)
        return task


def _workflow_counts(db, workflow_id: str) -> dict[str, int]:
    rows = db.execute(
        select(Task.status, func.count()).where(Task.workflow_id == workflow_id).group_by(Task.status)
    ).all()
    return {status: count for status, count in rows}


def _workflow_payload(db, workflow: Workflow) -> dict:
    counts = _workflow_counts(db, workflow.id)
    return {
        "id": workflow.id, "project_id": workflow.project_id, "title": workflow.title, "status": workflow.status,
        "created_at": workflow.created_at, "started_at": workflow.started_at,
        "finished_at": workflow.finished_at, "counts": counts,
    }


def _validate_dag(items: list) -> dict[str, list[str]]:
    by_key = {item.key: item for item in items}
    if len(by_key) != len(items):
        raise HTTPException(status_code=422, detail="任务 key 必须唯一。")
    graph = {}
    for item in items:
        if item.key in item.depends_on:
            raise HTTPException(status_code=422, detail=f"任务 {item.key!r} 不能依赖自身。")
        unknown = sorted(set(item.depends_on) - set(by_key))
        if unknown:
            raise HTTPException(status_code=422, detail=f"任务 {item.key!r} 引用了未知依赖项：{unknown}")
        if len(set(item.depends_on)) != len(item.depends_on):
            raise HTTPException(status_code=422, detail=f"任务 {item.key!r} 存在重复依赖项。")
        graph[item.key] = list(item.depends_on)
    visiting, visited = set(), set()
    def visit(key: str) -> None:
        if key in visiting:
            raise HTTPException(status_code=422, detail="工作流依赖关系包含循环。")
        if key in visited:
            return
        visiting.add(key)
        for parent in graph[key]:
            visit(parent)
        visiting.remove(key)
        visited.add(key)
    for key in graph:
        visit(key)
    return graph


@app.post("/workflows", status_code=201)
def create_workflow(body: WorkflowCreate) -> dict:
    if body.project_id is None and any(item.permission_mode != "plan" for item in body.tasks):
        raise HTTPException(status_code=422, detail="受控写入工作流必须绑定项目，并逐项完成本机审批")
    graph = _validate_dag(body.tasks)
    if any(item.project_id not in (None, body.project_id) for item in body.tasks):
        raise HTTPException(status_code=422, detail="工作流任务的 project_id 必须与工作流 project_id 一致。")
    workspaces = {}
    for item in body.tasks:
        workspace = Path(item.workspace_path).expanduser().resolve()
        if not workspace.is_dir():
            raise HTTPException(status_code=422, detail=f"任务 {item.key!r} 的 workspace_path 必须指向已存在的目录。")
        workspaces[item.key] = str(workspace)

    with SessionLocal() as db:
        for item in body.tasks:
            _validate_project_workspace(db, body.project_id, Path(workspaces[item.key]))
            if item.permission_mode != "plan":
                project = db.get(Project, body.project_id) if body.project_id else None
                if project is None or Path(project.workspace_path).expanduser().resolve() != Path(workspaces[item.key]):
                    raise HTTPException(status_code=422, detail="受控写入工作流任务当前必须使用项目根目录作为工作区")
        workflow = Workflow(project_id=body.project_id, title=body.title.strip(), status="queued")
        db.add(workflow)
        db.flush()
        created = {}
        for item in body.tasks:
            task = Task(
                project_id=body.project_id, workflow_id=workflow.id, title=item.title.strip(), prompt=item.prompt,
                workspace_path=workspaces[item.key], permission_mode=item.permission_mode,
                priority=item.priority, max_attempts=item.max_attempts,
                acceptance_criteria=item.acceptance_criteria,
                verification_commands=item.verification_commands,
                auto_repair=item.auto_repair,
                max_repair_attempts=item.max_repair_attempts if item.auto_repair else 0,
                verification_status="pending" if item.verification_commands else "not_configured",
            )
            db.add(task)
            created[item.key] = task
        db.flush()
        for child, parents in graph.items():
            for parent in parents:
                db.add(WorkflowTaskDependency(
                    workflow_id=workflow.id,
                    upstream_task_id=created[parent].id,
                    downstream_task_id=created[child].id,
                ))
        for task in created.values():
            db.add(TaskEvent(task_id=task.id, event_type="task.queued", payload={
                "status": "queued", "workflow_id": workflow.id, "project_id": body.project_id,
            }))
        db.commit()
        db.refresh(workflow)
        return {
            **_workflow_payload(db, workflow),
            "tasks": [{"key": key, "task": {
                "id": task.id, "title": task.title, "status": task.status,
                "workflow_id": task.workflow_id,
            }} for key, task in created.items()],
            "dependencies": [
                {"upstream_task_id": created[parent].id, "downstream_task_id": created[child].id}
                for child, parents in graph.items() for parent in parents
            ],
        }


@app.get("/workflows")
def list_workflows(
    limit: int = Query(default=50, ge=1, le=200),
    project_id: str | None = Query(default=None),
) -> list[dict]:
    with SessionLocal() as db:
        query = select(Workflow).order_by(Workflow.created_at.desc()).limit(limit)
        if project_id:
            query = query.where(Workflow.project_id == project_id)
        workflows = list(db.scalars(query))
        return [_workflow_payload(db, workflow) for workflow in workflows]


@app.get("/workflows/{workflow_id}")
def get_workflow(workflow_id: str) -> dict:
    with SessionLocal() as db:
        workflow = db.get(Workflow, workflow_id)
        if workflow is None:
            raise HTTPException(status_code=404, detail="工作流不存在。")
        tasks = list(db.scalars(select(Task).where(Task.workflow_id == workflow_id).order_by(Task.created_at, Task.id)))
        edges = list(db.scalars(select(WorkflowTaskDependency).where(WorkflowTaskDependency.workflow_id == workflow_id)))
        return {
            **_workflow_payload(db, workflow),
            "tasks": [TaskRead.model_validate(task).model_dump(mode="json") | {
                "workflow_id": task.workflow_id, "blocked_reason": task.blocked_reason,
            } for task in tasks],
            "dependencies": [
                {"upstream_task_id": edge.upstream_task_id, "downstream_task_id": edge.downstream_task_id}
                for edge in edges
            ],
        }


@app.get("/workflows/{workflow_id}/events")
def get_workflow_events(
    workflow_id: str,
    include_thinking_tokens: bool = Query(default=False),
    limit: int = Query(default=200, ge=1, le=1000),
) -> list[dict]:
    """Return one chronological execution stream across every task in a workflow."""
    thinking_filter = (
        (TaskEvent.event_type == "claude.system")
        & (TaskEvent.payload["subtype"].as_string() == "thinking_tokens")
    )
    with SessionLocal() as db:
        if db.get(Workflow, workflow_id) is None:
            raise HTTPException(status_code=404, detail="工作流不存在。")
        query = (
            select(TaskEvent, Task.title)
            .join(Task, Task.id == TaskEvent.task_id)
            .where(Task.workflow_id == workflow_id)
            .order_by(TaskEvent.occurred_at, TaskEvent.id)
        )
        if not include_thinking_tokens:
            query = query.where(~thinking_filter)
        rows = db.execute(query.limit(limit)).all()
        return [
            {
                "id": event.id,
                "task_id": event.task_id,
                "task_title": task_title,
                "occurred_at": event.occurred_at,
                "event_type": event.event_type,
                "payload": event.payload,
            }
            for event, task_title in rows
        ]


@app.post("/workflows/{workflow_id}/cancel")
def cancel_workflow(workflow_id: str) -> dict:
    with SessionLocal() as db:
        workflow = db.get(Workflow, workflow_id)
        if workflow is None:
            raise HTTPException(status_code=404, detail="工作流不存在。")
        if workflow.status in {"succeeded", "failed", "cancelled"}:
            return _workflow_payload(db, workflow)
        timestamp = utcnow()
        # Publish workflow cancellation first. The worker's atomic claim checks this
        # state, so a task cannot be newly claimed after this transaction commits.
        workflow.status = "cancelled"
        workflow.finished_at = timestamp
        tasks = list(db.scalars(select(Task.id).where(
            Task.workflow_id == workflow_id, Task.status.in_(["queued", "running"])
        )))
        for task_id in tasks:
            queued_result = db.execute(
                update(Task)
                .where(Task.id == task_id, Task.status == "queued")
                .values(
                    status="cancelled", cancel_requested=1, finished_at=timestamp,
                    error_summary="Workflow cancelled before task execution",
                )
            )
            if queued_result.rowcount == 1:
                db.add(TaskEvent(task_id=task_id, event_type="task.cancelled", payload={
                    "status": "cancelled",
                    "action": "cancel",
                    "reason": "workflow_cancelled",
                    "cancelled_before_start": True,
                    "workflow_id": workflow_id,
                    "requested_by": "api_client",
                    "control_surface": "workflow_api",
                    "note": "The API does not authenticate callers; requested_by identifies the interface, not a verified human identity.",
                }))
                continue
            running_result = db.execute(
                update(Task)
                .where(Task.id == task_id, Task.status == "running", Task.cancel_requested == 0)
                .values(cancel_requested=1)
            )
            if running_result.rowcount == 1:
                db.add(TaskEvent(task_id=task_id, event_type="task.cancel_requested", payload={
                    "status": "requested",
                    "action": "cancel",
                    "reason": "workflow_cancelled",
                    "workflow_id": workflow_id,
                    "requested_by": "api_client",
                    "control_surface": "workflow_api",
                    "note": "The API does not authenticate callers; requested_by identifies the interface, not a verified human identity.",
                }))
        db.commit()
        db.refresh(workflow)
        return _workflow_payload(db, workflow)


@app.get("/sessions")
def list_agent_sessions(limit: int = Query(default=100, ge=1, le=500)) -> list[dict]:
    """List distinct Claude Code sessions from persisted invocation lifecycle events."""
    with SessionLocal() as db:
        started_events = list(db.scalars(
            select(TaskEvent)
            .where(TaskEvent.event_type == "agent.session.started")
            .order_by(TaskEvent.occurred_at.desc(), TaskEvent.id.desc())
        ))
        sessions = []
        seen: set[str] = set()
        for event in started_events:
            session_id = (event.payload or {}).get("session_id")
            if not session_id or session_id in seen:
                continue
            seen.add(session_id)
            task = db.get(Task, event.task_id)
            if task is None:
                continue
            sessions.append({
                "session_id": session_id,
                "task_id": task.id,
                "task_title": task.title,
                "workflow_id": task.workflow_id,
                "status": task.status,
                "started_at": event.occurred_at,
                "finished_at": task.finished_at,
                "worker_id": (event.payload or {}).get("worker_id") or task.worker_id,
                "attempt": (event.payload or {}).get("attempt"),
                "controls": {
                    "cancel": task.status in {"queued", "running"},
                    "pause": False,
                    "resume": False,
                },
                "limitations": [
                    "Session IDs are indexed from persisted agent.session.started events, including prior task attempts.",
                    "Pause and resume are unavailable for this CLI adapter.",
                ],
            })
            if len(sessions) >= limit:
                break
        return sessions


@app.get("/sessions/{session_id}")
def get_agent_session(session_id: str) -> dict:
    """Return one invocation's events separately from task-scoped control audit."""
    with SessionLocal() as db:
        started = list(db.scalars(
            select(TaskEvent).where(TaskEvent.event_type == "agent.session.started")
            .order_by(TaskEvent.occurred_at, TaskEvent.id)
        ))
        matching = [
            event for event in started
            if (event.payload or {}).get("session_id") == session_id
        ]
        if not matching:
            raise HTTPException(status_code=404, detail="会话不存在。")
        task_ids = {event.task_id for event in matching}
        if len(task_ids) != 1:
            raise HTTPException(status_code=409, detail="该 session ID 关联了多个任务。")
        task = db.get(Task, next(iter(task_ids)))
        if task is None:
            raise HTTPException(status_code=404, detail="会话不存在。")

        events = list(db.scalars(
            select(TaskEvent).where(TaskEvent.task_id == task.id)
            .order_by(TaskEvent.occurred_at, TaskEvent.id)
        ))
        session_events = []
        task_events = []
        for event in events:
            payload = event.payload if isinstance(event.payload, dict) else {}
            item = {
                "id": event.id,
                "occurred_at": event.occurred_at,
                "event_type": event.event_type,
                "scope": "session",
                "payload": payload,
            }
            if (
                event.event_type.startswith("agent.session.")
                or event.event_type.startswith("claude.")
            ) and payload.get("session_id") == session_id:
                session_events.append(item)
            elif event.event_type in {"task.cancel_requested", "task.cancelled"}:
                task_events.append({**item, "scope": "task"})
            elif (
                event.event_type == "agent.control.acknowledged"
                and payload.get("session_id") == session_id
            ):
                session_events.append(item)

        started_payload = matching[0].payload or {}
        return {
            "session_id": session_id,
            "task_id": task.id,
            "task_title": task.title,
            "workflow_id": task.workflow_id,
            "status": task.status,
            "started_at": matching[0].occurred_at,
            "finished_at": task.finished_at,
            "worker_id": started_payload.get("worker_id") or task.worker_id,
            "attempt": started_payload.get("attempt"),
            "controls": {
                "cancel": task.status in {"queued", "running"},
                "pause": False,
                "resume": False,
            },
            "events": session_events,
            "task_events": task_events,
            "limitations": [
                "Pause/resume are not supported; no signal-based suspension is exposed as a resumable session.",
                "Task-scoped cancellation audit is returned separately and is not attributed to a specific invocation.",
                "The API has no authentication, so control audit records identify the API surface, not a verified human operator.",
            ],
        }


@app.post("/agent-turns/{turn_id}/cancel", response_model=AgentTurnRead)
def cancel_agent_turn(turn_id: str) -> AgentTurn:
    """Cancel a queued turn immediately or request process termination for a running turn."""
    with SessionLocal() as db:
        turn = db.get(AgentTurn, turn_id)
        if turn is None:
            raise HTTPException(status_code=404, detail="Agent 轮次不存在。")
        if turn.status == "queued":
            cancelled_at = utcnow()
            turn.status = "cancelled"
            turn.cancel_requested = True
            turn.finished_at = cancelled_at
            turn.updated_at = cancelled_at
            turn.error_summary = "Cancelled before execution"
            db.add(AgentTurnEvent(
                turn_id=turn.id, event_type="turn.cancelled",
                payload={"reason": "cancelled_while_queued"},
            ))
        elif turn.status == "running" and not turn.cancel_requested:
            turn.cancel_requested = True
            turn.updated_at = utcnow()
            db.add(AgentTurnEvent(
                turn_id=turn.id, event_type="turn.cancel_requested",
                payload={"requested_at": turn.updated_at.isoformat()},
            ))
        db.commit()
        db.refresh(turn)
        return turn
