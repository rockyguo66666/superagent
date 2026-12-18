import stat
from pathlib import Path

import pytest

from app.config import ensure_default_config, load_settings


def test_load_settings_reads_agents_and_generates_token(tmp_path: Path):
    cfg = tmp_path / "config.toml"
    cfg.write_text(f"""
[server]
host = "127.0.0.1"
port = 7801

[storage]
data_dir = "{tmp_path / 'data'}"

[[agents]]
id = "boss"
name = "老板"
kind = "human"
protocol = "none"
auth_type = "none"

[[agents]]
id = "hermes"
name = "Hermes"
kind = "agent"
protocol = "a2a"
endpoint = "http://127.0.0.1:9900"
auth_type = "none"
timeout_seconds = 300

[[edges]]
from = "boss"
to = "hermes"
label = "派发"
variant = "solid"
""")
    s = load_settings(cfg)
    assert s.host == "127.0.0.1"
    assert s.port == 7801
    assert len(s.api_token) >= 32
    assert s.db_path == tmp_path / "data" / "app.db"
    assert s.artifacts_dir == tmp_path / "data" / "artifacts"
    assert [a.id for a in s.agents] == ["boss", "hermes"]
    assert s.agents[1].timeout_seconds == 300
    assert s.agents[1].is_position is True
    assert s.agents[1].bindable is False
    assert s.agents[1].default_agent is None


def test_parses_registry_flags(tmp_path: Path):
    cfg = tmp_path / "config.toml"
    cfg.write_text(f"""
[server]
host = "127.0.0.1"
port = 7801
[storage]
data_dir = "{tmp_path / 'data'}"
[[agents]]
id = "lead-a"
name = "项目负责人 A"
kind = "agent"
protocol = "a2a"
endpoint = "http://127.0.0.1:9901/lead-a"
default_agent = "claude"
[[agents]]
id = "claude"
name = "Claude Code"
kind = "agent"
protocol = "a2a"
endpoint = "http://127.0.0.1:9901/claude"
position = false
bindable = true
""")
    s = load_settings(cfg)
    lead, claude = s.agents
    assert lead.is_position is True
    assert lead.bindable is False
    assert lead.default_agent == "claude"
    assert lead.chat_leads == ()
    assert claude.is_position is False
    assert claude.bindable is True


def test_parses_chat_leads(tmp_path: Path):
    """``chat_leads`` scopes a position's conversation per project lead."""
    cfg = tmp_path / "config.toml"
    cfg.write_text(f"""
[server]
host = "127.0.0.1"
port = 7801
[storage]
data_dir = "{tmp_path / 'data'}"
[[agents]]
id = "strategy"
name = "战略咨询部"
kind = "agent"
protocol = "a2a"
endpoint = "http://127.0.0.1:9901/strategy"
chat_leads = ["lead-a", "lead-b"]
""")
    s = load_settings(cfg)
    assert s.agents[0].chat_leads == ("lead-a", "lead-b")


def test_chat_leads_rejects_non_list(tmp_path: Path):
    cfg = tmp_path / "config.toml"
    cfg.write_text(f"""
[server]
host = "127.0.0.1"
port = 7801
[storage]
data_dir = "{tmp_path / 'data'}"
[[agents]]
id = "strategy"
name = "战略咨询部"
kind = "agent"
protocol = "a2a"
endpoint = "http://127.0.0.1:9901/strategy"
chat_leads = "lead-a"
""")
    with pytest.raises(ValueError):
        load_settings(cfg)

def test_parses_models(tmp_path: Path):
    """``models`` is the whitelist a caller may pick from for this agent."""
    cfg = tmp_path / "config.toml"
    cfg.write_text(f"""
[server]
host = "127.0.0.1"
port = 7801
[storage]
data_dir = "{tmp_path / 'data'}"
[[agents]]
id = "claude"
name = "Claude Code"
kind = "agent"
protocol = "a2a"
endpoint = "http://127.0.0.1:9901/claude"
models = ["workbuddy/minimax-m4", "workbuddy/deepseek-v4.1-flash"]
[[agents]]
id = "dsh"
name = "DSH"
kind = "agent"
protocol = "a2a"
endpoint = "http://127.0.0.1:9902/dsh"
""")
    s = load_settings(cfg)
    assert s.agents[0].models == (
        "workbuddy/minimax-m4",
        "workbuddy/deepseek-v4.1-flash",
    )
    # No whitelist means the agent's model is fixed.
    assert s.agents[1].models == ()


def test_models_rejects_non_list(tmp_path: Path):
    cfg = tmp_path / "config.toml"
    cfg.write_text(f"""
[server]
host = "127.0.0.1"
port = 7801
[storage]
data_dir = "{tmp_path / 'data'}"
[[agents]]
id = "claude"
name = "Claude Code"
kind = "agent"
protocol = "a2a"
endpoint = "http://127.0.0.1:9901/claude"
models = "workbuddy/minimax-m4"
""")
    with pytest.raises(ValueError):
        load_settings(cfg)


def test_rejects_non_loopback_host(tmp_path: Path):
    cfg = tmp_path / "config.toml"
    cfg.write_text(f"""
[server]
host = "0.0.0.0"
port = 7801
[storage]
data_dir = "{tmp_path / 'data'}"
""")
    import pytest
    with pytest.raises(ValueError):
        load_settings(cfg)

def test_default_config_is_private(tmp_path: Path):
    p = tmp_path / "config.toml"
    ensure_default_config(p)
    assert stat.S_IMODE(p.stat().st_mode) == 0o600
    assert "api_token" in p.read_text()


def test_agent_parses_chattable_dispatchable_fixed_and_entry(tmp_path):
    cfg = tmp_path / "config.toml"
    cfg.write_text("""
[server]
host = "127.0.0.1"
port = 7801
[storage]
data_dir = "/tmp/x"
[[agents]]
id = "risk"
name = "危险评定部"
kind = "agent"
protocol = "a2a"
endpoint = "http://127.0.0.1:9901/risk"
chattable = false
entry = "approvals"
[[agents]]
id = "consultant-a"
name = "咨询官 · 项目 A"
kind = "agent"
protocol = "a2a"
endpoint = "http://127.0.0.1:9901/consultant-a"
fixed = true
dispatchable = false
""")
    settings = load_settings(cfg)
    by_id = {agent.id: agent for agent in settings.agents}
    assert by_id["risk"].chattable is False
    assert by_id["risk"].entry == "approvals"
    assert by_id["risk"].dispatchable is True
    assert by_id["consultant-a"].fixed is True
    assert by_id["consultant-a"].dispatchable is False
    assert by_id["consultant-a"].chattable is True


def test_agent_rejects_unknown_entry(tmp_path):
    cfg = tmp_path / "config.toml"
    cfg.write_text("""
[server]
host = "127.0.0.1"
port = 7801
[storage]
data_dir = "/tmp/x"
[[agents]]
id = "qa"
name = "质量保障部"
kind = "agent"
protocol = "none"
entry = "chat"
""")
    with pytest.raises(ValueError, match="entry"):
        load_settings(cfg)
