"""Shared pytest fixtures and helpers for backend tests."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fake_peer import FakePeer

from app.config import load_settings


@pytest.fixture
def fake_peer() -> Iterator[FakePeer]:
    """Run a fake A2A peer on a free loopback port for the test duration."""
    peer = FakePeer().start()
    try:
        yield peer
    finally:
        peer.stop()


def settings_with_fake_peer(
    tmp_path: Path,
    endpoint: str,
    timeout_seconds: int = 300,
):
    """Write a config with one ``hermes`` a2a agent and load it."""
    cfg = tmp_path / "config.toml"
    cfg.write_text(f"""
[server]
host = "127.0.0.1"
port = 7801
[storage]
data_dir = "{tmp_path / 'data'}"
[[agents]]
id = "hermes"
name = "Hermes"
kind = "agent"
protocol = "a2a"
endpoint = "{endpoint}"
auth_type = "none"
timeout_seconds = {timeout_seconds}
[[edges]]
from = "boss"
to = "hermes"
label = "派发"
variant = "solid"
""")
    return load_settings(cfg)
