"""Artifact storage, listing, and safe on-disk resolution.

Artifacts arrive as A2A artifact objects (``{"artifactId", "parts"}``). Each
supported part becomes one ``artifacts`` row. Text, data, and raw parts are
written below ``settings.artifacts_dir/<task_id>/``; URL parts store only the
URL and are never fetched.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
import sqlite3
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import Settings
from .db import now_iso

MAX_ARTIFACT_BYTES = 25 * 1024 * 1024
MAX_FILENAME_LENGTH = 120
_FALLBACK_NAME = "artifact"
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_UNSAFE_CHARS = re.compile(r'[:*?"<>|]')
_DOT_RUNS = re.compile(r"\.{2,}")

_ARTIFACT_COLUMNS = "id, task_id, name, media_type, path, url, size, created_at"


class ArtifactTooLarge(Exception):
    """Raised when a single artifact exceeds the 25MB storage cap."""


@dataclass(frozen=True)
class _PreparedPart:
    """A validated artifact part ready to be written or recorded."""

    id: str
    name: str
    media_type: str | None
    data: bytes | None
    url: str | None


def sanitize_filename(name: str) -> str:
    """Return a safe basename for an artifact file.

    Directories, ``..`` sequences, separators, control characters, and
    empty/dot-only names cannot escape the per-task artifact directory.
    """
    text = name if isinstance(name, str) else str(name or "")
    base = text.replace("\\", "/").rsplit("/", 1)[-1]
    base = _CONTROL_CHARS.sub("", base)
    base = _UNSAFE_CHARS.sub("_", base).strip()
    base = _DOT_RUNS.sub(".", base).strip(".")
    if not base:
        return _FALLBACK_NAME
    if len(base) > MAX_FILENAME_LENGTH:
        suffix = Path(base).suffix
        if len(suffix) > 20:
            suffix = ""
        stem = base[: len(base) - len(suffix)] if suffix else base
        base = f"{stem[: MAX_FILENAME_LENGTH - len(suffix)]}{suffix}"
    return base or _FALLBACK_NAME


def _part_payload(part: dict[str, Any]) -> tuple[str, Any] | None:
    """Return ``(kind, value)`` for the first non-empty payload in *part*."""
    text = part.get("text")
    if isinstance(text, str) and text:
        return "text", text
    data = part.get("data")
    if data is not None:
        return "data", data
    for key in ("raw", "fileWithBytes"):
        raw = part.get(key)
        if isinstance(raw, (str, bytes)) and raw:
            return "raw", raw
    for key in ("url", "fileWithUri"):
        url = part.get(key)
        if isinstance(url, str) and url:
            return "url", url
    return None


def _artifact_name(artifact: dict[str, Any], part: dict[str, Any]) -> str:
    """Apply name precedence: part filename, artifact name, id, fallback."""
    for candidate in (
        part.get("filename"),
        artifact.get("name"),
        artifact.get("artifactId"),
    ):
        if isinstance(candidate, str) and candidate.strip():
            return sanitize_filename(candidate)
    return _FALLBACK_NAME


def _media_type(
    part: dict[str, Any],
    artifact: dict[str, Any],
    default: str | None,
) -> str | None:
    for candidate in (part.get("mediaType"), artifact.get("mediaType")):
        if isinstance(candidate, str) and candidate:
            return candidate
    return default


def _ensure_suffix(name: str, suffix: str) -> str:
    return name if Path(name).suffix else f"{name}{suffix}"


def _too_large() -> ArtifactTooLarge:
    return ArtifactTooLarge(
        f"artifact exceeds the {MAX_ARTIFACT_BYTES} byte limit"
    )


def _decode_raw(value: str | bytes) -> bytes:
    """Base64-decode a raw part, enforcing the size cap before writing."""
    if isinstance(value, bytes):
        try:
            encoded = value.decode("ascii")
        except UnicodeDecodeError as exc:
            raise ValueError("invalid base64 artifact data") from exc
    elif isinstance(value, str):
        encoded = value
    else:  # pragma: no cover - guarded by _part_payload
        raise TypeError("raw artifact data must be str or bytes")
    encoded = "".join(encoded.split())
    if len(encoded) > MAX_ARTIFACT_BYTES * 4 // 3 + 4:
        raise _too_large()
    try:
        blob = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("invalid base64 artifact data") from exc
    if len(blob) > MAX_ARTIFACT_BYTES:
        raise _too_large()
    return blob


def _prepare_part(
    artifact: dict[str, Any], part: dict[str, Any]
) -> _PreparedPart | None:
    """Validate one part; return None for unknown or empty parts."""
    payload = _part_payload(part)
    if payload is None:
        return None
    kind, value = payload
    name = _artifact_name(artifact, part)
    if kind == "url":
        return _PreparedPart(
            id=str(uuid.uuid4()),
            name=name,
            media_type=_media_type(part, artifact, None),
            data=None,
            url=value,
        )
    if kind == "text":
        blob = value.encode("utf-8")
        default_media_type = "text/plain"
        suffix = ".txt"
    elif kind == "data":
        blob = json.dumps(value, ensure_ascii=False).encode("utf-8")
        default_media_type = "application/json"
        suffix = ".json"
    else:  # raw base64
        blob = _decode_raw(value)
        default_media_type = "application/octet-stream"
        suffix = ""
    if len(blob) > MAX_ARTIFACT_BYTES:
        raise _too_large()
    return _PreparedPart(
        id=str(uuid.uuid4()),
        name=_ensure_suffix(name, suffix) if suffix else name,
        media_type=_media_type(part, artifact, default_media_type),
        data=blob,
        url=None,
    )


def store_artifacts(
    conn: sqlite3.Connection,
    settings: Settings,
    task_id: str,
    artifacts: list[dict],
) -> list[str]:
    """Persist A2A artifact parts and return the inserted artifact ids.

    Every part is decoded and validated before any file is written, so an
    invalid or oversized part never leaves a half-stored artifact behind.
    """
    from .pool import task_conn

    conn = task_conn(conn, task_id)
    prepared: list[_PreparedPart] = []
    for artifact in artifacts:
        if not isinstance(artifact, dict):
            continue
        parts = artifact.get("parts")
        if not isinstance(parts, list):
            continue
        for part in parts:
            if not isinstance(part, dict):
                continue
            entry = _prepare_part(artifact, part)
            if entry is not None:
                prepared.append(entry)
    if not prepared:
        return []

    directory = settings.artifacts_dir / sanitize_filename(task_id)
    now = now_iso()
    rows: list[tuple[Any, ...]] = []
    for entry in prepared:
        if entry.url is not None:
            rows.append(
                (
                    entry.id,
                    task_id,
                    entry.name,
                    entry.media_type,
                    None,
                    entry.url,
                    0,
                    now,
                )
            )
            continue
        directory.mkdir(parents=True, exist_ok=True)
        blob = entry.data or b""
        path = directory / f"{uuid.uuid4()}-{entry.name}"
        path.write_bytes(blob)
        rows.append(
            (
                entry.id,
                task_id,
                entry.name,
                entry.media_type,
                str(path),
                None,
                len(blob),
                now,
            )
        )
    with conn:
        conn.executemany(
            """
            INSERT INTO artifacts(
                id, task_id, name, media_type, path, url, size, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
    return [entry.id for entry in prepared]


def list_artifacts(
    conn: sqlite3.Connection, task_id: str
) -> list[dict[str, Any]]:
    """Return a task's artifacts in insertion order."""
    from .pool import task_conn

    conn = task_conn(conn, task_id)
    rows = conn.execute(
        """
        SELECT id, name, media_type, path, url, size, created_at
        FROM artifacts WHERE task_id = ? ORDER BY rowid
        """,
        (task_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def get_artifact(
    conn: sqlite3.Connection, task_id: str, artifact_id: str
) -> dict[str, Any] | None:
    """Return one artifact row only when it belongs to *task_id*."""
    from .pool import task_conn

    conn = task_conn(conn, task_id)
    row = conn.execute(
        f"SELECT {_ARTIFACT_COLUMNS} FROM artifacts "
        "WHERE id = ? AND task_id = ?",
        (artifact_id, task_id),
    ).fetchone()
    return None if row is None else dict(row)


def artifact_path(
    conn: sqlite3.Connection,
    settings: Settings,
    task_id: str,
    artifact_id: str,
) -> Path | None:
    """Resolve a local artifact file, rejecting paths outside the store."""
    artifact = get_artifact(conn, task_id, artifact_id)
    if artifact is None or not artifact["path"]:
        return None
    base = settings.artifacts_dir.resolve()
    try:
        resolved = Path(artifact["path"]).resolve()
    except (OSError, RuntimeError):
        return None
    if not resolved.is_relative_to(base) or not resolved.is_file():
        return None
    return resolved
