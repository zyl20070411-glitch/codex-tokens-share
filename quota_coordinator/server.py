import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, Form, Header, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field, field_validator

from quota_coordinator.auth import authenticate_token, require_role
from quota_coordinator.config import Settings
from quota_coordinator.db import connect, init_db
from quota_coordinator.tasks import (
    cancel_task,
    claim_task,
    cleanup_stale_state,
    create_task,
    fail_task,
    finish_task,
    get_task,
    list_tasks,
    start_task,
)
from quota_coordinator.workers import heartbeat_worker, register_worker


PACKAGE_DIR = Path(__file__).parent
templates = Jinja2Templates(directory=str(PACKAGE_DIR / "templates"))

STATUS_LABELS = {
    "pending": "待领取",
    "leased": "已分配",
    "running": "执行中",
    "completed": "已完成",
    "failed": "失败",
    "cancelled": "已取消",
    "online": "在线",
    "busy": "忙碌",
    "offline": "离线",
}
SCOPE_LABELS = {
    "shared": "共享执行端",
    "self_only": "仅使用自己的执行端",
    "assigned": "仅指定执行端用户",
}
ROLE_LABELS = {
    "admin": "管理员",
    "requester": "使用端",
    "worker": "执行端",
    "both": "使用端/执行端",
}
TOKEN_SOURCE_LABELS = {
    "reported": "已上报",
    "estimated": "估算",
    "unknown": "未知",
}
templates.env.filters["status_label"] = lambda value: STATUS_LABELS.get(value, value)
templates.env.filters["scope_label"] = lambda value: SCOPE_LABELS.get(value, value)
templates.env.filters["role_label"] = lambda value: ROLE_LABELS.get(value, value)
templates.env.filters["token_source_label"] = lambda value: TOKEN_SOURCE_LABELS.get(value, value)


class CreateTaskRequest(BaseModel):
    title: str
    prompt: str
    priority: int = 0
    max_attempts: int = Field(default=3, ge=1)
    execution_scope: str = "shared"
    allowed_worker_user_ids: list[int] = Field(default_factory=list)

    @field_validator("title", "prompt")
    @classmethod
    def must_not_be_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be blank")
        return value

    @field_validator("execution_scope")
    @classmethod
    def valid_execution_scope(cls, value: str) -> str:
        if value not in {"self_only", "shared", "assigned"}:
            raise ValueError("invalid execution scope")
        return value


class RegisterWorkerRequest(BaseModel):
    name: str


class HeartbeatRequest(BaseModel):
    worker_id: int


class ClaimTaskRequest(BaseModel):
    worker_id: int
    lease_seconds: int = Field(default=60, ge=1, le=86400)


class WorkerTaskRequest(BaseModel):
    worker_id: int


class FinishTaskRequest(BaseModel):
    worker_id: int
    exit_code: int
    stdout: str = ""
    stderr: str = ""
    input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)
    total_tokens: int | None = Field(default=None, ge=0)
    token_source: str | None = None

    @field_validator("token_source")
    @classmethod
    def valid_token_source(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if value not in {"reported", "estimated", "unknown"}:
            raise ValueError("invalid token source")
        return value


class FailTaskRequest(BaseModel):
    worker_id: int
    error_message: str


def get_db(request: Request) -> Iterator[sqlite3.Connection]:
    conn = connect(request.app.state.database_path)
    try:
        yield conn
    finally:
        conn.close()


DbConn = Annotated[sqlite3.Connection, Depends(get_db)]


def create_app(database_path: str) -> FastAPI:
    app = FastAPI(title="Codex Quota Coordinator")
    app.state.database_path = database_path
    app.mount(
        "/static",
        StaticFiles(directory=str(PACKAGE_DIR / "static")),
        name="static",
    )
    conn = connect(database_path)
    try:
        init_db(conn)
    finally:
        conn.close()

    @app.get("/api/health")
    def health() -> dict[str, bool]:
        return {"ok": True}

    @app.get("/", response_class=HTMLResponse)
    def tasks_page(
        request: Request,
        conn: DbConn,
        token: Annotated[str | None, Query()] = None,
        status: str | None = None,
    ) -> HTMLResponse:
        user = _current_ui_user(conn, token, {"requester"})
        requester_id = None if user["role"] == "admin" else int(user["id"])
        rows = list_tasks(conn, status, requester_id)
        return templates.TemplateResponse(
            request,
            "tasks.html",
            {
                "token": token,
                "user": user,
                "tasks": rows,
                "status": status,
                "statuses": ["pending", "leased", "running", "completed", "failed", "cancelled"],
            },
        )

    @app.get("/tasks/new", response_class=HTMLResponse)
    def new_task_page(
        request: Request,
        conn: DbConn,
        token: Annotated[str | None, Query()] = None,
    ) -> HTMLResponse:
        user = _current_ui_user(conn, token, {"requester"})
        return templates.TemplateResponse(
            request,
            "new_task.html",
            {"token": token, "user": user, "error": None},
        )

    @app.post("/tasks")
    def create_task_page(
        conn: DbConn,
        token: Annotated[str, Form()],
        title: Annotated[str, Form()],
        prompt: Annotated[str, Form()],
        priority: Annotated[int, Form()] = 0,
        max_attempts: Annotated[int, Form()] = 3,
        execution_scope: Annotated[str, Form()] = "shared",
        allowed_worker_user_ids: Annotated[str, Form()] = "",
    ) -> RedirectResponse:
        user = _current_ui_user(conn, token, {"requester"})
        try:
            task_id = create_task(
                conn,
                int(user["id"]),
                title,
                prompt,
                priority,
                max_attempts,
                execution_scope,
                _parse_worker_user_ids(allowed_worker_user_ids),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return RedirectResponse(f"/tasks/{task_id}?token={token}", status_code=303)

    @app.get("/tasks/{task_id}", response_class=HTMLResponse)
    def task_detail_page(
        request: Request,
        task_id: int,
        conn: DbConn,
        token: Annotated[str | None, Query()] = None,
    ) -> HTMLResponse:
        user = _current_ui_user(conn, token, {"requester"})
        task = _visible_task_or_404(conn, task_id, user)
        runs = conn.execute(
            """
            select runs.*, workers.name as worker_name
            from runs
            left join workers on workers.id = runs.worker_id
            where runs.task_id = ?
            order by runs.started_at desc, runs.id desc
            """,
            (task_id,),
        ).fetchall()
        return templates.TemplateResponse(
            request,
            "task_detail.html",
            {"token": token, "user": user, "task": task, "runs": runs},
        )

    @app.post("/tasks/{task_id}/cancel")
    def cancel_task_page(
        task_id: int,
        conn: DbConn,
        token: Annotated[str, Form()],
    ) -> RedirectResponse:
        user = _current_ui_user(conn, token, {"requester"})
        _visible_task_or_404(conn, task_id, user)
        try:
            cancel_task(conn, task_id)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return RedirectResponse(f"/tasks/{task_id}?token={token}", status_code=303)

    @app.post("/tasks/{task_id}/retry")
    def retry_task_page(
        task_id: int,
        conn: DbConn,
        token: Annotated[str, Form()],
    ) -> RedirectResponse:
        user = _current_ui_user(conn, token, {"requester"})
        _visible_task_or_404(conn, task_id, user)
        try:
            _retry_task(conn, task_id)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return RedirectResponse(f"/tasks/{task_id}?token={token}", status_code=303)

    @app.get("/workers", response_class=HTMLResponse)
    def workers_page(
        request: Request,
        conn: DbConn,
        token: Annotated[str | None, Query()] = None,
    ) -> HTMLResponse:
        user = _current_ui_user(conn, token, {"worker"})
        cleanup_stale_state(conn)
        workers = conn.execute(
            """
            select workers.*, users.name as user_name, users.role as user_role
            from workers
            join users on users.id = workers.user_id
            order by workers.last_seen_at desc, workers.id asc
            """
        ).fetchall()
        return templates.TemplateResponse(
            request,
            "workers.html",
            {"token": token, "user": user, "workers": workers},
        )

    @app.post("/api/tasks")
    def create_task_api(
        request: Request,
        payload: CreateTaskRequest,
        conn: DbConn,
        authorization: Annotated[str | None, Header()] = None,
    ) -> dict[str, dict[str, object]]:
        user = _current_user(conn, authorization, {"requester"})
        try:
            task_id = create_task(
                conn,
                int(user["id"]),
                payload.title,
                payload.prompt,
                payload.priority,
                payload.max_attempts,
                payload.execution_scope,
                payload.allowed_worker_user_ids,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"task": _task_json(get_task(conn, task_id))}

    @app.get("/api/tasks")
    def list_tasks_api(
        request: Request,
        conn: DbConn,
        status: str | None = None,
        authorization: Annotated[str | None, Header()] = None,
    ) -> dict[str, list[dict[str, object]]]:
        user = _current_user(conn, authorization, {"requester"})
        requester_id = None if user["role"] == "admin" else int(user["id"])
        rows = list_tasks(conn, status, requester_id)
        return {"tasks": [_task_json(row) for row in rows]}

    @app.get("/api/tasks/{task_id}")
    def get_task_api(
        request: Request,
        task_id: int,
        conn: DbConn,
        authorization: Annotated[str | None, Header()] = None,
    ) -> dict[str, dict[str, object]]:
        user = _current_user(conn, authorization, {"requester"})
        task = _visible_task_or_404(conn, task_id, user)
        return {"task": _task_json(task)}

    @app.post("/api/tasks/{task_id}/cancel")
    def cancel_task_api(
        request: Request,
        task_id: int,
        conn: DbConn,
        authorization: Annotated[str | None, Header()] = None,
    ) -> dict[str, dict[str, object]]:
        user = _current_user(conn, authorization, {"requester"})
        _visible_task_or_404(conn, task_id, user)
        try:
            task = cancel_task(conn, task_id)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"task": _task_json(task)}

    @app.post("/api/tasks/{task_id}/retry")
    def retry_task_api(
        request: Request,
        task_id: int,
        conn: DbConn,
        authorization: Annotated[str | None, Header()] = None,
    ) -> dict[str, dict[str, object]]:
        user = _current_user(conn, authorization, {"requester"})
        _visible_task_or_404(conn, task_id, user)
        try:
            task = _retry_task(conn, task_id)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"task": _task_json(task)}

    @app.post("/api/workers/register")
    def register_worker_api(
        request: Request,
        payload: RegisterWorkerRequest,
        conn: DbConn,
        authorization: Annotated[str | None, Header()] = None,
    ) -> dict[str, int]:
        user = _current_user(conn, authorization, {"worker"}, strict=True)
        worker_id = register_worker(conn, int(user["id"]), payload.name)
        return {"worker_id": worker_id}

    @app.post("/api/workers/heartbeat")
    def heartbeat_worker_api(
        request: Request,
        payload: HeartbeatRequest,
        conn: DbConn,
        authorization: Annotated[str | None, Header()] = None,
    ) -> dict[str, bool]:
        user = _current_user(conn, authorization, {"worker"}, strict=True)
        _worker_for_user_or_404(conn, payload.worker_id, user)
        heartbeat_worker(conn, payload.worker_id)
        return {"ok": True}

    @app.post("/api/workers/claim")
    def claim_task_api(
        request: Request,
        payload: ClaimTaskRequest,
        conn: DbConn,
        authorization: Annotated[str | None, Header()] = None,
    ) -> dict[str, dict[str, object] | None]:
        user = _current_user(conn, authorization, {"worker"}, strict=True)
        _worker_for_user_or_404(conn, payload.worker_id, user)
        try:
            task = claim_task(conn, payload.worker_id, payload.lease_seconds)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"task": _task_json(task) if task else None}

    @app.post("/api/workers/tasks/{task_id}/start")
    def start_task_api(
        request: Request,
        task_id: int,
        payload: WorkerTaskRequest,
        conn: DbConn,
        authorization: Annotated[str | None, Header()] = None,
    ) -> dict[str, int]:
        user = _current_user(conn, authorization, {"worker"}, strict=True)
        _claimed_task_or_404(conn, task_id, payload.worker_id, user)
        try:
            run_id = start_task(conn, task_id, payload.worker_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"run_id": run_id}

    @app.post("/api/workers/tasks/{task_id}/finish")
    def finish_task_api(
        request: Request,
        task_id: int,
        payload: FinishTaskRequest,
        conn: DbConn,
        authorization: Annotated[str | None, Header()] = None,
    ) -> dict[str, bool]:
        user = _current_user(conn, authorization, {"worker"}, strict=True)
        _claimed_task_or_404(conn, task_id, payload.worker_id, user)
        try:
            finish_task(
                conn,
                task_id,
                payload.worker_id,
                payload.exit_code,
                payload.stdout,
                payload.stderr,
                payload.input_tokens,
                payload.output_tokens,
                payload.total_tokens,
                payload.token_source,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True}

    @app.post("/api/workers/tasks/{task_id}/fail")
    def fail_task_api(
        request: Request,
        task_id: int,
        payload: FailTaskRequest,
        conn: DbConn,
        authorization: Annotated[str | None, Header()] = None,
    ) -> dict[str, bool]:
        user = _current_user(conn, authorization, {"worker"}, strict=True)
        _claimed_task_or_404(conn, task_id, payload.worker_id, user)
        try:
            fail_task(conn, task_id, payload.worker_id, payload.error_message)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True}

    return app


def create_default_app() -> FastAPI:
    settings = Settings()
    return create_app(settings.database_path)


def _current_user(
    conn: sqlite3.Connection,
    authorization: str | None,
    allowed_roles: set[str],
    strict: bool = False,
) -> sqlite3.Row:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="缺少 Bearer token")
    token = authorization.removeprefix("Bearer ").strip()
    user = authenticate_token(conn, token)
    if user is None:
        raise HTTPException(status_code=401, detail="无效 Bearer token")
    if strict:
        _require_strict_role(user, allowed_roles)
    else:
        try:
            require_role(user, allowed_roles)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail="权限不足") from exc
    return user


def _current_ui_user(
    conn: sqlite3.Connection,
    token: str | None,
    allowed_roles: set[str],
) -> sqlite3.Row:
    if not token:
        raise HTTPException(status_code=401, detail="缺少 token")
    user = authenticate_token(conn, token)
    if user is None:
        raise HTTPException(status_code=401, detail="无效 token")
    try:
        require_role(user, allowed_roles)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail="权限不足") from exc
    return user


def _require_strict_role(user: sqlite3.Row, allowed: set[str]) -> None:
    role = user["role"]
    if role == "both" and allowed & {"requester", "worker"}:
        return
    if role not in allowed:
        raise HTTPException(status_code=403, detail="权限不足")


def _visible_task_or_404(
    conn: sqlite3.Connection,
    task_id: int,
    user: sqlite3.Row,
) -> sqlite3.Row:
    task = get_task(conn, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="task not found")
    if user["role"] != "admin" and task["requester_id"] != user["id"]:
        raise HTTPException(status_code=404, detail="task not found")
    return task


def _retry_task(conn: sqlite3.Connection, task_id: int) -> sqlite3.Row:
    try:
        conn.execute("begin immediate")
        task = conn.execute("select * from tasks where id = ?", (task_id,)).fetchone()
        if task is None:
            conn.rollback()
            raise ValueError("task not found")
        if task["status"] not in {"failed", "cancelled"}:
            conn.rollback()
            raise ValueError("only failed or cancelled tasks can be retried")
        if task["attempts"] >= task["max_attempts"]:
            conn.rollback()
            raise ValueError("task has reached maximum attempts")

        worker_id = task["assigned_worker_id"]
        if worker_id is not None:
            conn.execute(
                """
                update workers
                set status = case when status = 'busy' then 'online' else status end,
                    current_task_id = null
                where id = ?
                  and current_task_id = ?
                """,
                (worker_id, task_id),
            )

        conn.execute(
            """
            update tasks
            set status = 'pending',
                assigned_worker_id = null,
                lease_expires_at = null,
                updated_at = current_timestamp
            where id = ?
            """,
            (task_id,),
        )
        conn.execute(
            "insert into events (task_id, actor_user_id, type, message) values (?, ?, ?, ?)",
            (task_id, None, "task.retried", "Task queued for retry"),
        )
        conn.commit()
        return get_task(conn, task_id)
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise


def _worker_for_user_or_404(
    conn: sqlite3.Connection,
    worker_id: int,
    user: sqlite3.Row,
) -> sqlite3.Row:
    worker = conn.execute("select * from workers where id = ?", (worker_id,)).fetchone()
    if worker is None:
        raise HTTPException(status_code=404, detail="worker not found")
    if worker["user_id"] != user["id"]:
        raise HTTPException(status_code=404, detail="worker not found")
    return worker


def _claimed_task_or_404(
    conn: sqlite3.Connection,
    task_id: int,
    worker_id: int,
    user: sqlite3.Row,
) -> sqlite3.Row:
    _worker_for_user_or_404(conn, worker_id, user)
    task = get_task(conn, task_id)
    if task is None or task["assigned_worker_id"] != worker_id:
        raise HTTPException(status_code=404, detail="task not found")
    return task


def _task_json(row: sqlite3.Row) -> dict[str, object]:
    token_summary = row.keys() and _token_summary_from_task_row(row)
    return {
        "id": row["id"],
        "title": row["title"],
        "prompt": row["prompt"],
        "status": row["status"],
        "requester_id": row["requester_id"],
        "assigned_worker_id": row["assigned_worker_id"],
        "execution_scope": row["execution_scope"],
        "priority": row["priority"],
        "attempts": row["attempts"],
        "max_attempts": row["max_attempts"],
        "lease_expires_at": row["lease_expires_at"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "total_tokens": token_summary["total_tokens"],
        "token_source": token_summary["token_source"],
    }


def _token_summary_from_task_row(row: sqlite3.Row) -> dict[str, object]:
    keys = set(row.keys())
    if "total_tokens" not in keys:
        return {"total_tokens": None, "token_source": "unknown"}
    return {
        "total_tokens": row["total_tokens"],
        "token_source": row["token_source"] or "unknown",
    }


def _parse_worker_user_ids(value: str) -> list[int]:
    if not value.strip():
        return []
    try:
        return [int(item.strip()) for item in value.split(",") if item.strip()]
    except ValueError as exc:
        raise ValueError("allowed worker user ids must be comma-separated integers") from exc
