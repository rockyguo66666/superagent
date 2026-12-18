"""Minimal A2A 1.0 JSON-RPC client.

The client speaks JSON-RPC over HTTP directly. It intentionally does not use the
``a2a-sdk`` server/transport abstractions.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

import httpx

A2A_VERSION = "1.0"


class A2AError(Exception):
    """Raised when an A2A peer cannot satisfy a request."""

    def __init__(
        self,
        code: str,
        message: str,
        http_status: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status


@dataclass
class A2AResult:
    kind: str
    task_id: str | None
    context_id: str | None
    state: str | None
    text: str
    artifacts: list[dict]
    raw: dict
    # Text from the status message alone.  ``text`` also carries artifact
    # bodies, which for a structured role is raw JSON — the chat bubble wants
    # this one.
    status_text: str = ""


def rpc_url(card: dict | None, endpoint: str) -> str:
    """Resolve the JSON-RPC URL from an agent card, falling back to ``endpoint``."""
    fallback = endpoint.rstrip("/")
    if not card:
        return fallback
    interfaces = card.get("supportedInterfaces")
    if isinstance(interfaces, list):
        for interface in interfaces:
            if not isinstance(interface, dict):
                continue
            if interface.get("protocolBinding") != "JSONRPC":
                continue
            version = interface.get("protocolVersion")
            if version not in (None, "", "1.0"):
                continue
            url = interface.get("url")
            if isinstance(url, str) and url:
                return url
    url = card.get("url")
    if isinstance(url, str) and url:
        return url
    return fallback


def _text_parts(parts: Any) -> list[str]:
    texts: list[str] = []
    if not isinstance(parts, list):
        return texts
    for part in parts:
        if isinstance(part, dict):
            text = part.get("text")
            if isinstance(text, str):
                texts.append(text)
    return texts


def _task_result(task: dict, raw: dict) -> A2AResult:
    status = task.get("status")
    state: str | None = None
    parts: list[str] = []
    status_parts: list[str] = []
    if isinstance(status, dict):
        state_value = status.get("state")
        if isinstance(state_value, str):
            state = state_value
        status_message = status.get("message")
        if isinstance(status_message, dict):
            status_parts.extend(_text_parts(status_message.get("parts")))
            parts.extend(status_parts)
    artifacts_raw = task.get("artifacts")
    artifacts: list[dict] = []
    if isinstance(artifacts_raw, list):
        for artifact in artifacts_raw:
            if isinstance(artifact, dict):
                artifacts.append(artifact)
                parts.extend(_text_parts(artifact.get("parts")))
    return A2AResult(
        kind="task",
        task_id=task.get("id"),
        context_id=task.get("contextId"),
        state=state,
        text="\n".join(text for text in parts if text),
        artifacts=artifacts,
        raw=raw,
        status_text="\n".join(text for text in status_parts if text),
    )


def _message_result(message: dict, raw: dict) -> A2AResult:
    texts = _text_parts(message.get("parts"))
    return A2AResult(
        kind="message",
        task_id=message.get("taskId"),
        context_id=message.get("contextId"),
        state=None,
        text="\n".join(text for text in texts if text),
        artifacts=[],
        raw=raw,
    )


def _parse_result(result: dict, raw: dict) -> A2AResult:
    task = result.get("task")
    if isinstance(task, dict):
        return _task_result(task, raw)
    message = result.get("message")
    if isinstance(message, dict):
        return _message_result(message, raw)
    if isinstance(result.get("status"), dict) and "id" in result:
        # A2A 1.0 GetTask/CancelTask return the bare Task object. Older
        # peers wrap it as {"task": ...}; accept both shapes.
        return _task_result(result, raw)
    raise A2AError("peer_error", "result contains neither task nor message")


def _http_error(status_code: int) -> A2AError:
    if status_code in (401, 403):
        code = "auth_error"
    elif status_code == 404:
        code = "not_found"
    elif status_code == 429:
        code = "rate_limited"
    else:
        code = "peer_error"
    return A2AError(code, f"HTTP {status_code}", status_code)


class A2AClient:
    def __init__(
        self,
        *,
        timeout_seconds: int = 300,
        connect_timeout: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.timeout_seconds = timeout_seconds
        self.connect_timeout = connect_timeout
        self.transport = transport

    def _client(self, timeout: float) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=self.transport,
            timeout=httpx.Timeout(timeout, connect=self.connect_timeout),
        )

    @staticmethod
    def _headers(token: str | None) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "A2A-Version": A2A_VERSION,
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    @staticmethod
    def _rpc_url(endpoint: str, rpc_url: str | None) -> str:
        if rpc_url:
            return rpc_url
        return endpoint.rstrip("/")

    async def discover(self, endpoint: str, timeout: float = 10.0) -> dict:
        """Fetch ``/.well-known/agent-card.json`` from a peer."""
        url = endpoint.rstrip("/") + "/.well-known/agent-card.json"
        try:
            async with self._client(timeout) as client:
                response = await client.get(
                    url, headers={"A2A-Version": A2A_VERSION}
                )
        except httpx.TimeoutException as exc:
            raise A2AError("timeout", str(exc)) from exc
        except httpx.TransportError as exc:
            raise A2AError("offline", str(exc)) from exc
        if response.status_code >= 400:
            raise _http_error(response.status_code)
        try:
            card = response.json()
        except ValueError as exc:
            raise A2AError(
                "peer_error", "invalid JSON response", response.status_code
            ) from exc
        if not isinstance(card, dict):
            raise A2AError(
                "peer_error", "agent card is not an object", response.status_code
            )
        return card

    async def _call(
        self,
        *,
        url: str,
        token: str | None,
        method: str,
        params: dict,
        timeout: float,
    ) -> A2AResult:
        payload = {
            "jsonrpc": "2.0",
            "id": str(uuid.uuid4()),
            "method": method,
            "params": params,
        }
        try:
            async with self._client(timeout) as client:
                response = await client.post(
                    url, headers=self._headers(token), json=payload
                )
        except httpx.TimeoutException as exc:
            raise A2AError("timeout", str(exc)) from exc
        except httpx.TransportError as exc:
            raise A2AError("offline", str(exc)) from exc

        status_code = response.status_code
        if status_code >= 400:
            raise _http_error(status_code)
        try:
            body = response.json()
        except ValueError as exc:
            raise A2AError("peer_error", "invalid JSON response", status_code) from exc
        if not isinstance(body, dict):
            raise A2AError(
                "peer_error", "JSON-RPC response is not an object", status_code
            )
        error = body.get("error")
        if error is not None:
            if isinstance(error, dict):
                message = f"{error.get('code')}:{error.get('message')}"
            else:
                message = f"peer_error:{error}"
            raise A2AError("peer_error", message, status_code)
        result = body.get("result")
        if not isinstance(result, dict):
            raise A2AError("peer_error", "missing result", status_code)
        return _parse_result(result, body)

    async def readiness(
        self, endpoint: str, token: str | None = None, timeout: float = 3.0
    ) -> dict[str, Any] | None:
        """Fetch an executor's optional ``/readyz`` report.

        ``None`` means the peer does not expose readiness (older or
        non-executor peers), so callers should keep their previous status.
        """
        url = endpoint.rstrip("/") + "/readyz"
        headers = {"A2A-Version": A2A_VERSION}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        try:
            async with self._client(timeout) as client:
                response = await client.get(url, headers=headers)
        except httpx.HTTPError as exc:
            return {"ready": False, "error": str(exc)[:200]}
        if response.status_code == 404:
            return None
        try:
            data = response.json()
        except ValueError:
            return {"ready": False, "error": "invalid readiness JSON"}
        if not isinstance(data, dict):
            return {"ready": False, "error": "invalid readiness payload"}
        if response.status_code >= 400:
            data.setdefault("ready", False)
            data.setdefault("error", f"http {response.status_code}")
        return data

    async def send_message(
        self,
        *,
        endpoint: str,
        rpc_url: str | None,
        token: str | None,
        text: str,
        context_id: str,
        task_id: str | None = None,
        message_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        return_immediately: bool = True,
    ) -> A2AResult:
        message: dict[str, Any] = {
            "role": "ROLE_USER",
            "parts": [{"text": text}],
            "messageId": message_id or str(uuid.uuid4()),
            "contextId": context_id,
        }
        if task_id:
            message["taskId"] = task_id
        if metadata is not None:
            message["metadata"] = metadata
        params: dict[str, Any] = {"message": message}
        if return_immediately:
            # A2A 1.0 SendMessage blocks until terminal/interrupted by
            # default. The app dispatches serially and polls GetTask
            # itself, so it opts into the non-blocking form.
            params["configuration"] = {"returnImmediately": True}
        return await self._call(
            url=self._rpc_url(endpoint, rpc_url),
            token=token,
            method="SendMessage",
            params=params,
            timeout=self.timeout_seconds,
        )

    async def get_task(
        self,
        *,
        endpoint: str,
        rpc_url: str | None,
        token: str | None,
        task_id: str,
        timeout: float = 5.0,
    ) -> A2AResult:
        return await self._call(
            url=self._rpc_url(endpoint, rpc_url),
            token=token,
            method="GetTask",
            params={"id": task_id},
            timeout=timeout,
        )

    async def cancel_task(
        self,
        *,
        endpoint: str,
        rpc_url: str | None,
        token: str | None,
        task_id: str,
        timeout: float = 10.0,
    ) -> A2AResult:
        return await self._call(
            url=self._rpc_url(endpoint, rpc_url),
            token=token,
            method="CancelTask",
            params={"id": task_id},
            timeout=timeout,
        )
