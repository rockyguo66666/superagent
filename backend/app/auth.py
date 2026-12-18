"""Session-cookie and bearer-token authentication for the superagent app.

All ``/api/*`` routes are protected by the middleware in :mod:`app.main`.
Two credentials are accepted: an ``Authorization: Bearer <token>`` header and
the ``sa_session`` HttpOnly cookie set by ``GET /`` and ``GET /session``.
"""

from __future__ import annotations

import secrets
from enum import Enum

from fastapi import Request, Response

from .config import Settings

SESSION_COOKIE = "sa_session"
SESSION_MAX_AGE = 2592000  # 30 days
MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


class AuthKind(str, Enum):
    COOKIE = "cookie"
    BEARER = "bearer"


def is_valid_token(settings: Settings, token: str) -> bool:
    """Return True when *token* matches the configured API token."""
    expected = settings.api_token
    if not expected or not token:
        return False
    return secrets.compare_digest(expected, token)


def _bearer_token(request: Request) -> str | None:
    header = request.headers.get("authorization")
    if not header:
        return None
    scheme, _, value = header.partition(" ")
    if scheme.lower() != "bearer":
        return None
    return value.strip() or None


def authenticate(request: Request, settings: Settings) -> AuthKind | None:
    """Return how the request authenticated, or None when it did not.

    The Bearer header is checked first, then the session cookie.
    """
    token = _bearer_token(request)
    if token is not None and is_valid_token(settings, token):
        return AuthKind.BEARER
    cookie = request.cookies.get(SESSION_COOKIE)
    if cookie is not None and is_valid_token(settings, cookie):
        return AuthKind.COOKIE
    return None


def origin_allowed(request: Request, settings: Settings) -> bool:
    """True when the Origin header is exactly this app's own origin."""
    expected = f"http://{settings.host}:{settings.port}"
    origin = request.headers.get("origin")
    return origin is not None and origin == expected


def set_session_cookie(response: Response, token: str) -> None:
    """Attach the HttpOnly, SameSite=Strict session cookie to *response*."""
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=SESSION_MAX_AGE,
        httponly=True,
        samesite="strict",
        path="/",
    )
