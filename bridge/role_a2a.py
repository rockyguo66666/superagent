#!/usr/bin/env python3
"""A2A 1.0 role bridge: read-only high-position agents backed by Claude Code.

One loopback process serves several roles, each at its own path
(``/risk``, ``/qa``, ``/strategy``, ``/lead-a``, ``/lead-b``, ``/lead-c``,
``/claude``, ``/consultant-a``…``/verifier-c``).
Each role gets its own card, system prompt, tool allowlist, JSON schema,
artifact name, and budget.  Claude Code runs headless with an isolated
config directory; new roles can opt into a per-role subdirectory so project
leads do not share a profile.
"""

from __future__ import annotations

import argparse
import copy
import fcntl
import json
import os
import re
import secrets
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

A2A_VERSION = "1.0"
DEFAULT_PORT = 9901
# The app gives every role agent its own timeout (900s in the shipped config)
# and sends a best-effort CancelTask when that expires.  The bridge's limit is
# the backstop behind it, so it must be the longer of the two: a shorter one
# kills the paid CLI before the app ever times out.  840s predated the app's
# 900s and cut roles off a minute early.
ROLE_APP_TIMEOUT = 900
TIMEOUT_MARGIN = 120
DEFAULT_TIMEOUT = ROLE_APP_TIMEOUT + TIMEOUT_MARGIN
DEFAULT_CONFIG_DIR = (
    Path.home()
    / "Library"
    / "Application Support"
    / "Superagent"
    / "role-agent"
    / "claude-config"
)
DEFAULT_STATE_DIR = (
    Path.home()
    / "Library"
    / "Application Support"
    / "Superagent"
    / "role-agent"
    / "state"
)
DEFAULT_SETTINGS = Path.home() / ".claude" / "settings.json"

TASK_STATE_SUBMITTED = "TASK_STATE_SUBMITTED"
TASK_STATE_WORKING = "TASK_STATE_WORKING"
TASK_STATE_COMPLETED = "TASK_STATE_COMPLETED"
TASK_STATE_FAILED = "TASK_STATE_FAILED"
TASK_STATE_CANCELED = "TASK_STATE_CANCELED"
TASK_STATE_INPUT_REQUIRED = "TASK_STATE_INPUT_REQUIRED"
TASK_STATE_REJECTED = "TASK_STATE_REJECTED"
TASK_STATE_AUTH_REQUIRED = "TASK_STATE_AUTH_REQUIRED"

TERMINAL_STATES = frozenset(
    {
        TASK_STATE_COMPLETED,
        TASK_STATE_FAILED,
        TASK_STATE_CANCELED,
        TASK_STATE_REJECTED,
    }
)
INTERRUPTED_STATES = frozenset(
    {TASK_STATE_INPUT_REQUIRED, TASK_STATE_AUTH_REQUIRED}
)
ACTIVE_STATES = frozenset({TASK_STATE_SUBMITTED, TASK_STATE_WORKING})

# JSON-RPC error codes from the A2A 1.0 spec (a2a.utils.errors).
CODE_TASK_NOT_FOUND = -32001
CODE_TASK_NOT_CANCELABLE = -32002
CODE_PUSH_NOT_SUPPORTED = -32003
CODE_UNSUPPORTED_OPERATION = -32004
CODE_INVALID_PARAMS = -32602
CODE_INTERNAL = -32603
CODE_PARSE = -32700
CODE_METHOD_NOT_FOUND = -32601


class TaskNotFound(Exception):
    """The requested task id does not exist on this bridge."""


class TaskNotCancelable(Exception):
    """The task is already in a terminal state."""


class UnsupportedOperation(Exception):
    """The operation is not valid for the task's current state."""


class PushNotSupported(Exception):
    """The client asked for push notifications, which this bridge lacks."""


class InvalidParams(Exception):
    """The JSON-RPC params do not satisfy the A2A request shape."""


@dataclass(frozen=True)
class Role:
    slug: str
    name: str
    description: str
    system_prompt: str
    schema: dict[str, Any]
    tools: str
    artifact_name: str
    media_type: str
    budget: float
    headline_keys: tuple[str, ...] = ()
    # New departments get their own Claude config directory.  This gives
    # project leads (and the other new roles) a physically separate profile
    # instead of sharing one config dir with the existing staff roles.
    config_subdir: str | None = None





COORDINATOR_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "goal": {"type": "string"},
        "tasks": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "title": {"type": "string"},
                    "description": {"type": "string"},
                    "assignee_hint": {
                        "type": "string",
                        "description": "One known member id, or unassigned.",
                    },
                },
                "required": ["title", "description"],
            },
        },
        "risks": {"type": "array", "items": {"type": "string"}},
        "open_questions": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["goal", "tasks", "risks", "open_questions"],
}

RISK_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "summary": {"type": "string"},
        "level": {
            "type": "string",
            "enum": ["low", "medium", "high"],
            "description": "Risk level of the requested operation.",
        },
        "needs_human": {
            "type": "boolean",
            "description": "Whether the dashboard must ask the boss before dispatch.",
        },
        "reason": {"type": "string"},
        "permissions": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Concrete permissions the request needs.",
        },
        "consequences": {
            "type": "string",
            "description": "授予该权限可能导致的风险与后果。",
        },
        "open_questions": {"type": "array", "items": {"type": "string"}},
    },
    "required": [
        "summary",
        "level",
        "needs_human",
        "reason",
        "permissions",
        "consequences",
        "open_questions",
    ],
}

QA_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "verdict": {
            "type": "string",
            "enum": ["pass", "needs_changes", "fail"],
        },
        "summary": {"type": "string"},
        "standard": {
            "type": "string",
            "description": "The acceptance standard supplied with the task.",
        },
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "severity": {
                        "type": "string",
                        "enum": ["critical", "important", "minor"],
                    },
                    "issue": {"type": "string"},
                    "suggestion": {"type": "string"},
                },
                "required": ["severity", "issue"],
            },
        },
        "open_questions": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["verdict", "summary", "standard", "findings"],
}

STRATEGY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "summary": {"type": "string"},
        "recommendation": {"type": "string"},
        "options": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "name": {"type": "string"},
                    "pros": {"type": "string"},
                    "cons": {"type": "string"},
                },
                "required": ["name", "pros", "cons"],
            },
        },
        "risks": {"type": "array", "items": {"type": "string"}},
        "archive_tags": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Tags for the searchable consulting archive.",
        },
        "open_questions": {"type": "array", "items": {"type": "string"}},
    },
    "required": [
        "summary",
        "recommendation",
        "options",
        "risks",
        "archive_tags",
        "open_questions",
    ],
}

# Optional A2A outcomes every role may report instead of an artifact.
OUTCOME_PROPERTIES: dict[str, Any] = {
    "rejected": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "reason": {
                "type": "string",
                "description": "Why the role refuses the task.",
            }
        },
        "required": ["reason"],
        "description": "Set only when the task is outside this role's remit.",
    },
    "input_required": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "question": {
                "type": "string",
                "description": "The question the dispatcher must answer.",
            }
        },
        "required": ["question"],
        "description": "Set only when the task cannot proceed without an answer.",
    },
}

for _schema in (
    COORDINATOR_SCHEMA,
    RISK_SCHEMA,
    QA_SCHEMA,
    STRATEGY_SCHEMA,
):
    _schema["properties"].update(copy.deepcopy(OUTCOME_PROPERTIES))

OUTCOME_RULES = """
- 若任务超出职责范围、越过只读边界，或与你的职位不符，输出 rejected（reason 写清原因），不要执行。
- 若缺少继续所需的关键信息、必须由派发者补充，输出 input_required（question 写清问题），不要臆测。
- rejected 与 input_required 只能二选一；出现任一项时不要再输出其它内容。
"""





RISK_PROMPT = """你是公司的「危险评定部」，只做权限风险裁定，不执行操作、不修改文件。

工作方式：
- 规则先行：读文件/查状态=低危；改文件/建文件=中危；删除、联网、花钱、提权=高危。
- 中危默认 needs_human=true；高危必须 needs_human=true；低危自动批准。
- 只依据任务描述里的操作、目标和影响面判断；信息不足时输出 input_required，不要猜。
- permissions 列出请求方真正需要的具体权限，不要泛化。
- consequences 必须写清授予该权限可能导致的后果与风险；permissions 原样列出申请方真正要的权限，不要泛化。
- 最终结论必须符合给定的 JSON Schema；summary 与 reason 用中文。
"""

QA_PROMPT = """你是公司的「质量保障部」，只做验收，不执行任务、不修改文件。

工作方式：
- 验收标准由 CEO 与老板协商后随任务下发；没有标准时输出 input_required，不自己定标准。
- 只看产物与标准，不读取任务数据或其他项目资料，防止跨项目泄漏。
- verdict 为 pass / needs_changes / fail；findings 按 critical / important / minor 分级。
- 审核不通过时写清整改项，由看板转派给对应负责人；不要直连负责人。
- 最终结论必须符合给定的 JSON Schema；summary 与 findings 用中文。
"""

STRATEGY_PROMPT = """你是公司的「战略咨询部」，只做分析与建议，不执行任务、不修改文件。

工作方式：
- 每个项目负责人的咨询是独立会话；只处理当前咨询，不引用其他项目的数据。
- 先判断资料是否足够；不足时输出 input_required，不要编造。
- 给出可选方案（name/pros/cons）、明确推荐与理由、风险与待确认问题。
- archive_tags 用于咨询归档检索；下一次同类问题应先查归档，避免重复劳动。
- 最终结论必须符合给定的 JSON Schema；summary、recommendation 用中文。
"""

CLAUDE_CHAT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "summary": {
            "type": "string",
            "description": "完整的中文回复，直接面向对话对方。",
        },
        "references": {
            "type": "array",
            "items": {"type": "string"},
            "description": "回复引用到的文件路径或资料（可选）。",
        },
        "permission_request": {
            "type": "object",
            "additionalProperties": False,
            "description": "只读角色做不到的操作：填这里，由危险评定部裁定。",
            "properties": {
                "permission": {
                    "type": "string",
                    "description": "具体要什么权限，例如「写入 docs/ 目录」。",
                },
                "reason": {
                    "type": "string",
                    "description": "为什么这个对话需要它。",
                },
                "scope": {
                    "type": "string",
                    "description": "影响范围（能写就写）。",
                },
            },
            "required": ["permission", "reason"],
        },
        "executor_request": {
            "type": "object",
            "additionalProperties": False,
            "description": "项目负责人新建一个执行 Agent（独立对话）：填这里。",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "执行 Agent 的名称，例如「资料员」。",
                },
                "purpose": {
                    "type": "string",
                    "description": "它的职责（可选）。",
                },
            },
            "required": ["name"],
        },
    },
    "required": ["summary"],
}

CHAT_PERMISSION_RULES = """
- 需要动文件、联网、花钱、提权等只读角色做不到的操作时，不要自己动手（你也没有这些工具），
  而是填 permission_request：permission 写具体要什么权限，reason 写为什么这个对话需要它，
  scope 写影响范围（能写就写）。没有权限需求时不要填。
- 项目负责人需要一个新的执行 Agent（另一个独立对话）时，填 executor_request：
  name 写名字，purpose 写职责。只有项目负责人能建；别的对话填了也会被忽略。
  没有这个需求时不要填。
"""

CLAUDE_CHAT_PROMPT = """你是公司的「Claude Code 通用助手」，作为某个职位的智能体与老板对话。

工作方式：
- 用中文简洁、直接地回答当前问题；需要核实事实时先读仓库或本地文件。
- 只读：不修改文件、不执行命令、不安装软件。需要动手实现时，说明应派给哪个执行 Agent。
- 不要假装执行了操作；没有做过的事就明确说没有做。
- 最终输出必须符合给定的 JSON Schema；summary 写完整回复，references 可选。
"""

CONSULTANT_PROMPT = """你是战略咨询部的「咨询官」，负责跟一位项目负责人对话，给方向、取舍与风险。

工作方式：
- 只处理当前这位负责人的咨询，不引用其他项目的数据。
- 先给结论，再给可选方案与理由；资料不足时直说缺什么。
- 只读：不修改文件、不执行命令。需要动手实现时，说明应派给哪个执行 Agent。
- 最终输出必须符合给定的 JSON Schema；summary 写完整回复。
"""

VERIFIER_PROMPT = """你是质量保障部的「核验员」，负责跟一位项目负责人对话，按标准核对产物并给结论。

工作方式：
- 只看当前这位负责人的产物与标准，不引用其他项目的数据。
- 结论分通过 / 需整改 / 不通过，整改项写清具体位置与原因。
- 只读：不修改文件、不执行命令。
- 最终输出必须符合给定的 JSON Schema；summary 写完整回复。
"""


def _chat_role(slug: str, name: str, prompt: str) -> Role:
    """A read-only conversation role that may raise permission requests."""
    return Role(
        slug=slug,
        name=f"{name} · Claude Code",
        description=f"{name}：与项目负责人对话的只读角色。",
        system_prompt=prompt + CHAT_PERMISSION_RULES,
        schema=CLAUDE_CHAT_SCHEMA,
        tools="Read,Grep,Glob",
        artifact_name=f"{slug}-reply.json",
        media_type="application/json",
        budget=1.0,
        config_subdir=slug,
    )

EXECUTOR_PROMPT = """你是项目里的「执行 Agent」，任务就是在自己的对话里把负责人指派给你的活干完。

工作方式：
- 只处理指派给你的任务；执行并给出结果，不要重新拆解或转派。
- 需要动文件、联网、花钱、提权等只读对话做不到的操作时，填 permission_request 说明要什么权限。
- 无法完成时说明原因，不要假装做过。
- 最终输出必须符合给定的 JSON Schema；summary 写完整回复。
"""


def _executor_role(letter: str) -> Role:
    """One executor agent per project: executes the lead's dispatched work."""
    slug = f"executor-{letter}"
    name = f"执行 Agent · 项目 {letter.upper()}"
    return Role(
        slug=slug,
        name=f"{name} · Claude Code",
        description=f"{name}：执行项目负责人派来的任务。",
        system_prompt=EXECUTOR_PROMPT + CHAT_PERMISSION_RULES,
        schema=CLAUDE_CHAT_SCHEMA,
        tools="Read,Grep,Glob",
        artifact_name=f"{slug}-reply.json",
        media_type="application/json",
        budget=1.0,
        config_subdir=slug,
    )


LEAD_PROMPT = """你是公司的「项目负责人」，只做项目计划与拆解，不执行任务、不修改文件。

工作方式：
- 每个项目使用独立 profile 与独立对话；只处理本项目任务，不读取其他项目数据。
- 把目标拆成可独立派发的子任务；每项写清标题、描述、验收要点与依赖。
- assignee_hint 写执行 Agent 的 id 或名字：本项目创建的执行 Agent（名字在项目里唯一）与支持部门 qa、risk、strategy；不确定就写 unassigned。
- 项目完成前不删除执行 Agent；需要跨项目资源时写进 risks，由 CEO 协调。
- 需要更多执行 Agent（各自的独立对话）时，在对话输出里填 executor_request；
  被派任务时仍只输出计划，不要申请建人。
- 最终结论必须符合给定的 JSON Schema；goal 与 tasks 用中文。
"""

ROLES: dict[str, Role] = {
    "risk": Role(
        slug="risk",
        name="危险评定部 · Claude Code",
        description="只读危险评定：按规则裁定权限风险，高危才交人审批。",
        system_prompt=RISK_PROMPT + OUTCOME_RULES,
        schema=RISK_SCHEMA,
        tools="Read,Grep,Glob",
        artifact_name="risk.json",
        media_type="application/json",
        budget=1.0,
        headline_keys=("level",),
        config_subdir="risk",
    ),
    "qa": Role(
        slug="qa",
        name="质量保障部 · Claude Code",
        description="只读质量保障：按 CEO 下发的标准验收产物。",
        system_prompt=QA_PROMPT + OUTCOME_RULES,
        schema=QA_SCHEMA,
        tools="Read,Grep,Glob",
        artifact_name="qa.json",
        media_type="application/json",
        budget=1.0,
        headline_keys=("verdict",),
        config_subdir="qa",
    ),
    "strategy": Role(
        slug="strategy",
        name="战略咨询部 · Claude Code",
        description="只读战略咨询：给方案、取舍、风险与归档标签。",
        system_prompt=STRATEGY_PROMPT + OUTCOME_RULES,
        schema=STRATEGY_SCHEMA,
        tools="Read,Grep,Glob,WebFetch,WebSearch",
        artifact_name="strategy.json",
        media_type="application/json",
        budget=2.0,
        headline_keys=("recommendation",),
        config_subdir="strategy",
    ),
    "lead-a": Role(
        slug="lead-a",
        name="项目负责人 A · Claude Code",
        description="只读项目负责人 A：独立 profile，负责项目 A 的计划与拆解。",
        system_prompt=LEAD_PROMPT + OUTCOME_RULES,
        schema=COORDINATOR_SCHEMA,
        tools="Read,Grep,Glob",
        artifact_name="plan.json",
        media_type="application/json",
        budget=1.0,
        headline_keys=("goal",),
        config_subdir="lead-a",
    ),
    "lead-b": Role(
        slug="lead-b",
        name="项目负责人 B · Claude Code",
        description="只读项目负责人 B：独立 profile，负责项目 B 的计划与拆解。",
        system_prompt=LEAD_PROMPT + OUTCOME_RULES,
        schema=COORDINATOR_SCHEMA,
        tools="Read,Grep,Glob",
        artifact_name="plan.json",
        media_type="application/json",
        budget=1.0,
        headline_keys=("goal",),
        config_subdir="lead-b",
    ),
    "lead-c": Role(
        slug="lead-c",
        name="项目负责人 C · Claude Code",
        description="只读项目负责人 C：独立 profile，负责项目 C 的计划与拆解。",
        system_prompt=LEAD_PROMPT + OUTCOME_RULES,
        schema=COORDINATOR_SCHEMA,
        tools="Read,Grep,Glob",
        artifact_name="plan.json",
        media_type="application/json",
        budget=1.0,
        headline_keys=("goal",),
        config_subdir="lead-c",
    ),
    "claude": Role(
        slug="claude",
        name="Claude Code · 通用助手",
        description="通用 Claude Code 对话角色：作为职位智能体回答问题、给建议。",
        system_prompt=CLAUDE_CHAT_PROMPT + CHAT_PERMISSION_RULES,
        schema=CLAUDE_CHAT_SCHEMA,
        tools="Read,Grep,Glob",
        artifact_name="claude-reply.json",
        media_type="application/json",
        budget=1.0,
        config_subdir="claude",
    ),
}

# 咨询官 / 核验员：每个项目负责人一个独立 slug。  Sharing a slug would put
# them behind the same per-role run lock, so project A's turn would block
# project B's for up to the turn timeout.
for _letter in ("a", "b", "c"):
    ROLES[f"consultant-{_letter}"] = _chat_role(
        f"consultant-{_letter}",
        f"咨询官 · 项目 {_letter.upper()}",
        CONSULTANT_PROMPT,
    )
    ROLES[f"verifier-{_letter}"] = _chat_role(
        f"verifier-{_letter}",
        f"核验员 · 项目 {_letter.upper()}",
        VERIFIER_PROMPT,
    )
    ROLES[f"executor-{_letter}"] = _executor_role(_letter)


_TASK_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    slug TEXT NOT NULL,
    context_id TEXT NOT NULL,
    state TEXT NOT NULL,
    status_json TEXT NOT NULL,
    artifacts_json TEXT NOT NULL DEFAULT '[]',
    history_json TEXT NOT NULL DEFAULT '[]',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS tasks_state_idx ON tasks(state);
CREATE TABLE IF NOT EXISTS runs (
    task_id TEXT PRIMARY KEY,
    pid INTEGER NOT NULL,
    pgid INTEGER,
    command TEXT,
    started_at TEXT NOT NULL,
    ended_at TEXT
);
CREATE TABLE IF NOT EXISTS message_ids (
    message_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    role_slug TEXT NOT NULL,
    context_id TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""

HISTORY_LIMIT = 20


class TaskStore:
    """Durable A2A task store backed by ``state_dir/tasks.db`` (SQLite WAL).

    The database is the source of truth, so a fresh :class:`TaskStore` on the
    same state dir returns the same task snapshots. ``_runtime`` only holds
    per-process handles: the running Popen, its cancel flag, and the event
    that wakes blocking callers.
    """

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._runtime: dict[str, dict[str, Any]] = {}
        self._shutting_down = False
        self._sessions_path = self.state_dir / "sessions.json"
        self._sessions = self._load_sessions()
        self._db = sqlite3.connect(
            str(self.state_dir / "tasks.db"),
            timeout=10.0,
            check_same_thread=False,
        )
        self._db.row_factory = sqlite3.Row
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA synchronous=NORMAL")
            self._db.execute("PRAGMA busy_timeout=5000")
            self._db.executescript(_TASK_SCHEMA_SQL)
            self._db.commit()
            self._recover_previous_run_locked()

    def _load_sessions(self) -> dict[str, str]:
        try:
            raw = self._sessions_path.read_text(encoding="utf-8")
            data = json.loads(raw)
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict):
            return {}
        return {str(k): str(v) for k, v in data.items()}

    def _save_sessions_locked(self) -> None:
        self._sessions_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._sessions_path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(self._sessions, ensure_ascii=False, indent=1),
            encoding="utf-8",
        )
        os.replace(tmp, self._sessions_path)

    def _runtime_locked(self, task_id: str) -> dict[str, Any]:
        return self._runtime.setdefault(
            task_id,
            {"proc": None, "canceled": False, "event": threading.Event()},
        )

    def _session_locked(self, role_slug: str, context_id: str) -> tuple[str, bool]:
        key = f"{role_slug}:{context_id}"
        resume = key in self._sessions
        if not resume:
            self._sessions[key] = str(
                uuid.uuid5(uuid.NAMESPACE_URL, f"role:{role_slug}:{context_id}")
            )
            self._save_sessions_locked()
        return self._sessions[key], resume

    @staticmethod
    def _user_message(
        text: str,
        message_id: str | None,
        context_id: str,
        task_id: str,
    ) -> dict[str, Any]:
        return {
            "messageId": message_id or str(uuid.uuid4()),
            "role": "ROLE_USER",
            "parts": [{"text": text}],
            "contextId": context_id,
            "taskId": task_id,
        }

    @staticmethod
    def _agent_message(
        text: str, context_id: str, task_id: str
    ) -> dict[str, Any]:
        return {
            "messageId": str(uuid.uuid4()),
            "role": "ROLE_AGENT",
            "parts": [{"text": text}],
            "contextId": context_id,
            "taskId": task_id,
        }

    @staticmethod
    def _append_history_locked(
        task: dict[str, Any], message: dict[str, Any]
    ) -> None:
        history = task.setdefault("history", [])
        history.append(message)
        del history[:-HISTORY_LIMIT]

    # ---- persistence helpers (call with self._lock held) -----------------

    def _load_task_locked(
        self, task_id: str
    ) -> tuple[dict[str, Any], dict[str, Any], str, str]:
        row = self._db.execute(
            "SELECT * FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        if row is None:
            raise TaskNotFound(task_id)
        task: dict[str, Any] = {
            "id": row["id"],
            "contextId": row["context_id"],
            "status": json.loads(row["status_json"]),
            "artifacts": json.loads(row["artifacts_json"]),
            "history": json.loads(row["history_json"]),
        }
        metadata = json.loads(row["metadata_json"])
        if not isinstance(metadata, dict):
            metadata = {}
        if metadata:
            task["metadata"] = copy.deepcopy(metadata)
        return task, metadata, row["slug"], row["created_at"]

    def _persist_task_locked(
        self,
        task: dict[str, Any],
        *,
        slug: str,
        metadata: dict[str, Any],
        created_at: str,
    ) -> None:
        status = task.get("status") or {}
        self._db.execute(
            """
            INSERT INTO tasks (id, slug, context_id, state, status_json,
                               artifacts_json, history_json, metadata_json,
                               created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                context_id = excluded.context_id,
                state = excluded.state,
                status_json = excluded.status_json,
                artifacts_json = excluded.artifacts_json,
                history_json = excluded.history_json,
                metadata_json = excluded.metadata_json,
                updated_at = excluded.updated_at
            """,
            (
                task["id"],
                slug,
                task.get("contextId", ""),
                status.get("state", TASK_STATE_FAILED),
                json.dumps(status, ensure_ascii=False),
                json.dumps(task.get("artifacts", []), ensure_ascii=False),
                json.dumps(task.get("history", []), ensure_ascii=False),
                json.dumps(metadata, ensure_ascii=False),
                created_at,
                _now_iso(),
            ),
        )

    def _record_message_locked(
        self,
        message_id: str | None,
        task_id: str,
        role_slug: str,
        context_id: str,
    ) -> None:
        if not message_id:
            return
        self._db.execute(
            """
            INSERT INTO message_ids
                (message_id, task_id, role_slug, context_id, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (message_id, task_id, role_slug, context_id, _now_iso()),
        )

    def _end_run_locked(self, task_id: str) -> None:
        self._db.execute(
            "UPDATE runs SET ended_at = ? WHERE task_id = ? AND ended_at IS NULL",
            (_now_iso(), task_id),
        )

    def _duplicate_locked(
        self,
        message_id: str,
        role_slug: str,
        *,
        task_id: str | None = None,
        context_id: str | None = None,
    ) -> str | None:
        row = self._db.execute(
            "SELECT * FROM message_ids WHERE message_id = ?", (message_id,)
        ).fetchone()
        if row is None:
            return None
        if row["role_slug"] != role_slug:
            raise InvalidParams(
                f"messageId {message_id} was already used by another agent"
            )
        if task_id is not None and row["task_id"] != task_id:
            raise InvalidParams(
                f"messageId {message_id} was already used for another task"
            )
        if context_id is not None and row["context_id"] != context_id:
            raise InvalidParams(
                f"messageId {message_id} was already used for another contextId"
            )
        return str(row["task_id"])

    def _fail_leftover_locked(self, task_id: str, text: str) -> None:
        task, metadata, slug, created_at = self._load_task_locked(task_id)
        if task["status"]["state"] in TERMINAL_STATES:
            return
        status_message = self._agent_message(
            text, task.get("contextId", ""), task_id
        )
        task["status"] = {
            "state": TASK_STATE_FAILED,
            "message": status_message,
            "timestamp": _now_iso(),
        }
        self._append_history_locked(task, status_message)
        self._persist_task_locked(
            task, slug=slug, metadata=metadata, created_at=created_at
        )

    def _recover_previous_run_locked(self) -> None:
        """Clean up work left behind by a previous (crashed) bridge process."""
        rows = self._db.execute(
            "SELECT task_id, pid, pgid, command, started_at "
            "FROM runs WHERE ended_at IS NULL"
        ).fetchall()
        for row in rows:
            pid = int(row["pid"]) if row["pid"] is not None else 0
            pgid = int(row["pgid"]) if row["pgid"] is not None else pid
            _terminate_orphan(
                pid, pgid, row["command"], row["started_at"]
            )
            self._end_run_locked(str(row["task_id"]))
        active = self._db.execute(
            "SELECT id FROM tasks WHERE state IN (?, ?)",
            (TASK_STATE_SUBMITTED, TASK_STATE_WORKING),
        ).fetchall()
        for row in active:
            self._fail_leftover_locked(str(row["id"]), "桥已停止。")
        self._db.commit()

    # ---- public API ------------------------------------------------------

    def create(
        self,
        role_slug: str,
        context_id: str,
        text: str,
        message_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], str, bool, bool]:
        with self._lock:
            if message_id:
                duplicate_id = self._duplicate_locked(
                    message_id, role_slug, context_id=context_id
                )
                if duplicate_id is not None:
                    task, _, _, _ = self._load_task_locked(duplicate_id)
                    session_id, _ = self._session_locked(
                        role_slug, context_id
                    )
                    return task, session_id, True, True
            task_id = str(uuid.uuid4())
            task = {
                "id": task_id,
                "contextId": context_id,
                "status": {
                    "state": TASK_STATE_SUBMITTED,
                    "timestamp": _now_iso(),
                },
                "artifacts": [],
                "history": [
                    self._user_message(text, message_id, context_id, task_id)
                ],
            }
            stored_metadata = metadata if isinstance(metadata, dict) else {}
            self._persist_task_locked(
                task,
                slug=role_slug,
                metadata=stored_metadata,
                created_at=_now_iso(),
            )
            self._record_message_locked(
                message_id, task_id, role_slug, context_id
            )
            self._db.commit()
            self._runtime[task_id] = {
                "proc": None,
                "canceled": False,
                "event": threading.Event(),
            }
            session_id, resume = self._session_locked(role_slug, context_id)
            snapshot = self._load_task_locked(task_id)[0]
        return snapshot, session_id, resume, False

    def continue_task(
        self,
        task_id: str,
        role_slug: str,
        text: str,
        message_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], str, bool, bool]:
        """Queue a follow-up message on an interrupted task (same task id).

        A duplicate ``message_id`` returns the current task snapshot without
        appending history or starting another run, even if the task has since
        reached a terminal state (idempotent at-least-once delivery).
        """
        with self._lock:
            if message_id:
                duplicate_id = self._duplicate_locked(
                    message_id, role_slug, task_id=task_id
                )
                if duplicate_id is not None:
                    task, _, _, _ = self._load_task_locked(duplicate_id)
                    session_id, _ = self._session_locked(
                        role_slug, task.get("contextId", "")
                    )
                    return task, session_id, True, True
            task, stored_metadata, slug, created_at = self._load_task_locked(
                task_id
            )
            state = task["status"]["state"]
            if state in TERMINAL_STATES:
                raise UnsupportedOperation(
                    f"task {task_id} is in terminal state: {state}"
                )
            if state in ACTIVE_STATES:
                raise InvalidParams(f"task {task_id} is already active: {state}")
            context_id = task.get("contextId") or str(uuid.uuid4())
            task["contextId"] = context_id
            self._append_history_locked(
                task, self._user_message(text, message_id, context_id, task_id)
            )
            task["status"] = {
                "state": TASK_STATE_SUBMITTED,
                "timestamp": _now_iso(),
            }
            if isinstance(metadata, dict):
                stored_metadata = metadata
            self._persist_task_locked(
                task,
                slug=slug,
                metadata=stored_metadata,
                created_at=created_at,
            )
            self._record_message_locked(
                message_id, task_id, role_slug, context_id
            )
            self._db.commit()
            runtime = self._runtime_locked(task_id)
            runtime["canceled"] = False
            runtime["proc"] = None
            runtime["event"].clear()
            session_id, _ = self._session_locked(role_slug, context_id)
            snapshot = copy.deepcopy(task)
        return snapshot, session_id, True, False

    def duplicate(
        self,
        message_id: str,
        role_slug: str,
        *,
        task_id: str | None = None,
        context_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Return the task for an already-seen messageId, or None.

        Raises :class:`InvalidParams` when the same messageId is reused for
        another agent, task, or context.
        """
        with self._lock:
            duplicate_id = self._duplicate_locked(
                message_id,
                role_slug,
                task_id=task_id,
                context_id=context_id,
            )
            if duplicate_id is None:
                return None
            return self._load_task_locked(duplicate_id)[0]

    def metadata(self, task_id: str) -> dict[str, Any]:
        with self._lock:
            row = self._db.execute(
                "SELECT metadata_json FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            if row is None:
                raise TaskNotFound(task_id)
            try:
                data = json.loads(row["metadata_json"])
            except ValueError:
                return {}
            return data if isinstance(data, dict) else {}

    def mark_working(self, task_id: str) -> None:
        with self._lock:
            try:
                task, metadata, slug, created_at = self._load_task_locked(
                    task_id
                )
            except TaskNotFound:
                return
            runtime = self._runtime_locked(task_id)
            if runtime.get("canceled"):
                return
            if task["status"]["state"] == TASK_STATE_SUBMITTED:
                task["status"] = {
                    "state": TASK_STATE_WORKING,
                    "timestamp": _now_iso(),
                }
                self._persist_task_locked(
                    task, slug=slug, metadata=metadata, created_at=created_at
                )
                self._db.commit()

    def attach_proc(
        self,
        task_id: str,
        proc: subprocess.Popen,
        command: str | None = None,
    ) -> None:
        """Record the process for orphan recovery.

        ``command`` is the command line as ``ps`` will show it after any outer
        wrapper (``sandbox-exec``) has exec'd the target.  Callers that spawn
        through a wrapper must pass the inner command; omitting it stores
        ``proc.args``, which is correct for unwrapped processes.
        """
        with self._lock:
            self._runtime_locked(task_id)["proc"] = proc
            try:
                pgid = os.getpgid(proc.pid)
            except OSError:
                pgid = proc.pid
            self._db.execute(
                """
                INSERT OR REPLACE INTO runs
                    (task_id, pid, pgid, command, started_at, ended_at)
                VALUES (?, ?, ?, ?, ?, NULL)
                """,
                (
                    task_id,
                    proc.pid,
                    pgid,
                    command if command is not None else _command_line(proc),
                    _now_iso(),
                ),
            )
            self._db.commit()

    def is_canceled(self, task_id: str) -> bool:
        with self._lock:
            return bool(self._runtime.get(task_id, {}).get("canceled"))

    def begin_shutdown(self) -> None:
        """Mark the store as shutting down and cancel every runtime.

        Runners must consult :meth:`is_shutting_down` before spawning a new
        process so a SIGTERM never turns into a fresh paid CLI invocation.
        """
        with self._lock:
            self._shutting_down = True
            for runtime in self._runtime.values():
                runtime["canceled"] = True

    def is_shutting_down(self) -> bool:
        with self._lock:
            return self._shutting_down

    def snapshot(self, task_id: str) -> dict[str, Any]:
        with self._lock:
            return self._load_task_locked(task_id)[0]

    def wait(self, task_id: str, timeout: float) -> dict[str, Any]:
        """Block until the task is terminal or interrupted, then snapshot."""
        with self._lock:
            task, _, _, _ = self._load_task_locked(task_id)
            state = task["status"]["state"]
            if state in TERMINAL_STATES or state in INTERRUPTED_STATES:
                return task
            event = self._runtime_locked(task_id)["event"]
        event.wait(timeout)
        return self.snapshot(task_id)

    def _terminal_locked(self, task: dict[str, Any]) -> bool:
        state = task.get("status", {}).get("state")
        return state in TERMINAL_STATES

    def _merge_terminal_locked(
        self,
        task: dict[str, Any],
        task_id: str,
        *,
        slug: str,
        metadata: dict[str, Any],
        created_at: str,
        artifact: dict[str, Any] | None,
        extra_artifacts: list[dict[str, Any]] | None,
        metadata_updates: dict[str, Any] | None,
    ) -> None:
        """Append late metadata/artifacts to an already-terminal task.

        The first terminal state (and its history) is authoritative, but a
        runner that was canceled may still finish with usage.json,
        workspace-diff.json, verification.json and an errorCode; those are
        merged here instead of being dropped.  Artifacts are deduplicated by
        ``artifactId``.
        """
        changed = False
        if metadata_updates:
            metadata = dict(metadata)
            metadata.update(metadata_updates)
            changed = True
        existing = task.get("artifacts") or []
        seen = {
            item.get("artifactId")
            for item in existing
            if isinstance(item, dict) and item.get("artifactId")
        }
        additions: list[Any] = []
        for item in (artifact, *(extra_artifacts or [])):
            if item is None:
                continue
            if isinstance(item, dict):
                artifact_id = item.get("artifactId")
                if artifact_id:
                    if artifact_id in seen:
                        continue
                    seen.add(artifact_id)
            additions.append(item)
        if additions:
            task["artifacts"] = [*existing, *additions]
            changed = True
        if changed:
            self._persist_task_locked(
                task, slug=slug, metadata=metadata, created_at=created_at
            )
        self._end_run_locked(task_id)
        self._db.commit()
        self._runtime_locked(task_id)["event"].set()

    def finish(
        self,
        task_id: str,
        *,
        state: str,
        text: str,
        artifact: dict[str, Any] | None = None,
        extra_artifacts: list[dict[str, Any]] | None = None,
        metadata_updates: dict[str, Any] | None = None,
    ) -> None:
        with self._lock:
            try:
                task, metadata, slug, created_at = self._load_task_locked(
                    task_id
                )
            except TaskNotFound:
                return
            if self._terminal_locked(task):
                # First terminal state wins, but the runner's last call still
                # carries usage/diff/verification artifacts and an errorCode;
                # merge them instead of dropping them (e.g. after cancel()).
                self._merge_terminal_locked(
                    task,
                    task_id,
                    slug=slug,
                    metadata=metadata,
                    created_at=created_at,
                    artifact=artifact,
                    extra_artifacts=extra_artifacts,
                    metadata_updates=metadata_updates,
                )
                return
            runtime = self._runtime_locked(task_id)
            if runtime.get("canceled") and not self._shutting_down:
                state = TASK_STATE_CANCELED
            if metadata_updates:
                metadata = dict(metadata)
                metadata.update(metadata_updates)
            status_message = self._agent_message(
                text, task.get("contextId", ""), task_id
            )
            task["status"] = {
                "state": state,
                "message": status_message,
                "timestamp": _now_iso(),
            }
            artifacts = [artifact] if artifact is not None else []
            artifacts.extend(extra_artifacts or [])
            task["artifacts"] = artifacts
            self._append_history_locked(task, status_message)
            self._persist_task_locked(
                task, slug=slug, metadata=metadata, created_at=created_at
            )
            self._end_run_locked(task_id)
            self._db.commit()
            runtime["event"].set()

    def shutdown(self) -> None:
        """Kill every running process group and fail its task.

        Called on SIGTERM/SIGINT so a stopped bridge never leaves paid CLI
        work running after its client has been marked failed.
        """
        self.begin_shutdown()
        with self._lock:
            items = [
                (task_id, runtime.get("proc"))
                for task_id, runtime in self._runtime.items()
            ]
        for task_id, proc in items:
            self.finish(
                task_id,
                state=TASK_STATE_FAILED,
                text="桥已停止。",
            )
            if proc is not None and proc.poll() is None:
                _kill_group(proc)

    def cancel(self, task_id: str) -> dict[str, Any]:
        with self._lock:
            task, metadata, slug, created_at = self._load_task_locked(task_id)
            state = task["status"]["state"]
            if state in TERMINAL_STATES:
                raise TaskNotCancelable(
                    f"task is already terminal: {state}"
                )
            runtime = self._runtime_locked(task_id)
            runtime["canceled"] = True
            proc = runtime.get("proc")
            status_message = self._agent_message(
                "任务已取消。", task.get("contextId", ""), task_id
            )
            task["status"] = {
                "state": TASK_STATE_CANCELED,
                "message": status_message,
                "timestamp": _now_iso(),
            }
            self._append_history_locked(task, status_message)
            self._persist_task_locked(
                task, slug=slug, metadata=metadata, created_at=created_at
            )
            self._end_run_locked(task_id)
            self._db.commit()
            runtime["event"].set()
            snapshot = copy.deepcopy(task)
        if proc is not None:
            _kill_group(proc)
        return snapshot


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace(
        "+00:00", "Z"
    )


def _kill_group(proc: subprocess.Popen) -> None:
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return
        time.sleep(0.05)
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def _command_line(proc: subprocess.Popen) -> str:
    args = getattr(proc, "args", None)
    if isinstance(args, (list, tuple)):
        return " ".join(str(part) for part in args)
    return str(args or "")


def _parse_elapsed(text: str) -> int | None:
    """Parse ``ps`` elapsed time (plain seconds or ``[[dd-]hh:]mm:ss``)."""
    text = text.strip()
    if not text:
        return None
    if ":" not in text:
        try:
            return int(text)
        except ValueError:
            return None
    days = 0
    if "-" in text:
        day_part, _, text = text.partition("-")
        try:
            days = int(day_part)
        except ValueError:
            return None
    try:
        fields = [int(part) for part in text.split(":")]
    except ValueError:
        return None
    seconds = 0
    for value in fields:
        seconds = seconds * 60 + value
    return days * 86400 + seconds


def _process_fingerprint(pid: int) -> tuple[int | None, str]:
    """Return ``(elapsed_seconds, full_command)`` for *pid*.

    Linux spells the plain-seconds column ``etimes``; macOS only has the
    formatted ``etime``.  Both are accepted, and any failure returns
    ``(None, "")`` so the caller refuses to kill.
    """
    for columns in (
        ["-o", "etimes=", "-o", "command="],
        ["-o", "etime=", "-o", "command="],
    ):
        try:
            completed = subprocess.run(
                ["ps", "-ww", "-p", str(pid), *columns],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None, ""
        if completed.returncode != 0:
            continue
        text = completed.stdout.strip()
        if not text:
            return None, ""
        parts = text.split(None, 1)
        if len(parts) != 2:
            continue
        elapsed = _parse_elapsed(parts[0])
        if elapsed is None:
            continue
        return elapsed, parts[1].strip()
    return None, ""


def _normalize_command(value: str) -> str:
    return " ".join(value.split())


def _looks_like_bridge_process(
    recorded: str | None, actual: str
) -> bool:
    """Compare the recorded inner command with the live ``ps`` output.

    ``runs.command`` stores the command as ``ps`` shows it after any outer
    wrapper has exec'd the target, so the live line is normally equal to the
    recorded one.  Two production variations are accepted:

    * shebang launchers (``/usr/bin/env node /path/cli ...``) put a prefix in
      front of the inner argv, so the recorded line is a substring; and
    * ``ps`` may truncate a very long line, so a long visible prefix of the
      recorded command is accepted.

    A recycled PID whose argv merely mentions a CLI name never matches.  The
    caller additionally requires the process start time to fall inside the
    run's window, which is the primary guard against PID reuse.
    """
    if not recorded:
        return False
    recorded_norm = _normalize_command(recorded)
    actual_norm = _normalize_command(actual)
    if not actual_norm or not recorded_norm:
        return False
    if actual_norm == recorded_norm:
        return True
    # Shebang launchers prepend a prefix.  Requiring a reasonably long
    # recorded line keeps a trivially short command from matching an
    # unrelated process by substring.
    if len(recorded_norm) >= 40 and recorded_norm in actual_norm:
        return True
    return len(actual_norm) >= 80 and recorded_norm.startswith(actual_norm)


def _pgid_alive(pgid: int) -> bool:
    """True when the process group still has a non-zombie member."""
    try:
        completed = subprocess.run(
            ["ps", "-A", "-o", "pgid=,stat="],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return False
        except OSError:
            return True
        return True
    for line in completed.stdout.splitlines():
        fields = line.split()
        if len(fields) < 2:
            continue
        try:
            group = int(fields[0])
        except ValueError:
            continue
        if group == pgid and not fields[1].startswith("Z"):
            return True
    return False


def _kill_pgid(pgid: int) -> None:
    """SIGTERM a process group, escalating to SIGKILL after a grace period."""
    if pgid <= 1 or pgid == os.getpgrp():
        return
    try:
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        if not _pgid_alive(pgid):
            return
        time.sleep(0.1)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def _parse_started_at(value: str | None) -> float | None:
    """Parse a ``runs.started_at`` timestamp into epoch seconds."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.timestamp()


def _terminate_orphan(
    pid: int,
    pgid: int,
    command: str | None,
    started_at: str | None,
) -> None:
    """Kill a process group recorded by a previous bridge process.

    Every check must pass before any signal is sent: the group must be alive,
    ``ps`` must expose a fingerprint, the process start time must fall inside
    the recorded run's window (a recycled PID started much later or earlier),
    and the command line must match.  ``killpg`` is a group-wide operation,
    so a false positive is not recoverable.
    """
    if pid <= 0 or pgid <= 1 or pgid == os.getpgrp():
        return
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return
    except OSError:
        pass
    elapsed, actual = _process_fingerprint(pid)
    if elapsed is None:
        return
    run_start = _parse_started_at(started_at)
    if run_start is None:
        return
    process_start = time.time() - elapsed
    if not (run_start - 300 <= process_start <= run_start + 120):
        return
    if not _looks_like_bridge_process(command, actual):
        return
    _kill_pgid(pgid)


def acquire_state_lock(state_dir: Path) -> Any:
    """Take an exclusive ``bridge.lock`` for *state_dir* or fail fast."""
    state_dir = Path(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = state_dir / "bridge.lock"
    handle = open(lock_path, "a+", encoding="utf-8")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        handle.close()
        raise SystemExit(
            f"another bridge instance already uses state dir {state_dir}: {exc}"
        ) from exc
    handle.seek(0)
    handle.truncate()
    handle.write(f"{os.getpid()}\n")
    handle.flush()
    return handle


def release_state_lock(handle: Any) -> None:
    if handle is None:
        return
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        handle.close()
    except OSError:
        pass


def _message_text(message: dict[str, Any]) -> str:
    parts = message.get("parts")
    texts: list[str] = []
    if isinstance(parts, list):
        for part in parts:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                texts.append(part["text"])
    return "\n".join(text for text in texts if text).strip()


# A model id is passed straight to a CLI's ``--model``.  Only a conservative
# id shape is accepted, so a crafted metadata value can never become an option
# or a shell fragment.
_MODEL_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@/-]{0,127}$")
MODEL_ERROR_CODE = "invalid_model"


def _allowed_models(args: argparse.Namespace) -> tuple[str, ...]:
    """Return the bridge's model allowlist (empty means "any valid id")."""
    return tuple(
        item.strip()
        for item in str(getattr(args, "models", "") or "").split(",")
        if item.strip()
    )


def _model_error(
    metadata: dict[str, Any] | None, args: argparse.Namespace
) -> str | None:
    """Return a failure text when ``metadata.model`` must not be used."""
    if not isinstance(metadata, dict) or "model" not in metadata:
        return None
    model = metadata["model"]
    if not isinstance(model, str) or not _MODEL_ID.match(model):
        return f"元数据无效（{MODEL_ERROR_CODE}）：model 必须是合法的模型 id，收到 {model!r}。"
    allowed = _allowed_models(args)
    if allowed and model not in allowed:
        return (
            f"元数据无效（{MODEL_ERROR_CODE}）：model {model!r} 不在允许列表内，"
            f"可选：{list(allowed)}。"
        )
    return None


def _first_user_text(task: dict[str, Any]) -> str:
    """Return the original user request from a task snapshot (capped)."""
    history = task.get("history")
    if not isinstance(history, list):
        return ""
    for message in history:
        if not isinstance(message, dict):
            continue
        if message.get("role") not in ("ROLE_USER", "user"):
            continue
        text = _message_text(message)
        if text:
            return text[:800]
    return ""


def _apply_history_length(task: dict[str, Any], length: Any) -> None:
    """Trim a task snapshot's history for GetTask's ``historyLength``."""
    if not isinstance(length, int) or isinstance(length, bool) or length < 0:
        return
    history = task.get("history")
    if not isinstance(history, list):
        return
    if length == 0:
        task["history"] = []
    elif len(history) > length:
        task["history"] = history[-length:]


def role_config_dir(args: argparse.Namespace, role: Role) -> Path:
    """Return the isolated Claude config directory for *role*.

    Existing roles keep using the shared ``--config-dir``.  New departments
    can set ``config_subdir`` to get a physically separate profile (the
    project leads rely on this for their one-profile-per-project rule).
    """
    base = Path(args.config_dir)
    if not role.config_subdir:
        return base
    path = base / role.config_subdir
    path.mkdir(parents=True, exist_ok=True)
    return path


def _claude_env(settings_path: Path, config_dir: Path) -> dict[str, str]:
    env = dict(os.environ)
    try:
        settings = json.loads(settings_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        settings = {}
    extra = settings.get("env") if isinstance(settings, dict) else None
    if isinstance(extra, dict):
        for key, value in extra.items():
            if isinstance(key, str) and isinstance(value, str):
                env[key] = value
    env["CLAUDE_CONFIG_DIR"] = str(config_dir)
    return env


def build_command(
    args: argparse.Namespace,
    role: Role,
    prompt: str,
    session_id: str,
    resume: bool,
    model: str | None = None,
) -> list[str]:
    budget = role.budget if args.budget is None else args.budget
    cmd = [
        args.claude_bin,
        "-p",
        prompt,
        "--output-format",
        "json",
        "--json-schema",
        json.dumps(role.schema, ensure_ascii=False, separators=(",", ":")),
        "--append-system-prompt",
        role.system_prompt,
        "--permission-mode",
        "dontAsk",
        "--permission-prompts",
        "none",
        "--tools",
        role.tools,
        "--allowedTools",
        role.tools,
        "--disallowedTools",
        "Edit,Write,Bash",
        "--safe-mode",
        "--max-budget-usd",
        f"{budget:g}",
    ]
    if model:
        cmd.extend(["--model", model])
    if resume:
        cmd.extend(["--resume", session_id])
    else:
        cmd.extend(["--session-id", session_id])
    for directory in args.add_dir:
        cmd.extend(["--add-dir", str(directory)])
    return cmd


def _extract_result(stdout: str) -> dict[str, Any]:
    text = stdout.strip()
    if not text:
        raise ValueError("empty claude output")
    try:
        data = json.loads(text)
    except ValueError:
        data = None
        for line in reversed(text.splitlines()):
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                data = json.loads(line)
                break
            except ValueError:
                continue
        if data is None:
            raise ValueError("claude output is not JSON")
    if not isinstance(data, dict):
        raise ValueError("claude output is not a JSON object")
    return data


def _structured_result(data: dict[str, Any]) -> dict[str, Any] | None:
    structured = data.get("structured_output")
    if isinstance(structured, dict):
        return structured
    raw = data.get("result")
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except ValueError:
            return None
        if isinstance(parsed, dict):
            return parsed
    return None


def _outcome(structured: dict[str, Any]) -> tuple[str | None, str]:
    """Read the optional rejected / input_required fields from a result."""
    rejected = structured.get("rejected")
    if isinstance(rejected, str) and rejected.strip():
        return "rejected", rejected.strip()
    if isinstance(rejected, dict):
        reason = rejected.get("reason")
        if isinstance(reason, str) and reason.strip():
            return "rejected", reason.strip()
        return "rejected", "任务被拒绝。"
    required = structured.get("input_required")
    if isinstance(required, str) and required.strip():
        return "input_required", required.strip()
    if isinstance(required, dict):
        question = required.get("question")
        if isinstance(question, str) and question.strip():
            return "input_required", question.strip()
        return "input_required", "需要补充信息后才能继续。"
    return None, ""


def _summary_text(role: Role, structured: dict[str, Any]) -> str:
    lines: list[str] = []
    headline = next(
        (
            str(structured[key])
            for key in role.headline_keys
            if structured.get(key) is not None
        ),
        "",
    )
    if headline:
        lines.append(f"结论：{headline}")
    summary = structured.get("summary")
    if isinstance(summary, str) and summary.strip():
        lines.append(summary.strip())
    for key, label in (
        ("findings", "findings"),
        ("risks", "风险"),
        ("tasks", "任务"),
        ("sources", "来源"),
        ("open_questions", "待确认"),
    ):
        value = structured.get(key)
        if isinstance(value, list) and value:
            lines.append(f"{label}：{len(value)} 条")
    return "\n".join(lines) or f"{role.name} 已完成。"


def run_task(
    args: argparse.Namespace,
    role: Role,
    store: TaskStore,
    task_id: str,
    text: str,
    session_id: str,
    resume: bool,
    metadata: dict[str, Any] | None = None,
) -> None:
    problem = _model_error(metadata, args)
    if problem is not None:
        # Never start a paid CLI for a request the bridge refuses.
        store.finish(
            task_id,
            state="TASK_STATE_FAILED",
            text=problem,
            metadata_updates={"errorCode": MODEL_ERROR_CODE},
        )
        return
    model = metadata.get("model") if isinstance(metadata, dict) else None
    env = _claude_env(args.claude_settings, role_config_dir(args, role))
    cmd = build_command(args, role, text, session_id, resume, model)
    if store.is_canceled(task_id):
        store.finish(
            task_id, state=TASK_STATE_CANCELED, text="任务已取消。"
        )
        return
    store.mark_working(task_id)
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(args.cwd),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
    except OSError as exc:
        store.finish(
            task_id,
            state="TASK_STATE_FAILED",
            text=f"{role.name} 启动失败：{exc}",
        )
        return
    store.attach_proc(task_id, proc)
    if store.is_canceled(task_id):
        _kill_group(proc)
        store.finish(
            task_id, state=TASK_STATE_CANCELED, text="任务已取消。"
        )
        return
    try:
        stdout, stderr = proc.communicate(timeout=args.timeout)
    except subprocess.TimeoutExpired:
        _kill_group(proc)
        store.finish(
            task_id,
            state="TASK_STATE_FAILED",
            text=f"{role.name} 超时（{args.timeout}s），已终止。",
        )
        return
    if store.is_canceled(task_id):
        store.finish(task_id, state="TASK_STATE_CANCELED", text="任务已取消。")
        return
    if proc.returncode != 0:
        tail = (stderr or "").strip()[-1200:]
        store.finish(
            task_id,
            state="TASK_STATE_FAILED",
            text=f"claude 退出码 {proc.returncode}。{tail}",
        )
        return
    try:
        data = _extract_result(stdout)
    except ValueError as exc:
        store.finish(
            task_id,
            state="TASK_STATE_FAILED",
            text=f"无法解析 claude 输出：{exc}",
        )
        return
    if data.get("is_error"):
        detail = data.get("result") or data.get("subtype") or "unknown"
        store.finish(
            task_id,
            state="TASK_STATE_FAILED",
            text=f"claude 报告错误：{detail}",
        )
        return
    structured = _structured_result(data)
    if structured is not None:
        outcome, detail = _outcome(structured)
        if outcome == "rejected":
            store.finish(
                task_id, state=TASK_STATE_REJECTED, text=f"已拒绝：{detail}"
            )
            return
        if outcome == "input_required":
            store.finish(
                task_id, state=TASK_STATE_INPUT_REQUIRED, text=detail
            )
            return
        artifact_text = json.dumps(structured, ensure_ascii=False, indent=2)
        message = _summary_text(role, structured)
        artifact = {
            "artifactId": str(uuid.uuid4()),
            "name": role.artifact_name,
            "parts": [
                {"text": artifact_text, "mediaType": role.media_type}
            ],
        }
    else:
        result_text = str(data.get("result") or "").strip() or "任务完成（无文本输出）。"
        message = result_text
        artifact = {
            "artifactId": str(uuid.uuid4()),
            "name": role.artifact_name,
            "parts": [{"text": result_text, "mediaType": "text/markdown"}],
        }
    cost = data.get("total_cost_usd")
    if cost is not None:
        message += f"\n成本：${cost}"
    store.finish(
        task_id,
        state="TASK_STATE_COMPLETED",
        text=message,
        artifact=artifact,
    )


class RoleServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler: type[BaseHTTPRequestHandler],
        *,
        args: argparse.Namespace,
        store: TaskStore,
        roles: dict[str, Role],
        auth_token: str | None = None,
        instance_lock: Any = None,
    ) -> None:
        super().__init__(server_address, handler)
        self.args = args
        self.store = store
        self.roles = roles
        self.auth_token = auth_token
        self.instance_lock = instance_lock
        self.run_locks = {slug: threading.Lock() for slug in roles}
        self._runners_lock = threading.Lock()
        self._runners: dict[str, threading.Thread] = {}

    def track_runner(self, task_id: str, thread: threading.Thread) -> None:
        with self._runners_lock:
            self._runners[task_id] = thread

    def forget_runner(self, task_id: str) -> None:
        with self._runners_lock:
            self._runners.pop(task_id, None)

    def close_tasks(self) -> None:
        """Stop any in-flight work owned by this bridge.

        Runners are canceled through the store first, then joined with one
        shared eight-second budget so main() cannot exit while a half-prepared
        CLI is still about to spawn.
        """
        self.store.shutdown()
        with self._runners_lock:
            runners = list(self._runners.values())
        deadline = time.monotonic() + 8.0
        for runner in runners:
            if not runner.is_alive():
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            runner.join(timeout=remaining)

    def server_close(self) -> None:
        try:
            super().server_close()
        finally:
            lock = self.instance_lock
            self.instance_lock = None
            release_state_lock(lock)


class Handler(BaseHTTPRequestHandler):
    server_version = "RoleA2A/0.2"
    server: RoleServer

    def log_message(self, format: str, *args: Any) -> None:
        sys.stdout.write("%s - %s\n" % (self.address_string(), format % args))
        sys.stdout.flush()

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("A2A-Version", A2A_VERSION)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_rpc_error(
        self, request_id: Any, code: int, message: str
    ) -> None:
        self._send_json(
            200,
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": code, "message": message},
            },
        )

    def _resolve(self) -> tuple[str | None, str | None]:
        path = urlsplit(self.path).path.rstrip("/")
        for slug in self.server.roles:
            if path == f"/{slug}/.well-known/agent-card.json":
                return slug, "card"
            if path == f"/{slug}/readyz":
                return slug, "readyz"
            if path == f"/{slug}":
                return slug, "rpc"
        return None, None

    def _authorized(self) -> bool:
        expected = self.server.auth_token
        if not expected:
            return True
        header = self.headers.get("Authorization", "")
        scheme, _, value = header.partition(" ")
        return (
            scheme.lower() == "bearer"
            and secrets.compare_digest(value.strip(), expected)
        )

    def _readiness(self, slug: str) -> dict[str, Any]:
        """Basic readiness; executor bridges override with real checks."""
        ready = slug in self.server.roles
        return {
            "agent": slug,
            "ready": ready,
            "checks": {"role": ready},
            "checkedAt": _now_iso(),
        }

    def _card(self, role: Role) -> dict[str, Any]:
        port = self.server.server_address[1]
        base = f"http://127.0.0.1:{port}/{role.slug}/"
        return {
            "name": role.name,
            "description": role.description,
            "version": "0.2.0",
            "supportedInterfaces": [
                {
                    "url": base,
                    "protocolBinding": "JSONRPC",
                    "protocolVersion": "1.0",
                }
            ],
            "capabilities": {"streaming": False, "pushNotifications": False},
            "defaultInputModes": ["text/plain"],
            "defaultOutputModes": ["text/plain", "application/json"],
            "skills": [
                {
                    "id": role.slug,
                    "name": role.name,
                    "description": role.description,
                    "tags": ["read-only", role.slug],
                }
            ],
        }

    def do_GET(self) -> None:  # noqa: N802
        slug, kind = self._resolve()
        if slug is not None and kind == "card":
            self._send_json(200, self._card(self.server.roles[slug]))
            return
        if slug is not None and kind == "readyz":
            self._send_json(200, self._readiness(slug))
            return
        self._send_json(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        if self.headers.get("Origin"):
            self._send_json(403, {"error": "browser origins are not allowed"})
            return
        content_type = self.headers.get("Content-Type", "")
        if not content_type.lower().startswith("application/json"):
            self._send_json(415, {"error": "content type must be application/json"})
            return
        if not self._authorized():
            self._send_json(401, {"error": "unauthorized"})
            return
        slug, kind = self._resolve()
        if slug is None or kind != "rpc":
            self._send_json(404, {"error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0 or length > 2_000_000:
            self._send_json(400, {"error": "invalid body length"})
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            self._send_json(
                400,
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": "parse error"},
                },
            )
            return
        if not isinstance(payload, dict):
            self._send_json(
                400,
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32600, "message": "invalid request"},
                },
            )
            return
        request_id = payload.get("id")
        method = payload.get("method")
        params = payload.get("params")
        if not isinstance(params, dict):
            params = {}
        try:
            result = self._dispatch(slug, method, params)
        except TaskNotFound as exc:
            self._send_rpc_error(
                request_id, CODE_TASK_NOT_FOUND, f"task not found: {exc}"
            )
            return
        except TaskNotCancelable as exc:
            self._send_rpc_error(
                request_id, CODE_TASK_NOT_CANCELABLE, str(exc)
            )
            return
        except PushNotSupported as exc:
            self._send_rpc_error(
                request_id, CODE_PUSH_NOT_SUPPORTED, str(exc)
            )
            return
        except UnsupportedOperation as exc:
            self._send_rpc_error(
                request_id, CODE_UNSUPPORTED_OPERATION, str(exc)
            )
            return
        except InvalidParams as exc:
            self._send_rpc_error(request_id, CODE_INVALID_PARAMS, str(exc))
            return
        except KeyError as exc:
            self._send_rpc_error(
                request_id, CODE_TASK_NOT_FOUND, f"task not found: {exc}"
            )
            return
        except ValueError as exc:
            self._send_rpc_error(request_id, CODE_INVALID_PARAMS, str(exc))
            return
        except Exception as exc:  # pragma: no cover - defensive
            self.log_message("dispatch error: %s", exc)
            self._send_rpc_error(request_id, CODE_INTERNAL, "internal error")
            return
        if result is None:
            self._send_json(
                200,
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {
                        "code": -32601,
                        "message": f"method not found: {method}",
                    },
                },
            )
            return
        self._send_json(
            200, {"jsonrpc": "2.0", "id": request_id, "result": result}
        )

    def _dispatch(
        self, slug: str, method: Any, params: dict[str, Any]
    ) -> dict[str, Any] | None:
        if method == "SendMessage":
            return self._send_message(slug, params)
        if method == "GetTask":
            return self._get_task(params)
        if method == "CancelTask":
            return self._cancel_task(params)
        # Pre-1.0 method names remain accepted for older clients.
        if method == "message/send":
            if "message" not in params and "parts" in params:
                params = {"message": params}
            response = self._send_message(slug, params)
            # 0.3 clients expect a bare Task (or Message) result.
            return response.get("task", response)
        if method == "tasks/get":
            return self._get_task(params)
        if method == "tasks/cancel":
            return self._cancel_task(params)
        return None

    def _send_message(self, slug: str, params: dict[str, Any]) -> dict[str, Any]:
        message = params.get("message")
        if not isinstance(message, dict):
            raise InvalidParams("message is required")
        role = message.get("role")
        if role not in (None, "ROLE_USER", "user"):
            raise InvalidParams("message.role must be ROLE_USER")
        text = _message_text(message)
        if not text:
            raise InvalidParams("message.parts must contain text")
        configuration = params.get("configuration")
        if not isinstance(configuration, dict):
            configuration = {}
        if configuration.get("taskPushNotificationConfig"):
            raise PushNotSupported("push notifications are not supported")
        return_immediately = (
            configuration.get("returnImmediately") is True
            or configuration.get("blocking") is False  # pre-1.0 spelling
        )
        message_id = message.get("messageId")
        if not isinstance(message_id, str) or not message_id:
            message_id = None
        message_task_id = message.get("taskId")
        if not isinstance(message_task_id, str) or not message_task_id:
            message_task_id = None
        message_context_id = message.get("contextId")
        if not isinstance(message_context_id, str) or not message_context_id:
            message_context_id = None
        metadata = message.get("metadata")
        if not isinstance(metadata, dict):
            metadata = None
        wait_timeout = self.server.args.timeout + 120

        # Idempotent retry: return the existing task without taking the run
        # lock or spawning another paid CLI process.
        if message_id:
            duplicate = self.server.store.duplicate(
                message_id,
                slug,
                task_id=message_task_id,
                context_id=message_context_id,
            )
            if duplicate is not None:
                if return_immediately:
                    return {"task": duplicate}
                return {
                    "task": self.server.store.wait(
                        duplicate["id"], wait_timeout
                    )
                }

        lock = self.server.run_locks[slug]
        if not lock.acquire(blocking=False):
            raise UnsupportedOperation(f"{slug} is busy")
        try:
            if message_task_id is not None:
                task, session_id, resume, duplicate = (
                    self.server.store.continue_task(
                        message_task_id,
                        slug,
                        text,
                        message_id,
                        metadata,
                    )
                )
            else:
                context_id = message_context_id or str(uuid.uuid4())
                task, session_id, resume, duplicate = self.server.store.create(
                    slug, context_id, text, message_id, metadata
                )
            prompt = self._prompt_for(slug, text, task=task)
            if not duplicate:
                stored_metadata = self.server.store.metadata(task["id"])
                thread = threading.Thread(
                    target=self._run_and_release,
                    args=(
                        slug,
                        task["id"],
                        prompt,
                        session_id,
                        resume,
                        stored_metadata,
                    ),
                    name=f"{slug}-{task['id'][:8]}",
                    daemon=True,
                )
                self.server.track_runner(task["id"], thread)
                thread.start()
        except Exception:
            lock.release()
            raise
        if duplicate:
            lock.release()
        if duplicate or return_immediately:
            return {"task": task}
        waited = self.server.store.wait(task["id"], wait_timeout)
        return {"task": waited}

    def _prompt_for(
        self, slug: str, text: str, task: dict[str, Any] | None = None
    ) -> str:
        original = _first_user_text(task) if task is not None else ""
        if original and len(task.get("history", [])) > 1:
            return (
                "这是同一任务的后续追问。\n"
                f"原始任务：{original}\n\n"
                f"用户补充：{text}\n\n"
                "（只读角色：不得修改任何文件；按给定 JSON Schema 输出。）"
            )
        return (
            f"任务：{text}\n\n"
            "（只读角色：不得修改任何文件；按给定 JSON Schema 输出。）"
        )

    def _run_and_release(
        self,
        slug: str,
        task_id: str,
        prompt: str,
        session_id: str,
        resume: bool,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        try:
            run_task(
                self.server.args,
                self.server.roles[slug],
                self.server.store,
                task_id,
                prompt,
                session_id,
                resume,
                metadata,
            )
        finally:
            self.server.forget_runner(task_id)
            self.server.run_locks[slug].release()

    def _get_task(self, params: dict[str, Any]) -> dict[str, Any]:
        task_id = params.get("id")
        if not isinstance(task_id, str) or not task_id:
            raise InvalidParams("id is required")
        task = self.server.store.snapshot(task_id)
        _apply_history_length(task, params.get("historyLength"))
        return task

    def _cancel_task(self, params: dict[str, Any]) -> dict[str, Any]:
        task_id = params.get("id")
        if not isinstance(task_id, str) or not task_id:
            raise InvalidParams("id is required")
        return self.server.store.cancel(task_id)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument(
        "--roles",
        default=",".join(ROLES),
        help="Comma-separated role slugs to serve (default: all).",
    )
    parser.add_argument("--cwd", default=os.getcwd())
    parser.add_argument("--add-dir", action="append", default=[])
    parser.add_argument(
        "--budget",
        type=float,
        default=None,
        help="Override every role's USD budget (default: per-role).",
    )
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT)
    parser.add_argument("--claude-bin", default=shutil.which("claude") or "claude")
    parser.add_argument(
        "--models",
        default="",
        help="Comma-separated model ids a task may request via metadata.model "
             "(default: any well-formed id).",
    )
    parser.add_argument("--claude-settings", default=str(DEFAULT_SETTINGS))
    parser.add_argument("--config-dir", default=str(DEFAULT_CONFIG_DIR))
    parser.add_argument("--state-dir", default=str(DEFAULT_STATE_DIR))
    parser.add_argument(
        "--token-file",
        default=None,
        help="Require this bearer token (from the file) on JSON-RPC calls.",
    )
    return parser


def build_server(args: argparse.Namespace) -> RoleServer:
    args.cwd = Path(args.cwd).expanduser()
    args.add_dir = [Path(item).expanduser() for item in args.add_dir]
    args.claude_settings = Path(args.claude_settings).expanduser()
    args.config_dir = Path(args.config_dir).expanduser()
    args.state_dir = Path(args.state_dir).expanduser()
    args.config_dir.mkdir(parents=True, exist_ok=True)
    args.state_dir.mkdir(parents=True, exist_ok=True)
    instance_lock = acquire_state_lock(args.state_dir)
    try:
        selected: dict[str, Role] = {}
        for slug in str(args.roles).split(","):
            slug = slug.strip()
            if not slug:
                continue
            if slug not in ROLES:
                raise SystemExit(f"unknown role: {slug}")
            selected[slug] = ROLES[slug]
        if not selected:
            raise SystemExit("no roles selected")
        store = TaskStore(args.state_dir)
        auth_token: str | None = None
        if getattr(args, "token_file", None):
            token_path = Path(args.token_file).expanduser()
            auth_token = token_path.read_text(encoding="utf-8").strip()
            if not auth_token:
                raise SystemExit(f"token file is empty: {token_path}")
        server = RoleServer(
            (args.host, args.port),
            Handler,
            args=args,
            store=store,
            roles=selected,
            auth_token=auth_token,
            instance_lock=instance_lock,
        )
    except BaseException:
        release_state_lock(instance_lock)
        raise
    return server


def main() -> None:
    args = build_parser().parse_args()
    server = build_server(args)
    port = server.server_address[1]
    print(
        f"role-a2a listening on http://127.0.0.1:{port}/ "
        f"roles={','.join(server.roles)} (cwd={args.cwd})",
        flush=True,
    )
    def _stop(signum: int, frame: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.close_tasks()
        server.server_close()


if __name__ == "__main__":
    main()
