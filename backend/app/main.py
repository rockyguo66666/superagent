"""FastAPI application factory for the superagent app."""

from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import os
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import IO, Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .a2a_client import A2AClient
from .artifacts import artifact_path, get_artifact
from .auth import (
    MUTATING_METHODS,
    SESSION_COOKIE,
    AuthKind,
    authenticate,
    origin_allowed,
    set_session_cookie,
)
from .config import Settings, load_settings
from .db import connect, init_db
from .pool import ShardPool, open_bound
from .events import EventBus, sse_stream
from .models import (
    ExecutorCreate,
    PermissionDecision,
    PositionAgentUpdate,
    PositionMessageCreate,
    ProjectMandate,
    SubtaskCreate,
    TaskCreate,
)
from .org import (
    AgentNotFound,
    discover_agent,
    health_loop,
    list_assignable_agents,
    list_org,
    list_position_agents,
    seed_org,
)
from .permissions import (
    PermissionConflict,
    PermissionNotFound,
    decide_permission,
    list_permissions,
    permissions_loop,
    recover_permissions,
)
from .positions import (
    FixedPosition,
    InvalidPositionAgent,
    LeadRequired,
    PositionBusy,
    PositionNotFound,
    PositionValidationError,
    UnknownLead,
    create_position_message,
    get_position_chat,
    list_position_tree,
    list_positions,
    recover_positions,
    seed_positions,
    set_position_agent,
    shutdown_position_turns,
    start_position_turn,
)
from .projects import (
    ProjectConflict,
    ProjectNotFound,
    ProjectValidationError,
    cancel_project,
    create_executor,
    list_projects,
    pause_project,
    restart_project,
    resume_project,
    seed_projects,
    set_project_mandate,
)
from .tasks import (
    IN_FLIGHT_STATES,
    InvalidAssignee,
    InvalidParent,
    InvalidTransition,
    PlanNotFound,
    TaskNotFound,
    TaskValidationError,
    UnauthorizedDispatch,
    abandon_task,
    add_followup,
    adopt_task,
    cancel_remote,
    create_plan_subtasks,
    create_subtask,
    create_task,
    dispatcher_loop,
    get_task_detail,
    list_tasks,
    pause_task,
    recover_on_startup,
    request_cancel,
    resume_task,
    shutdown_in_flight,
)

VERSION = "0.1.0"

# States reported by ``GET /api/system`` even when their count is zero.
SYSTEM_TASK_STATES = (
    "queued",
    "working",
    "input_required",
    "paused",
    "canceling",
    "completed",
    "failed",
    "canceled",
)
ACTIVE_TASK_STATES = ("queued", "working", "input_required", "canceling")

logger = logging.getLogger("superagent")


class FollowupBody(BaseModel):
    """Body of ``POST /api/tasks/{id}/messages``."""

    text: str = Field(min_length=1)


class JsonLineFormatter(logging.Formatter):
    """Render log records as one JSON object per line."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def _configure_logging() -> None:
    if any(getattr(handler, "_superagent_json", False) for handler in logger.handlers):
        return
    handler = logging.StreamHandler()
    handler.setFormatter(JsonLineFormatter())
    handler._superagent_json = True  # type: ignore[attr-defined]
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False


def _ensure_state(app: FastAPI) -> None:
    """Load settings, open the database, and seed the org once."""
    if getattr(app.state, "conn", None) is not None:
        return
    settings: Settings | None = getattr(app.state, "settings", None)
    if settings is None:
        settings = load_settings()
    app.state.settings = settings
    # With task shards on, task rows live per project; the pool owns those
    # connections and attaches itself to the main one.  Off (the default,
    # and what pre-v9 records hold) keeps everything in this file.
    conn = open_bound(settings.db_path) if settings.task_shards else connect(
        settings.db_path
    )
    init_db(conn)
    app.state.conn = conn
    pool: ShardPool | None = None
    if settings.task_shards:
        pool = ShardPool(conn, settings).bind()
        pool.discover()
        # A database that predates shards still has its task rows in main:
        # move them once, before anything reads through the router.
        moved = pool.migrate_existing()
        if moved:
            logger.info(
                "shards: moved %d task(s) into their project databases",
                len(moved),
            )
        app.state.shard_pool = pool
    seed_org(conn, settings)
    seed_positions(conn, settings)
    seed_projects(conn, settings)


def _configure_frontend(app: FastAPI, settings: Settings) -> None:
    """Serve the built frontend when ``frontend_dist`` contains a build."""
    if getattr(app.state, "frontend_configured", False):
        return
    app.state.frontend_configured = True
    if not (settings.frontend_dist / "index.html").is_file():
        return
    assets_dir = settings.frontend_dist / "assets"
    if assets_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")


def _request_settings(request: Request) -> Settings:
    """Return app settings, initializing state if lifespan has not run."""
    _ensure_state(request.app)
    settings: Settings | None = getattr(request.app.state, "settings", None)
    if settings is None:  # pragma: no cover - _ensure_state always sets it
        raise RuntimeError("application settings are not initialized")
    return settings


def _error_response(status_code: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"error": {"code": code, "message": message}},
    )


def _allowed_hosts(settings: Settings) -> set[str]:
    """Return the accepted ``Host`` header values for this instance.

    Only the loopback authorities the app can legitimately be reached at are
    allowed. IPv6 loopback appears both bracketed (per RFC 3986) and, for
    lenient clients, unbracketed.
    """
    port = settings.port
    allowed = {
        f"{settings.host}:{port}".lower(),
        f"localhost:{port}".lower(),
        f"[::1]:{port}".lower(),
        f"::1:{port}".lower(),
    }
    if settings.host.lower() == "::1":
        allowed.add(f"[{settings.host}]:{port}".lower())
    return allowed


def _host_guard(request: Request) -> JSONResponse | None:
    """Reject requests whose ``Host`` is not a loopback authority.

    This runs before authentication and before ``GET /`` / ``GET /session``
    may set the session cookie, so a DNS-rebinding page that resolves its own
    domain to 127.0.0.1:7801 cannot obtain a token cookie for that origin.
    """
    settings = _request_settings(request)
    host = request.headers.get("host")
    if host is None or host.lower() not in _allowed_hosts(settings):
        return _error_response(400, "invalid_host", "unexpected Host header")
    return None


def _guard(request: Request) -> JSONResponse | None:
    """Return a 401/403 response, or None when the request may proceed."""
    if not request.url.path.startswith("/api/"):
        return None
    settings = _request_settings(request)
    kind = authenticate(request, settings)
    if kind is None:
        return _error_response(401, "unauthorized", "authentication required")
    if (
        kind is AuthKind.COOKIE
        and request.method in MUTATING_METHODS
        and not origin_allowed(request, settings)
    ):
        return _error_response(
            403, "forbidden", "origin not allowed for cookie-authenticated requests"
        )
    return None


def acquire_instance_lock(settings: Settings) -> IO[str]:
    """Take an exclusive, non-blocking lock on ``<data_dir>/app.lock``.

    A second uvicorn against the same data directory gets ``RuntimeError`` so
    it exits instead of racing the first process. The lock is advisory and
    released automatically when the process exits; :func:`release_instance_lock`
    releases it explicitly on graceful shutdown.
    """
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    lock_path = settings.data_dir / "app.lock"
    # The handle intentionally outlives this function: the lock is held for
    # the process lifetime and closed by release_instance_lock.
    handle = open(lock_path, "a+", encoding="utf-8")  # noqa: SIM115
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        raise RuntimeError(
            f"another superagent instance already holds {lock_path}"
        ) from None
    handle.seek(0)
    handle.truncate()
    handle.write(str(os.getpid()))
    handle.flush()
    return handle


def release_instance_lock(handle: IO[str] | None) -> None:
    """Release and close a lock returned by :func:`acquire_instance_lock`."""
    if handle is None:
        return
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings: Settings | None = getattr(app.state, "settings", None)
    if settings is None:
        settings = load_settings()
        app.state.settings = settings
    # Fail fast on a duplicate instance before any background loop starts.
    lock_handle = acquire_instance_lock(settings)
    try:
        _ensure_state(app)
        _configure_frontend(app, settings)
        interrupted_turns = recover_positions(app.state.conn)
        if interrupted_turns:
            logger.info(
                "reconciled %d interrupted position turn(s)",
                interrupted_turns,
            )
        settled_permissions = recover_permissions(app.state.conn)
        if settled_permissions:
            logger.info(
                "settled %d interrupted permission request(s)",
                settled_permissions,
            )
        bus = app.state.bus
        stop_event = asyncio.Event()
        report = await recover_on_startup(
            app.state.conn,
            settings,
            app.state.a2a_client,
            bus,
        )
        if report.count:
            logger.info(
                "reconciled %d in-flight task(s); adopted %d peer task(s)",
                report.count,
                len(report.adopted),
            )
        adopt_tasks = [
            asyncio.create_task(
                adopt_task(
                    app.state.conn,
                    settings,
                    app.state.a2a_client,
                    bus,
                    task_id,
                )
            )
            for task_id in report.adopted
        ]
        health_task = asyncio.create_task(
            health_loop(
                app.state.conn,
                settings,
                app.state.a2a_client,
                stop_event,
                bus=bus,
            )
        )
        dispatcher_task = asyncio.create_task(
            dispatcher_loop(
                app.state.conn,
                settings,
                app.state.a2a_client,
                bus,
                stop_event,
            )
        )
        permission_sweep_task = asyncio.create_task(
            permissions_loop(app.state.conn, settings, bus, stop_event)
        )
        app.state.stop_event = stop_event
        app.state.health_stop = stop_event
        app.state.health_task = health_task
        app.state.dispatcher_task = dispatcher_task
        app.state.permission_sweep_task = permission_sweep_task
        app.state.adopt_tasks = adopt_tasks
        try:
            yield
        finally:
            # Stop the loops before reconciling in-flight work. If
            # shutdown_in_flight ran first, the dispatcher could still start a
            # new paid SendMessage during the peer cancels and then lose its
            # cleanup to CancelledError, leaving an uncancelled peer task.
            stop_event.set()
            dispatcher_task.cancel()
            permission_sweep_task.cancel()
            health_task.cancel()
            for adopt in adopt_tasks:
                adopt.cancel()
            # Wait until no loop can write to the DB or start a new dispatch
            # before the in-flight reconciliation takes over.
            await asyncio.gather(
                dispatcher_task,
                permission_sweep_task,
                health_task,
                *adopt_tasks,
                return_exceptions=True,
            )
            # Now cancel paid peer work and persist interrupted_by_shutdown.
            try:
                cancelled = await shutdown_in_flight(
                    app.state.conn,
                    settings,
                    app.state.a2a_client,
                    bus,
                )
                if cancelled:
                    logger.info(
                        "shutdown: interrupted %d in-flight task(s)",
                        cancelled,
                    )
            except Exception:  # pragma: no cover - defensive shutdown path
                logger.exception("shutdown: in-flight reconciliation failed")
            try:
                await shutdown_position_turns(app.state.conn)
            except Exception:  # pragma: no cover - defensive shutdown path
                logger.exception("shutdown: position turn cleanup failed")
            pool = getattr(app.state, "shard_pool", None)
            if pool is not None:
                pool.close()
                app.state.shard_pool = None
            conn = getattr(app.state, "conn", None)
            if conn is not None:
                conn.close()
                app.state.conn = None
    finally:
        release_instance_lock(lock_handle)


def _is_chattable(settings: Settings, position_id: str) -> bool:
    """Return whether *position_id* is a conversation, not a department heading.

    Unknown ids answer ``True`` so the downstream lookup produces the normal
    404 instead of a misleading ``not_chattable``.
    """
    for agent in settings.agents:
        if agent.id == position_id:
            return agent.chattable
    return True


def _require_chattable(settings: Settings, position_id: str) -> None:
    if not _is_chattable(settings, position_id):
        raise HTTPException(
            status_code=400,
            detail={
                "code": "not_chattable",
                "message": f"{position_id} 是部门标题，不能对话。",
            },
        )


def create_app(settings: Settings | None = None) -> FastAPI:
    _configure_logging()
    app = FastAPI(title="SuperAgent", version=VERSION, lifespan=lifespan)
    app.state.bus = EventBus()
    app.state.started_at = time.time()

    # ASGITransport in tests does not run lifespan, so initialize eagerly when
    # settings are supplied. Lifespan still owns background loops in later tasks.
    if settings is not None:
        app.state.settings = settings
        _ensure_state(app)
    app.state.a2a_client = A2AClient()

    @app.middleware("http")
    async def auth_middleware(request: Request, call_next):
        started = time.perf_counter()
        try:
            response = _host_guard(request)
            if response is None:
                response = _guard(request)
            if response is None:
                response = await call_next(request)
        except Exception:
            elapsed_ms = (time.perf_counter() - started) * 1000
            logger.info(
                "%s %s 500 %.1fms", request.method, request.url.path, elapsed_ms
            )
            raise
        elapsed_ms = (time.perf_counter() - started) * 1000
        # Never log Authorization or Cookie values; only request metadata.
        logger.info(
            "%s %s %d %.1fms",
            request.method,
            request.url.path,
            response.status_code,
            elapsed_ms,
        )
        return response

    @app.exception_handler(HTTPException)
    async def http_exception_handler(
        request: Request, exc: HTTPException
    ) -> JSONResponse:
        if isinstance(exc.detail, dict):
            error = exc.detail
        else:
            error = {"code": "http_error", "message": str(exc.detail)}
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": error},
            headers=exc.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={
                "error": {
                    "code": "validation_error",
                    "message": "request validation failed",
                    "details": jsonable_encoder(exc.errors()),
                }
            },
        )

    @app.get("/")
    async def index(request: Request) -> Response:
        settings = _request_settings(request)
        index_path = settings.frontend_dist / "index.html"
        if index_path.is_file():
            response: Response = FileResponse(index_path)
        else:
            response = HTMLResponse(
                "<!doctype html><html><head><title>SuperAgent</title></head>"
                "<body><h1>SuperAgent</h1></body></html>"
            )
        if SESSION_COOKIE not in request.cookies:
            set_session_cookie(response, settings.api_token)
        return response

    @app.get("/session")
    async def session(request: Request) -> JSONResponse:
        response = JSONResponse({"ok": True})
        set_session_cookie(response, _request_settings(request).api_token)
        return response

    @app.get("/api/org")
    async def get_org() -> dict[str, Any]:
        _ensure_state(app)
        return list_org(app.state.conn)

    @app.get("/api/agents")
    async def get_agents() -> list[dict[str, Any]]:
        _ensure_state(app)
        return list_org(app.state.conn)["nodes"]

    @app.post("/api/agents/{agent_id}/discover")
    async def discover(agent_id: str) -> dict[str, Any]:
        _ensure_state(app)
        try:
            return await discover_agent(
                app.state.conn,
                app.state.settings,
                app.state.a2a_client,
                agent_id,
            )
        except AgentNotFound:
            raise HTTPException(
                status_code=404,
                detail={"code": "not_found", "message": "agent not found"},
            ) from None

    @app.get("/api/positions")
    async def get_positions() -> list[dict[str, Any]]:
        _ensure_state(app)
        settings = app.state.settings
        return [
            position
            for position in list_positions(app.state.conn)
            if _is_chattable(settings, position["id"])
        ]

    @app.get("/api/position-tree")
    async def get_position_tree() -> dict[str, Any]:
        _ensure_state(app)
        return list_position_tree(app.state.conn, app.state.settings)

    @app.get("/api/permissions")
    async def get_permissions(
        status: str | None = None, position_id: str | None = None
    ) -> list[dict[str, Any]]:
        _ensure_state(app)
        return list_permissions(
            app.state.conn, status=status, position_id=position_id
        )

    @app.post("/api/permissions/{permission_id}/decision", status_code=202)
    async def decide_permission_route(
        permission_id: str, payload: PermissionDecision
    ) -> dict[str, Any]:
        _ensure_state(app)
        try:
            return await decide_permission(
                app.state.conn,
                app.state.settings,
                app.state.bus,
                permission_id,
                approve=payload.approve,
                note=payload.note,
                resend=payload.resend,
            )
        except PermissionNotFound:
            raise HTTPException(
                status_code=404,
                detail={"code": "not_found", "message": "permission not found"},
            ) from None
        except (PermissionConflict, PositionBusy) as exc:
            raise HTTPException(
                status_code=409,
                detail={"code": "invalid_state", "message": str(exc)},
            ) from None
        except PositionValidationError as exc:
            # The boss's note rides into the conversation as a message, so it
            # obeys the message limits.  Rejecting it is a 400, not a crash.
            raise HTTPException(
                status_code=400,
                detail={"code": "invalid_note", "message": str(exc)},
            ) from None

    @app.get("/api/position-agents")
    async def get_position_agents() -> list[dict[str, Any]]:
        _ensure_state(app)
        return list_position_agents(app.state.conn)

    @app.get("/api/assignable-agents")
    async def get_assignable_agents() -> list[dict[str, Any]]:
        _ensure_state(app)
        return list_assignable_agents(app.state.conn)

    @app.get("/api/projects")
    async def get_projects() -> list[dict[str, Any]]:
        _ensure_state(app)
        return list_projects(app.state.conn, app.state.settings)

    @app.post("/api/projects/{project_id}/pause")
    async def pause_project_route(project_id: str) -> dict[str, Any]:
        _ensure_state(app)
        try:
            return pause_project(app.state.conn, app.state.bus, project_id)
        except ProjectNotFound:
            raise HTTPException(
                status_code=404,
                detail={"code": "not_found", "message": "project not found"},
            ) from None
        except ProjectConflict as exc:
            raise HTTPException(
                status_code=409,
                detail={"code": "invalid_state", "message": str(exc)},
            ) from None

    @app.post("/api/projects/{project_id}/resume")
    async def resume_project_route(project_id: str) -> dict[str, Any]:
        _ensure_state(app)
        try:
            return resume_project(app.state.conn, app.state.bus, project_id)
        except ProjectNotFound:
            raise HTTPException(
                status_code=404,
                detail={"code": "not_found", "message": "project not found"},
            ) from None
        except ProjectConflict as exc:
            raise HTTPException(
                status_code=409,
                detail={"code": "invalid_state", "message": str(exc)},
            ) from None

    @app.post("/api/projects/{project_id}/restart")
    async def restart_project_route(project_id: str) -> dict[str, Any]:
        _ensure_state(app)
        try:
            return restart_project(app.state.conn, app.state.bus, project_id)
        except ProjectNotFound:
            raise HTTPException(
                status_code=404,
                detail={"code": "not_found", "message": "project not found"},
            ) from None
        except ProjectConflict as exc:
            raise HTTPException(
                status_code=409,
                detail={"code": "invalid_state", "message": str(exc)},
            ) from None

    @app.post("/api/projects/{project_id}/cancel", status_code=202)
    async def cancel_project_route(project_id: str) -> dict[str, Any]:
        _ensure_state(app)
        try:
            return await cancel_project(
                app.state.conn,
                app.state.settings,
                app.state.a2a_client,
                app.state.bus,
                project_id,
            )
        except ProjectNotFound:
            raise HTTPException(
                status_code=404,
                detail={"code": "not_found", "message": "project not found"},
            ) from None
        except ProjectConflict as exc:
            raise HTTPException(
                status_code=409,
                detail={"code": "invalid_state", "message": str(exc)},
            ) from None

    @app.patch("/api/projects/{project_id}/mandate")
    async def set_project_mandate_route(
        project_id: str, payload: ProjectMandate
    ) -> dict[str, Any]:
        _ensure_state(app)
        try:
            return set_project_mandate(
                app.state.conn,
                app.state.bus,
                project_id,
                {
                    "goal": payload.goal,
                    "reason": payload.reason,
                    "kpi": payload.kpi,
                    "acceptance_criteria": payload.acceptance_criteria,
                },
            )
        except ProjectNotFound:
            raise HTTPException(
                status_code=404,
                detail={"code": "not_found", "message": "project not found"},
            ) from None
        except ProjectValidationError as exc:
            raise HTTPException(
                status_code=400,
                detail={"code": exc.code, "message": str(exc)},
            ) from None

    @app.post("/api/projects/{project_id}/executors", status_code=201)
    async def create_executor_route(
        project_id: str, payload: ExecutorCreate
    ) -> dict[str, Any]:
        _ensure_state(app)
        try:
            return create_executor(
                app.state.conn,
                app.state.settings,
                app.state.bus,
                project_id,
                {"name": payload.name, "purpose": payload.purpose},
            )
        except ProjectNotFound:
            raise HTTPException(
                status_code=404,
                detail={"code": "not_found", "message": "project not found"},
            ) from None
        except ProjectValidationError as exc:
            raise HTTPException(
                status_code=400,
                detail={"code": exc.code, "message": str(exc)},
            ) from None

    @app.get("/api/positions/{position_id}")
    async def get_position_chat_route(
        position_id: str, lead_id: str | None = None
    ) -> dict[str, Any]:
        _ensure_state(app)
        _require_chattable(app.state.settings, position_id)
        try:
            return get_position_chat(
                app.state.conn, position_id, lead_id=lead_id
            )
        except PositionNotFound:
            raise HTTPException(
                status_code=404,
                detail={"code": "not_found", "message": "position not found"},
            ) from None
        except UnknownLead as exc:
            raise HTTPException(
                status_code=404,
                detail={"code": "unknown_lead", "message": str(exc)},
            ) from None

    @app.patch("/api/positions/{position_id}/agent")
    async def set_position_agent_route(
        position_id: str, payload: PositionAgentUpdate
    ) -> dict[str, Any]:
        _ensure_state(app)
        _require_chattable(app.state.settings, position_id)
        try:
            return set_position_agent(
                app.state.conn,
                app.state.bus,
                position_id,
                payload.agent_id,
                use_default=payload.use_default,
            )
        except PositionNotFound:
            raise HTTPException(
                status_code=404,
                detail={"code": "not_found", "message": "position not found"},
            ) from None
        except FixedPosition as exc:
            raise HTTPException(
                status_code=400,
                detail={"code": "fixed_position", "message": str(exc)},
            ) from None
        except InvalidPositionAgent as exc:
            raise HTTPException(
                status_code=400,
                detail={"code": "invalid_agent", "message": str(exc)},
            ) from None

    @app.post("/api/positions/{position_id}/messages", status_code=202)
    async def create_position_message_route(
        position_id: str, payload: PositionMessageCreate
    ) -> dict[str, Any]:
        _ensure_state(app)
        _require_chattable(app.state.settings, position_id)
        try:
            message, turn = create_position_message(
                app.state.conn,
                app.state.bus,
                position_id,
                payload.text,
                lead_id=payload.lead_id,
                model=payload.model,
            )
        except PositionNotFound:
            raise HTTPException(
                status_code=404,
                detail={"code": "not_found", "message": "position not found"},
            ) from None
        except UnknownLead as exc:
            raise HTTPException(
                status_code=404,
                detail={"code": "unknown_lead", "message": str(exc)},
            ) from None
        except LeadRequired as exc:
            raise HTTPException(
                status_code=400,
                detail={"code": "lead_required", "message": str(exc)},
            ) from None
        except PositionBusy as exc:
            raise HTTPException(
                status_code=409,
                detail={"code": "busy", "message": str(exc)},
            ) from None
        except PositionValidationError as exc:
            raise HTTPException(
                status_code=400,
                detail={"code": exc.code, "message": str(exc)},
            ) from None
        start_position_turn(
            app.state.conn,
            app.state.settings,
            app.state.bus,
            position_id,
            turn["id"],
            payload.text.strip(),
        )
        return {"message": message, "turn": turn}

    @app.post("/api/tasks", status_code=201)
    async def create_task_route(payload: TaskCreate) -> dict[str, Any]:
        _ensure_state(app)
        try:
            return create_task(
                app.state.conn,
                app.state.bus,
                title=payload.title,
                description=payload.description,
                assignee_id=payload.assignee_id,
                created_by=payload.created_by,
                parent_task_id=payload.parent_task_id,
                network=payload.network,
                budget_credits=payload.budget_credits,
                verify_command=payload.verify_command,
                model=payload.model,
            )
        except InvalidAssignee as exc:
            raise HTTPException(
                status_code=400,
                detail={"code": "invalid_assignee", "message": str(exc)},
            ) from None
        except UnauthorizedDispatch as exc:
            raise HTTPException(
                status_code=400,
                detail={"code": "unauthorized_dispatch", "message": str(exc)},
            ) from None
        except InvalidParent as exc:
            raise HTTPException(
                status_code=400,
                detail={"code": "invalid_parent", "message": str(exc)},
            ) from None
        except TaskValidationError as exc:
            raise HTTPException(
                status_code=400,
                detail={"code": exc.code, "message": str(exc)},
            ) from None

    @app.post("/api/tasks/{parent_id}/subtasks", status_code=201)
    async def create_subtask_route(
        parent_id: str, payload: SubtaskCreate
    ) -> dict[str, Any]:
        _ensure_state(app)
        try:
            return create_subtask(
                app.state.conn,
                app.state.bus,
                parent_id,
                title=payload.title,
                description=payload.description,
                assignee_id=payload.assignee_id,
                network=payload.network,
                budget_credits=payload.budget_credits,
                verify_command=payload.verify_command,
                model=payload.model,
            )
        except TaskNotFound:
            raise HTTPException(
                status_code=404,
                detail={
                    "code": "not_found",
                    "message": "parent task not found",
                },
            ) from None
        except InvalidAssignee as exc:
            raise HTTPException(
                status_code=400,
                detail={"code": "invalid_assignee", "message": str(exc)},
            ) from None
        except UnauthorizedDispatch as exc:
            raise HTTPException(
                status_code=400,
                detail={"code": "unauthorized_dispatch", "message": str(exc)},
            ) from None
        except InvalidParent as exc:
            raise HTTPException(
                status_code=400,
                detail={"code": "invalid_parent", "message": str(exc)},
            ) from None
        except TaskValidationError as exc:
            raise HTTPException(
                status_code=400,
                detail={"code": exc.code, "message": str(exc)},
            ) from None

    @app.post("/api/tasks/{parent_id}/plan-subtasks", status_code=201)
    async def create_plan_subtasks_route(parent_id: str) -> dict[str, Any]:
        _ensure_state(app)
        try:
            return create_plan_subtasks(
                app.state.conn, app.state.bus, parent_id
            )
        except TaskNotFound:
            raise HTTPException(
                status_code=404,
                detail={
                    "code": "not_found",
                    "message": "parent task not found",
                },
            ) from None
        except PlanNotFound:
            raise HTTPException(
                status_code=404,
                detail={
                    "code": "plan_not_found",
                    "message": "no plan.json artifact for this task",
                },
            ) from None
        except TaskValidationError as exc:
            raise HTTPException(
                status_code=400,
                detail={"code": exc.code, "message": str(exc)},
            ) from None
        except UnauthorizedDispatch as exc:
            raise HTTPException(
                status_code=400,
                detail={"code": "unauthorized_dispatch", "message": str(exc)},
            ) from None
        except InvalidParent as exc:
            raise HTTPException(
                status_code=400,
                detail={"code": "invalid_parent", "message": str(exc)},
            ) from None

    @app.get("/api/tasks")
    async def get_tasks(
        state: str | None = None,
        assignee: str | None = None,
        assignee_id: str | None = None,
    ) -> list[dict[str, Any]]:
        _ensure_state(app)
        # ``assignee`` is the spec'd parameter (§11); ``assignee_id`` remains
        # a supported alias for existing frontend callers. When both are
        # supplied, ``assignee`` wins.
        effective_assignee = assignee if assignee is not None else assignee_id
        return list_tasks(
            app.state.conn, state=state, assignee_id=effective_assignee
        )

    @app.get("/api/tasks/{task_id}")
    async def get_task(task_id: str) -> dict[str, Any]:
        _ensure_state(app)
        try:
            return get_task_detail(app.state.conn, task_id)
        except TaskNotFound:
            raise HTTPException(
                status_code=404,
                detail={"code": "not_found", "message": "task not found"},
            ) from None

    @app.get("/api/tasks/{task_id}/artifacts/{artifact_id}")
    async def download_artifact(
        task_id: str, artifact_id: str
    ) -> FileResponse:
        _ensure_state(app)
        artifact = get_artifact(app.state.conn, task_id, artifact_id)
        if artifact is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "not_found", "message": "artifact not found"},
            )
        if not artifact["path"]:
            # URL-only artifacts are external: never fetch them server-side.
            if artifact["url"]:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "external_artifact",
                        "message": "artifact is an external URL",
                    },
                )
            raise HTTPException(
                status_code=404,
                detail={"code": "not_found", "message": "artifact not found"},
            )
        path = artifact_path(
            app.state.conn, app.state.settings, task_id, artifact_id
        )
        if path is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "not_found", "message": "artifact not found"},
            )
        return FileResponse(
            path,
            filename=artifact["name"] or "artifact",
            media_type=artifact["media_type"] or "application/octet-stream",
        )

    @app.post("/api/tasks/{task_id}/messages", status_code=202)
    async def create_followup(
        task_id: str, payload: FollowupBody
    ) -> dict[str, Any]:
        _ensure_state(app)
        try:
            add_followup(
                app.state.conn, app.state.bus, task_id, payload.text
            )
        except TaskNotFound:
            raise HTTPException(
                status_code=404,
                detail={"code": "not_found", "message": "task not found"},
            ) from None
        except InvalidTransition as exc:
            raise HTTPException(
                status_code=409,
                detail={"code": "invalid_state", "message": str(exc)},
            ) from None
        except TaskValidationError as exc:
            raise HTTPException(
                status_code=400,
                detail={"code": exc.code, "message": str(exc)},
            ) from None
        return {"ok": True}

    @app.post("/api/tasks/{task_id}/cancel", status_code=202)
    async def cancel_task_route(task_id: str) -> dict[str, Any]:
        _ensure_state(app)
        try:
            request_cancel(app.state.conn, app.state.bus, task_id)
        except TaskNotFound:
            raise HTTPException(
                status_code=404,
                detail={"code": "not_found", "message": "task not found"},
            ) from None
        except InvalidTransition as exc:
            raise HTTPException(
                status_code=409,
                detail={"code": "invalid_state", "message": str(exc)},
            ) from None
        asyncio.create_task(
            cancel_remote(
                app.state.conn,
                app.state.settings,
                app.state.a2a_client,
                app.state.bus,
                task_id,
            )
        )
        return {"ok": True}

    @app.post("/api/tasks/{task_id}/pause")
    async def pause_task_route(task_id: str) -> dict[str, Any]:
        _ensure_state(app)
        try:
            return pause_task(app.state.conn, app.state.bus, task_id)
        except TaskNotFound:
            raise HTTPException(
                status_code=404,
                detail={"code": "not_found", "message": "task not found"},
            ) from None
        except InvalidTransition as exc:
            raise HTTPException(
                status_code=409,
                detail={"code": "invalid_state", "message": str(exc)},
            ) from None

    @app.post("/api/tasks/{task_id}/resume")
    async def resume_task_route(task_id: str) -> dict[str, Any]:
        _ensure_state(app)
        try:
            return resume_task(app.state.conn, app.state.bus, task_id)
        except TaskNotFound:
            raise HTTPException(
                status_code=404,
                detail={"code": "not_found", "message": "task not found"},
            ) from None
        except InvalidTransition as exc:
            raise HTTPException(
                status_code=409,
                detail={"code": "invalid_state", "message": str(exc)},
            ) from None

    @app.post("/api/tasks/{task_id}/abandon")
    async def abandon_task_route(task_id: str) -> dict[str, Any]:
        _ensure_state(app)
        try:
            return await abandon_task(
                app.state.conn,
                app.state.settings,
                app.state.a2a_client,
                app.state.bus,
                task_id,
            )
        except TaskNotFound:
            raise HTTPException(
                status_code=404,
                detail={"code": "not_found", "message": "task not found"},
            ) from None
        except InvalidTransition as exc:
            raise HTTPException(
                status_code=409,
                detail={"code": "invalid_state", "message": str(exc)},
            ) from None

    @app.get("/api/events")
    async def stream_events(request: Request) -> StreamingResponse:
        _ensure_state(app)
        return StreamingResponse(
            sse_stream(app.state.bus, request),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    @app.get("/api/system")
    async def get_system() -> dict[str, Any]:
        """Operational snapshot: queue, in-flight work, and agent health.

        Read-only and local: no secrets and no peer calls.
        """
        db_ok = False
        task_states = {state: 0 for state in SYSTEM_TASK_STATES}
        queue_depth = 0
        in_flight = 0
        agents: list[dict[str, Any]] = []
        try:
            _ensure_state(app)
            conn = app.state.conn
            db_ok = conn.execute("SELECT 1").fetchone() is not None
            if db_ok:
                # Task rows may live in several files (v9 shards): count each
                # state once the pool is present, from the main file otherwise.
                task_counts = {state: 0 for state in SYSTEM_TASK_STATES}
                pool = getattr(app.state, "shard_pool", None)
                task_dbs = [conn]
                if pool is not None:
                    pool.discover()
                    task_dbs = pool.task_dbs()
                for db in task_dbs:
                    for row in db.execute(
                        "SELECT state, COUNT(*) AS count FROM tasks GROUP BY state"
                    ):
                        task_counts[str(row["state"])] = (
                            task_counts.get(str(row["state"]), 0)
                            + int(row["count"])
                        )
                task_states.update(task_counts)
                queue_depth = task_states.get("queued", 0)
                in_flight = sum(
                    task_states.get(state, 0) for state in IN_FLIGHT_STATES
                )
                # Per-agent counters need the task rows too: tally them across
                # every file instead of a subquery the main connection cannot
                # see the shards from.
                per_agent = {
                    "active": {},
                    "completed": {},
                    "failed": {},
                }
                buckets = {
                    "active": set(ACTIVE_TASK_STATES),
                    "completed": {"completed"},
                    "failed": {"failed"},
                }
                for db in task_dbs:
                    for row in db.execute(
                        "SELECT assignee_id, state, COUNT(*) AS count "
                        "FROM tasks GROUP BY assignee_id, state"
                    ):
                        assignee = str(row["assignee_id"])
                        state = str(row["state"])
                        for bucket, states in buckets.items():
                            if state in states:
                                per_agent[bucket][assignee] = (
                                    per_agent[bucket].get(assignee, 0)
                                    + int(row["count"])
                                )
                agents = [
                    {
                        "id": row["id"],
                        "name": row["name"],
                        "status": row["status"],
                        "last_error": row["last_error"],
                        "failure_count": int(row["failure_count"] or 0),
                        "cooldown_until": row["cooldown_until"],
                        "active_tasks": per_agent["active"].get(row["id"], 0),
                        "completed_tasks": per_agent["completed"].get(
                            row["id"], 0
                        ),
                        "failed_tasks": per_agent["failed"].get(row["id"], 0),
                    }
                    for row in conn.execute(
                        """
                        SELECT a.id, a.name, a.status, a.last_error,
                               a.failure_count, a.cooldown_until
                        FROM agents a
                        ORDER BY a.rowid
                        """
                    )
                ]
        except Exception:  # pragma: no cover - defensive
            logger.exception("system status query failed")
            db_ok = False
        started_at = float(getattr(app.state, "started_at", time.time()))
        return {
            "version": VERSION,
            "uptime_seconds": max(0, int(time.time() - started_at)),
            "db": db_ok,
            "queue_depth": queue_depth,
            "in_flight": in_flight,
            "task_states": task_states,
            "agents": agents,
        }

    @app.get("/api/healthz")
    async def healthz() -> dict[str, Any]:
        db_ok = False
        peers: list[dict[str, Any]] = []
        try:
            _ensure_state(app)
            conn = app.state.conn
            db_ok = conn.execute("SELECT 1").fetchone() is not None
            if db_ok:
                peers = [
                    {"id": row["id"], "status": row["status"]}
                    for row in conn.execute(
                        "SELECT id, status FROM agents ORDER BY rowid"
                    )
                ]
        except Exception:  # pragma: no cover - defensive
            logger.exception("healthz database check failed")
            db_ok = False
        return {
            "status": "ok",
            "version": VERSION,
            "db": db_ok,
            "peers": peers,
        }

    if settings is not None:
        _configure_frontend(app, app.state.settings)

    return app


# ASGI entrypoint for uvicorn/launchd: ``uvicorn app.main:app``.
app = create_app()
