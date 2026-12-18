"""Configuration loading for the superagent app.

The config file is TOML and lives at ``~/.config/superagent/config.toml`` by
default.  It is created from ``config.example.toml`` on first use, with a
generated API token and mode 0600.
"""

from __future__ import annotations

import re
import secrets
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
DEFAULT_DATA_DIR = "~/Library/Application Support/Superagent"
DEFAULT_PORT = 7801

_TOKEN_LINE = re.compile(r"(?m)^\s*api_token\s*=\s*.*$")
_SERVER_SECTION = re.compile(r"(?m)^\s*\[server\]\s*$")


@dataclass(frozen=True)
class AgentConfig:
    id: str
    name: str
    kind: str
    protocol: str
    endpoint: str | None = None
    auth_type: str = "none"
    auth_ref: str | None = None
    parent_id: str | None = None
    timeout_seconds: int = 300
    # ``position`` nodes are drawn in the org chart.  Registry agents that are
    # not positions (e.g. a single Claude Code endpoint shared by positions)
    # are still callable, but never appear as org nodes.
    is_position: bool = True
    # ``bindable`` agents appear in the position-chat agent selector.
    bindable: bool = False
    # Default agent for a position's conversation.  ``None`` means itself.
    default_agent: str | None = None
    # Project leads a department position talks to.  When set, the position
    # keeps one separate conversation per lead instead of a single one.
    chat_leads: tuple[str, ...] = ()
    # Model ids a caller may choose for this agent.  Empty means the agent's
    # model is fixed and a request must not name one.
    models: tuple[str, ...] = ()
    # 部门是职位但不可对话：左侧栏只渲染成标题，/api/positions 不返回它。
    chattable: bool = True
    # 只用于对话的岗位不接受任务派发。
    dispatchable: bool = True
    # 固定绑定的职位不能在界面上换智能体。
    fixed: bool = False
    # 仅分组职位使用：``"approvals"`` 表示这个部门是 L2 权限批复入口。
    entry: str | None = None


@dataclass(frozen=True)
class EdgeConfig:
    from_id: str
    to_id: str
    label: str
    variant: str = "solid"


@dataclass(frozen=True)
class Settings:
    config_path: Path
    host: str
    port: int
    api_token: str
    data_dir: Path
    db_path: Path
    artifacts_dir: Path
    frontend_dist: Path
    agents: tuple[AgentConfig, ...]
    edges: tuple[EdgeConfig, ...]
    secrets: Mapping[str, str]
    # How long a pending permission card waits for the boss before it is
    # treated as a rejection.  ``0`` keeps cards open for as long as they
    # have been, which is what the records written before v11 expect.
    permission_deadline_seconds: int = 180
    # Whether task rows live in per-project database files (v9: 「每项目一个
    # 独立库（A/B/C 物理隔离，互不可见）」).  Off keeps everything in the
    # main ``app.db``, which is what every pre-v9 record expects.
    task_shards: bool = False
    # Directory holding one SQLite file per project when shards are on.
    shard_dir: Path = Path()


def default_config_path() -> Path:
    return Path.home() / ".config" / "superagent" / "config.toml"


def _set_api_token(text: str, token: str) -> str:
    """Return *text* with its ``api_token`` set to *token*."""
    line = f'api_token = "{token}"'
    if _TOKEN_LINE.search(text):
        return _TOKEN_LINE.sub(line, text, count=1)
    if _SERVER_SECTION.search(text):
        return _SERVER_SECTION.sub(f"[server]\n{line}", text, count=1)
    return f"[server]\n{line}\n\n{text}"


def ensure_default_config(path: Path) -> None:
    """Create *path* from the example config with a fresh API token, mode 0600."""
    path = Path(path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    example = Path(__file__).resolve().parents[1] / "config.example.toml"
    template = example.read_text(encoding="utf-8")
    path.write_text(_set_api_token(template, secrets.token_urlsafe(32)), encoding="utf-8")
    path.chmod(0o600)


def _optional_str(table: Mapping[str, Any], key: str) -> str | None:
    value = table.get(key)
    return None if value is None else str(value)


def _parse_string_list(table: Mapping[str, Any], key: str) -> tuple[str, ...]:
    """Return a list-of-strings option, rejecting anything else."""
    value = table.get(key)
    if value is None:
        return ()
    if not isinstance(value, list) or not all(
        isinstance(item, str) and item for item in value
    ):
        raise ValueError(f"agent.{key} must be a list of non-empty strings")
    return tuple(value)


VALID_ENTRIES = ("approvals",)


def _parse_entry(table: Mapping[str, Any]) -> str | None:
    """Return a validated ``entry`` option, rejecting unknown values."""
    value = table.get("entry")
    if value is None:
        return None
    text = str(value)
    if text not in VALID_ENTRIES:
        raise ValueError(
            f"agent.entry must be one of {VALID_ENTRIES}, got {text!r}"
        )
    return text


def _parse_agent(table: Mapping[str, Any]) -> AgentConfig:
    try:
        return AgentConfig(
            id=str(table["id"]),
            name=str(table["name"]),
            kind=str(table["kind"]),
            protocol=str(table["protocol"]),
            endpoint=_optional_str(table, "endpoint"),
            auth_type=str(table.get("auth_type", "none")),
            auth_ref=_optional_str(table, "auth_ref"),
            parent_id=_optional_str(table, "parent_id"),
            # Hard cap: a single task can never hold the global dispatch slot
            # for more than an hour, whatever the config asks for.
            timeout_seconds=max(
                1, min(int(table.get("timeout_seconds", 300)), 3600)
            ),
            is_position=bool(table.get("position", True)),
            bindable=bool(table.get("bindable", False)),
            default_agent=_optional_str(table, "default_agent"),
            chat_leads=_parse_string_list(table, "chat_leads"),
            models=_parse_string_list(table, "models"),
            chattable=bool(table.get("chattable", True)),
            dispatchable=bool(table.get("dispatchable", True)),
            fixed=bool(table.get("fixed", False)),
            entry=_parse_entry(table),
        )
    except KeyError as exc:
        raise ValueError(f"agent is missing required field {exc.args[0]!r}") from exc


def _parse_edge(table: Mapping[str, Any]) -> EdgeConfig:
    try:
        return EdgeConfig(
            from_id=str(table["from"]),
            to_id=str(table["to"]),
            label=str(table["label"]),
            variant=str(table.get("variant", "solid")),
        )
    except KeyError as exc:
        raise ValueError(f"edge is missing required field {exc.args[0]!r}") from exc


def _parse(path: Path, text: str) -> Settings:
    data = tomllib.loads(text)
    server = data.get("server", {})
    host = str(server.get("host", "127.0.0.1"))
    if host not in LOOPBACK_HOSTS:
        raise ValueError(f"server.host must be loopback, got {host!r}")
    storage = data.get("storage", {})
    data_dir = Path(str(storage.get("data_dir", DEFAULT_DATA_DIR))).expanduser()
    secrets_table = data.get("secrets", {})
    permissions = data.get("permissions", {})
    shard_dir = data_dir / "shards"
    if storage.get("shard_dir"):
        shard_dir = Path(str(storage["shard_dir"])).expanduser()
    return Settings(
        config_path=path,
        host=host,
        port=int(server.get("port", DEFAULT_PORT)),
        api_token=str(server.get("api_token") or ""),
        data_dir=data_dir,
        db_path=data_dir / "app.db",
        artifacts_dir=data_dir / "artifacts",
        frontend_dist=Path(__file__).resolve().parents[2] / "frontend" / "dist",
        agents=tuple(_parse_agent(item) for item in data.get("agents", [])),
        edges=tuple(_parse_edge(item) for item in data.get("edges", [])),
        secrets=MappingProxyType({str(k): str(v) for k, v in secrets_table.items()}),
        permission_deadline_seconds=max(
            0,
            min(int(permissions.get("deadline_seconds", 180)), 86_400),
        ),
        task_shards=bool(storage.get("task_shards", False)),
        shard_dir=shard_dir,
    )


def load_settings(path: Path | None = None) -> Settings:
    """Load settings, creating the config (and API token) when needed."""
    config_path = Path(path).expanduser() if path is not None else default_config_path()
    if not config_path.exists():
        ensure_default_config(config_path)
    text = config_path.read_text(encoding="utf-8")
    data = tomllib.loads(text)
    api_token = str(data.get("server", {}).get("api_token") or "")
    if not api_token:
        api_token = secrets.token_urlsafe(32)
        config_path.write_text(_set_api_token(text, api_token), encoding="utf-8")
        config_path.chmod(0o600)
        text = config_path.read_text(encoding="utf-8")
    return _parse(config_path, text)
