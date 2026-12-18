#!/usr/bin/env python3
"""Incremental, aggregate-only reader for Magpie's usage log.

Magpie appends one JSON object per upstream request to
``~/.config/magpie/usage.jsonl``.  A bridge task that wants to know what it
spent captures :func:`snapshot` before it starts and calls :func:`collect`
after it finishes.  ``collect`` reads only the bytes appended after the
snapshot, so a log with hundreds of thousands of lines is never re-scanned.

Only aggregate counters are returned.  This module never yields prompts,
message bodies, headers, or credentials from the log.

Attribution note: Magpie's ``agent`` field identifies the *client* that sent a
request (``claude``, ``dsh``, ``codex``, ``opencode``, ...), not the bridge
task.  Concurrent tasks running through the same client are mixed together;
see ``docs/superpowers/specs/2026-12-13-magpie-usage-meter-design.md``.

Typical use::

    snap = snapshot()
    ...run the task...
    usage = collect(snap, agents={"dsh"})
    print(usage["requests"], usage["credits"], usage["next_offset"])

For an incremental budget monitor, advance the cursor with the returned
``next_offset`` instead of taking a new snapshot::

    result = collect(cursor, agents={"dsh"})
    cursor = cursor.advance(
        result["next_offset"],
        size=result["size"],
        mtime_ns=result["mtime_ns"],
        inode=result["inode"],
    )

Calling :func:`snapshot` again between polls would jump to EOF and skip bytes
appended since the previous poll, including a partially written line.
"""

from __future__ import annotations

import copy
import json
import os
import threading
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any

DEFAULT_USAGE_PATH = Path.home() / ".config" / "magpie" / "usage.jsonl"
READ_CHUNK_SIZE = 1 << 20


@dataclass(frozen=True)
class UsageSnapshot:
    """Byte cursor into the Magpie usage log.

    ``offset`` is where the next :func:`collect` starts reading.  ``size``,
    ``mtime_ns`` and ``inode`` describe the file when the snapshot was taken
    and are used to detect truncation or rotation.
    """

    path: Path
    offset: int = 0
    size: int = 0
    mtime_ns: int | None = None
    inode: int | None = None

    def advance(
        self,
        offset: int,
        *,
        size: int | None = None,
        mtime_ns: int | None = None,
        inode: int | None = None,
    ) -> UsageSnapshot:
        """Return a copy positioned at *offset* (normally ``next_offset``).

        Pass the identity (:func:`collect` returns it from its ``fstat``) so
        the next :func:`collect` can detect a rotation even when the
        replacement file is already longer than *offset*.  Without an identity
        the cursor clears ``mtime_ns``/``inode``, keeping the legacy
        size-based truncation detection.
        """
        return replace(
            self,
            offset=max(0, int(offset)),
            size=self.size if size is None else int(size),
            mtime_ns=mtime_ns,
            inode=inode,
        )


def snapshot(path: str | os.PathLike[str] = DEFAULT_USAGE_PATH) -> UsageSnapshot:
    """Capture the current end of the usage log as a starting cursor.

    A missing file yields an empty snapshot at offset 0; Magpie may not have
    written anything yet.  Because the cursor sits at EOF, a line that was
    already being written when the snapshot was taken is not attributed to
    the new task.
    """
    target = Path(path).expanduser()
    try:
        info = target.stat()
    except FileNotFoundError:
        return UsageSnapshot(path=target)
    return UsageSnapshot(
        path=target,
        offset=info.st_size,
        size=info.st_size,
        mtime_ns=info.st_mtime_ns,
        inode=info.st_ino,
    )


def _coerce_filter_time(
    value: datetime | str | None, *, field: str
) -> datetime | None:
    """Parse a filter bound into an aware datetime (naive means local time)."""
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError(f"{field} must not be empty")
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError as exc:
            raise ValueError(
                f"{field} must be ISO 8601 with an offset, got {value!r}"
            ) from exc
    else:
        raise TypeError(f"{field} must be a datetime or ISO 8601 string")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.now().astimezone().tzinfo)
    return parsed


def _record_time(record: dict[str, Any]) -> datetime | None:
    raw = record.get("t")
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.now().astimezone().tzinfo)
    return parsed


def _status_code(record: dict[str, Any]) -> int | None:
    raw = record.get("status")
    if raw is None or isinstance(raw, bool):
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _count(record: dict[str, Any], key: str) -> int:
    raw = record.get(key)
    if raw is None or isinstance(raw, bool):
        return 0
    try:
        return int(raw)
    except (TypeError, ValueError):
        try:
            return int(float(raw))
        except (TypeError, ValueError):
            return 0


def _credits(record: dict[str, Any]) -> float:
    raw = record.get("credits")
    if raw is None or isinstance(raw, bool):
        return 0.0
    try:
        return float(raw)
    except (TypeError, ValueError):
        return 0.0


def _empty_result(path: Path, next_offset: int = 0) -> dict[str, Any]:
    return {
        "path": str(path),
        "requests": 0,
        "errors": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read": 0,
        "cache_write": 0,
        "credits": 0.0,
        "by_model": {},
        "first_at": None,
        "last_at": None,
        "scanned_lines": 0,
        "invalid_lines": 0,
        "rotated": False,
        "next_offset": next_offset,
        "size": None,
        "mtime_ns": None,
        "inode": None,
    }


def collect(
    cursor: UsageSnapshot,
    *,
    agents: set[str] | None = None,
    since: datetime | str | None = None,
    until: datetime | str | None = None,
) -> dict[str, Any]:
    """Read from ``cursor.offset`` to EOF and aggregate complete JSON lines.

    Filters
        ``agents`` matches the line's ``agent`` field exactly.  It is a
        client-level filter, not a task filter: all tasks using the same
        client contribute.  ``None`` includes every client.
        ``since`` / ``until`` are inclusive bounds; ISO 8601 strings may carry
        any UTC offset.  Naive datetimes are interpreted as local time.
        Records whose ``t`` cannot be parsed are excluded when either bound is
        set.

    Incremental reads
        Only complete newline-terminated lines are consumed.  ``next_offset``
        points just past the last consumed newline, so a trailing partial line
        is parsed on a later call once it is finished.  If the file was
        truncated (current size < ``cursor.offset``) or replaced (inode
        changed), reading restarts at offset 0 and ``rotated`` is true.

    Returns counters only
        ``requests``, ``errors`` (``status >= 400``), ``input_tokens``,
        ``output_tokens``, ``cache_read``, ``cache_write``, ``credits``,
        ``by_model`` (``{model: {"requests", "credits"}}``), ``first_at`` /
        ``last_at`` (ISO strings), ``scanned_lines``, ``invalid_lines``,
        ``rotated``, ``next_offset``, ``path``, and the file identity read
        after opening: ``size``, ``mtime_ns`` and ``inode`` (``None`` when the
        file does not exist).
    """
    target = Path(cursor.path).expanduser()
    since_dt = _coerce_filter_time(since, field="since")
    until_dt = _coerce_filter_time(until, field="until")
    if since_dt is not None and until_dt is not None and since_dt > until_dt:
        raise ValueError("since must not be later than until")
    agent_filter = None if agents is None else {str(item) for item in agents}

    result = _empty_result(target)
    first_dt: datetime | None = None
    last_dt: datetime | None = None

    try:
        with open(target, "rb") as handle:
            info = os.fstat(handle.fileno())
            result["size"] = info.st_size
            result["mtime_ns"] = info.st_mtime_ns
            result["inode"] = info.st_ino
            start = max(0, int(cursor.offset))
            rotated = (
                cursor.inode is not None and info.st_ino != cursor.inode
            ) or info.st_size < start
            if rotated:
                start = 0
                result["rotated"] = True

            handle.seek(start)
            offset = start
            pending = b""

            def consume(raw: bytes) -> None:
                nonlocal first_dt, last_dt
                if not raw.strip():
                    return
                result["scanned_lines"] += 1
                try:
                    record = json.loads(raw)
                except ValueError:
                    result["invalid_lines"] += 1
                    return
                if not isinstance(record, dict):
                    result["invalid_lines"] += 1
                    return

                if agent_filter is not None:
                    agent = record.get("agent")
                    agent = None if agent is None else str(agent)
                    if agent not in agent_filter:
                        return

                when = _record_time(record)
                if since_dt is not None or until_dt is not None:
                    if when is None:
                        return
                    if since_dt is not None and when < since_dt:
                        return
                    if until_dt is not None and when > until_dt:
                        return

                result["requests"] += 1
                status = _status_code(record)
                if status is not None and status >= 400:
                    result["errors"] += 1
                result["input_tokens"] += _count(record, "in")
                result["output_tokens"] += _count(record, "out")
                result["cache_read"] += _count(record, "cache_read")
                result["cache_write"] += _count(record, "cache_write")
                credits = _credits(record)
                result["credits"] += credits

                model = record.get("model")
                model = "unknown" if model is None else str(model)
                bucket = result["by_model"].setdefault(
                    model, {"requests": 0, "credits": 0.0}
                )
                bucket["requests"] += 1
                bucket["credits"] += credits

                if when is not None:
                    if first_dt is None or when < first_dt:
                        first_dt = when
                    if last_dt is None or when > last_dt:
                        last_dt = when

            while True:
                chunk = handle.read(READ_CHUNK_SIZE)
                if not chunk:
                    break
                pending += chunk
                while True:
                    newline = pending.find(b"\n")
                    if newline < 0:
                        break
                    raw = pending[:newline]
                    pending = pending[newline + 1 :]
                    offset += newline + 1
                    consume(raw)

            result["next_offset"] = offset
    except FileNotFoundError:
        return result

    result["first_at"] = first_dt.isoformat() if first_dt is not None else None
    result["last_at"] = last_dt.isoformat() if last_dt is not None else None
    return result


def _parse_iso(value: Any) -> datetime | None:
    """Parse an ISO timestamp as returned by :func:`collect`."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.now().astimezone().tzinfo)
    return parsed


class UsageTracker:
    """Thread-safe cumulative view over :func:`collect` batches.

    The tracker owns a ``UsageSnapshot`` cursor and returns the running
    total after each :meth:`poll`.  It is designed for a budget monitor that
    polls from another thread while the task runs: the cursor is advanced
    only after a batch has been merged, so a poll never loses bytes and
    overlapping polls cannot double count.
    """

    def __init__(
        self,
        cursor: UsageSnapshot,
        *,
        agents: set[str] | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._cursor = cursor
        self._agents = (
            None if agents is None else {str(item) for item in agents}
        )
        self._first: datetime | None = None
        self._last: datetime | None = None
        self._totals: dict[str, Any] = {
            "path": str(cursor.path),
            "requests": 0,
            "errors": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read": 0,
            "cache_write": 0,
            "credits": 0.0,
            "by_model": {},
            "first_at": None,
            "last_at": None,
            "scanned_lines": 0,
            "invalid_lines": 0,
            "rotated": False,
            "next_offset": int(cursor.offset),
        }

    def poll(self) -> dict[str, Any]:
        """Read newly appended bytes, merge them, and return a copy."""
        with self._lock:
            batch = collect(self._cursor, agents=self._agents)
            self._totals["requests"] += int(batch["requests"])
            self._totals["errors"] += int(batch["errors"])
            self._totals["input_tokens"] += int(batch["input_tokens"])
            self._totals["output_tokens"] += int(batch["output_tokens"])
            self._totals["cache_read"] += int(batch["cache_read"])
            self._totals["cache_write"] += int(batch["cache_write"])
            self._totals["credits"] += float(batch["credits"])
            self._totals["scanned_lines"] += int(batch["scanned_lines"])
            self._totals["invalid_lines"] += int(batch["invalid_lines"])
            if batch["rotated"]:
                self._totals["rotated"] = True
            merged = self._totals["by_model"]
            for model, bucket in batch["by_model"].items():
                target = merged.setdefault(
                    model, {"requests": 0, "credits": 0.0}
                )
                target["requests"] += int(bucket["requests"])
                target["credits"] += float(bucket["credits"])
            first = _parse_iso(batch["first_at"])
            if first is not None and (
                self._first is None or first < self._first
            ):
                self._first = first
            last = _parse_iso(batch["last_at"])
            if last is not None and (self._last is None or last > self._last):
                self._last = last
            self._totals["first_at"] = (
                self._first.isoformat() if self._first is not None else None
            )
            self._totals["last_at"] = (
                self._last.isoformat() if self._last is not None else None
            )
            self._cursor = self._cursor.advance(
                batch["next_offset"],
                size=batch["size"],
                mtime_ns=batch["mtime_ns"],
                inode=batch["inode"],
            )
            self._totals["next_offset"] = int(self._cursor.offset)
            return copy.deepcopy(self._totals)


__all__ = [
    "DEFAULT_USAGE_PATH",
    "UsageSnapshot",
    "UsageTracker",
    "collect",
    "snapshot",
]
