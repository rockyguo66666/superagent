"""One-command install: a fresh machine gets credentials, config and plists.

The repository ships a template config and plist templates; ``app.install``
turns them into a runnable installation.  These tests pin the parts that a
fresh machine depends on:

* ``prepare`` creates the bridge token, creates the config, and makes the
  config's ``[secrets].bridge_token`` equal to the file the bridges read —
  without that shared value every call from the app to the bridges is a 401.
* ``render_templates`` substitutes this machine's paths into the plists so
  no absolute path is baked into the repository.
* The example config is the full organization (boss + CEO + departments +
  projects + executor pool), not a two-node stub.
"""

from __future__ import annotations

import shutil
import stat
from pathlib import Path

from app import install
from app.config import load_settings

BACKEND_DIR = Path(__file__).resolve().parents[1]
EXAMPLE_CONFIG = BACKEND_DIR / "config.example.toml"
TEMPLATE_DIR = BACKEND_DIR.parent / "deploy"


def test_prepare_creates_a_token_and_config_a_new_machine_can_start_with(
    tmp_path: Path,
):
    config_path = tmp_path / "config" / "config.toml"
    data_dir = tmp_path / "data"

    result = install.prepare(config_path, data_dir)

    assert result["config_created"] is True
    assert result["token_created"] is True
    assert config_path.is_file()
    assert stat.S_IMODE(config_path.stat().st_mode) == 0o600
    token_file = data_dir / "bridge-token"
    assert token_file.is_file()
    assert stat.S_IMODE(token_file.stat().st_mode) == 0o600
    token = token_file.read_text(encoding="utf-8").strip()
    assert len(token) >= 32
    # The config and the bridge read the same value, so the app's calls and
    # the bridges' expectation cannot drift apart.
    assert f'bridge_token = "{token}"' in config_path.read_text(encoding="utf-8")
    # The config must parse: a broken template would fail right here.
    settings = load_settings(config_path)
    assert settings.api_token
    assert "bridge_token" in settings.secrets


def test_prepare_keeps_tokens_that_already_exist(tmp_path: Path):
    config_path = tmp_path / "config.toml"
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True)
    token_file = data_dir / "bridge-token"
    token_file.write_text("token-from-earlier-install\n", encoding="utf-8")
    config_path.write_text(
        EXAMPLE_CONFIG.read_text(encoding="utf-8").replace(
            'bridge_token = ""', 'bridge_token = "stale-value"'
        ),
        encoding="utf-8",
    )

    result = install.prepare(config_path, data_dir)

    # Re-running prepare must not rotate the token out from under a running
    # bridge; it only repairs the config to match the file on disk.
    assert result["token_created"] is False
    assert result["config_created"] is False
    assert token_file.read_text(encoding="utf-8").strip() == (
        "token-from-earlier-install"
    )
    assert 'bridge_token = "token-from-earlier-install"' in (
        config_path.read_text(encoding="utf-8")
    )


def test_render_templates_substitutes_this_machines_paths(tmp_path: Path):
    home = Path("/Users/someone")
    repo_dir = Path("/Users/someone/apps/superagent")
    python_bin = repo_dir / "backend" / ".venv" / "bin" / "python"
    log_dir = home / "Library" / "Logs"

    written = install.render_templates(
        TEMPLATE_DIR,
        tmp_path,
        home=home,
        repo_dir=repo_dir,
        python_bin=python_bin,
        log_dir=log_dir,
    )

    names = sorted(path.name for path in written)
    assert names == [
        "com.superagent.app.plist",
        "com.superagent.cli-bridge.plist",
        "com.superagent.role-bridge.plist",
    ]
    for path in written:
        text = path.read_text(encoding="utf-8")
        # Every placeholder resolved; no machine-specific path survived.
        assert "@@" not in text
        assert "rockyguo" not in text
        assert str(repo_dir) in text
    role = (tmp_path / "com.superagent.role-bridge.plist").read_text(
        encoding="utf-8"
    )
    assert str(python_bin) in role
    assert str(repo_dir / "bridge" / "role_a2a.py") in role
    assert str(home / "Library" / "Application Support" / "Superagent"
               / "bridge-token") in role
    app = (tmp_path / "com.superagent.app.plist").read_text(encoding="utf-8")
    assert str(repo_dir / "backend") in app
    assert str(log_dir / "superagent-app.log") in app


def test_example_config_is_the_full_org_not_a_stub(tmp_path: Path):
    copy = tmp_path / "config.toml"
    shutil.copyfile(EXAMPLE_CONFIG, copy)

    settings = load_settings(copy)

    ids = {agent.id for agent in settings.agents}
    # The default org is the full facility: CEO, departments, projects,
    # their conversation positions, and the executor pool.
    assert {"boss", "hermes", "admin", "lead-a", "strategy", "qa", "risk"} <= ids
    assert {"consultant-a", "verifier-a", "dsh", "codex", "opencode"} <= ids
    assert len(settings.agents) >= 19
    assert len(settings.edges) >= 23
    # No template token is committed; the installer generates one.
    template = EXAMPLE_CONFIG.read_text(encoding="utf-8")
    assert 'api_token = ""' in template
    # Every endpoint is this machine's loopback bridges or the optional
    # external CEO override documented in a comment.
    for agent in settings.agents:
        if agent.endpoint:
            assert agent.endpoint.startswith("http://127.0.0.1:"), agent.id
