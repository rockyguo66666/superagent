"""A reusable fake A2A 1.0 peer for tests.

The peer runs a real FastAPI app served by ``uvicorn.Server`` in a background
thread, listening on a free loopback port. It records every JSON-RPC request it
receives and can be switched between the A2A task states the client needs to
handle.
"""

from __future__ import annotations

import asyncio
import socket
import threading
import time
import uuid
from typing import Any, Self

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

MODES = (
    "completed",
    "input_required",
    "working",
    "failed",
    "slow",
    "slow_completed",
)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class FakePeer:
    """Startable fake A2A peer used by integration tests."""

    def __init__(
        self,
        mode: str = "completed",
        *,
        queue: list[str] | None = None,
        delay: float = 0.5,
    ) -> None:
        if mode not in MODES:
            raise ValueError(f"unknown fake peer mode: {mode}")
        self.mode = mode
        self.queue = list(queue or [])
        self.delay = delay
        self.requests: list[dict[str, Any]] = []
        self.cancel_response: dict | None = None
        self.get_response: dict | None = None
        self.ready = True
        # Artifacts attached to a non-blocking (``slow``) SendMessage reply.
        self.send_artifacts: list[dict] | None = None
        # Metadata attached to a ``failed`` task (e.g. ``errorCode``).
        self.task_metadata: dict | None = None
        # Text the peer puts in a completed task's artifact (default keeps the
        # existing assertions working).
        self.reply_text: str = "completed"
        # Per-reply artifact texts, consumed in order before ``reply_text``
        # takes over.  Lets one peer answer the chat turn and then the ruling.
        self.reply_texts: list[str] = []
        # Optional status-message text: when set, the completed task carries a
        # ``status.message`` too, which is what a real bridge returns.
        self.status_text: str | None = None

        self._lock = threading.Lock()
        self._requested = threading.Event()
        self._tasks: dict[str, dict] = {}
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None
        self._url: str | None = None
        self.app = self._build_app()

    # -- lifecycle ---------------------------------------------------------

    @property
    def base_url(self) -> str:
        if self._url is None:
            raise RuntimeError("fake peer is not running")
        return self._url

    @property
    def url(self) -> str:
        """Alias for :attr:`base_url` used by integration fixtures."""
        return self.base_url

    def start(self) -> FakePeer:
        if self._thread is not None:
            return self
        port = _free_port()
        self._url = f"http://127.0.0.1:{port}"
        config = uvicorn.Config(
            self.app,
            host="127.0.0.1",
            port=port,
            log_level="warning",
            access_log=False,
            lifespan="off",
        )
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(
            target=self._server.run, name="fake-a2a-peer", daemon=True
        )
        self._thread.start()
        deadline = time.monotonic() + 5.0
        while not self._server.started:
            if not self._thread.is_alive() or time.monotonic() > deadline:
                raise RuntimeError("fake peer failed to start")
            time.sleep(0.01)
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=5.0)
        self._server = None
        self._thread = None

    def __enter__(self) -> Self:
        return self.start()

    def __exit__(self, *exc_info: object) -> None:
        self.stop()

    async def __aenter__(self) -> Self:
        return self.start()

    async def __aexit__(self, *exc_info: object) -> None:
        self.stop()

    def wait_until_requested(self, timeout: float = 5.0) -> bool:
        """Block until the peer recorded at least one request."""
        return self._requested.wait(timeout)

    # -- app ---------------------------------------------------------------

    def _agent_card(self) -> dict:
        return {
            "name": "Fake Peer",
            "description": "Fake A2A 1.0 peer for integration tests",
            "version": "1.0.0",
            "protocolVersion": "1.0",
            "supportedInterfaces": [
                {
                    "url": f"{self.base_url}/rpc",
                    "protocolBinding": "JSONRPC",
                    "protocolVersion": "1.0",
                }
            ],
            "capabilities": {},
            "defaultInputModes": ["text/plain"],
            "defaultOutputModes": ["text/plain"],
            "skills": [],
        }

    def _build_app(self) -> FastAPI:
        app = FastAPI(title="Fake A2A Peer")

        @app.get("/.well-known/agent-card.json")
        async def agent_card() -> dict:
            return self._agent_card()

        @app.get("/readyz")
        async def readyz() -> dict:
            return {
                "agent": "fake",
                "ready": self.ready,
                "checks": {"fake": self.ready},
            }

        @app.post("/rpc")
        async def rpc(request: Request) -> JSONResponse:
            try:
                payload = await request.json()
            except ValueError:
                return JSONResponse(
                    status_code=400,
                    content={
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32700, "message": "parse error"},
                    },
                )
            if not isinstance(payload, dict):
                return JSONResponse(
                    status_code=400,
                    content={
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32600, "message": "invalid request"},
                    },
                )
            self._record(request, payload)
            request_id = payload.get("id")
            method = payload.get("method")
            params = payload.get("params")
            if not isinstance(params, dict):
                params = {}
            try:
                result = await self._dispatch(method, params)
            except LookupError as exc:
                return JSONResponse(
                    content={
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "error": {"code": -32001, "message": str(exc)},
                    }
                )
            if result is None:
                return JSONResponse(
                    content={
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "error": {
                            "code": -32601,
                            "message": f"method not found: {method}",
                        },
                    }
                )
            if isinstance(result, dict) and isinstance(
                result.get("error"), dict
            ):
                # Allow tests to script a JSON-RPC error (e.g. -32002
                # TaskNotCancelable) through ``cancel_response``.
                return JSONResponse(
                    content={
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "error": result["error"],
                    }
                )
            return JSONResponse(
                content={"jsonrpc": "2.0", "id": request_id, "result": result}
            )

        return app

    def _record(self, request: Request, payload: dict) -> None:
        params = payload.get("params")
        message = params.get("message") if isinstance(params, dict) else None
        context_id = (
            message.get("contextId") if isinstance(message, dict) else None
        )
        with self._lock:
            self.requests.append(
                {
                    "method": payload.get("method"),
                    "params": params,
                    "body": payload,
                    "headers": dict(request.headers),
                    "contextId": context_id,
                }
            )
        self._requested.set()

    async def _dispatch(self, method: Any, params: dict) -> dict | None:
        if method == "SendMessage":
            return await self._send_message(params)
        if method == "GetTask":
            return self._get_task(params)
        if method == "CancelTask":
            return self._cancel_task(params)
        return None

    def _next_mode(self) -> str:
        with self._lock:
            if self.queue:
                return self.queue.pop(0)
            return self.mode

    async def _send_message(self, params: dict) -> dict:
        mode = self._next_mode()
        message = params.get("message")
        if not isinstance(message, dict):
            message = {}
        context_id = message.get("contextId")
        task_id = str(uuid.uuid4())
        task: dict[str, Any] = {
            "id": task_id,
            "contextId": context_id,
            "status": {"state": "TASK_STATE_WORKING"},
        }
        with self._lock:
            self._tasks[task_id] = task

        if mode == "slow":
            if self.send_artifacts is not None:
                task["artifacts"] = list(self.send_artifacts)
            return {"task": task}

        if mode == "slow_completed":
            await asyncio.sleep(self.delay)
            state = "TASK_STATE_COMPLETED"
        elif mode == "completed":
            state = "TASK_STATE_COMPLETED"
        elif mode == "input_required":
            state = "TASK_STATE_INPUT_REQUIRED"
        elif mode == "working":
            state = "TASK_STATE_WORKING"
        elif mode == "failed":
            state = "TASK_STATE_FAILED"
        else:  # pragma: no cover - guarded by __init__
            state = "TASK_STATE_FAILED"

        task["status"]["state"] = state
        if mode in ("completed", "slow_completed"):
            with self._lock:
                text = (
                    self.reply_texts.pop(0)
                    if self.reply_texts
                    else self.reply_text
                )
            task["artifacts"] = [
                {
                    "artifactId": str(uuid.uuid4()),
                    "parts": [{"text": text}],
                }
            ]
            if self.status_text is not None:
                task["status"]["message"] = {
                    "role": "ROLE_AGENT",
                    "messageId": str(uuid.uuid4()),
                    "parts": [{"text": self.status_text}],
                }
        elif mode == "input_required":
            task["status"]["message"] = {
                "role": "ROLE_AGENT",
                "messageId": str(uuid.uuid4()),
                "parts": [{"text": "input required"}],
            }
        elif mode == "failed":
            task["status"]["message"] = {
                "role": "ROLE_AGENT",
                "messageId": str(uuid.uuid4()),
                "parts": [{"text": "failed"}],
            }
            if isinstance(self.task_metadata, dict):
                task["metadata"] = dict(self.task_metadata)
        return {"task": task}

    def _get_task(self, params: dict) -> dict:
        if self.get_response is not None:
            return self.get_response
        task = self._lookup(params.get("id"))
        return {"task": task}

    def _cancel_task(self, params: dict) -> dict:
        if self.cancel_response is not None:
            return self.cancel_response
        task = self._lookup(params.get("id"))
        task["status"]["state"] = "TASK_STATE_CANCELED"
        task.pop("artifacts", None)
        return {"task": task}

    def _lookup(self, task_id: Any) -> dict:
        with self._lock:
            task = self._tasks.get(task_id) if isinstance(task_id, str) else None
        if task is None:
            raise LookupError(f"task not found: {task_id}")
        return task
