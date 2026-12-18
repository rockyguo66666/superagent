"""Single-instance flock guard."""

from __future__ import annotations

import pytest
from conftest import settings_with_fake_peer

from app.main import acquire_instance_lock, release_instance_lock


def test_second_instance_is_rejected_until_release(tmp_path):
    settings = settings_with_fake_peer(tmp_path, "http://127.0.0.1:1")
    first = acquire_instance_lock(settings)
    try:
        assert (settings.data_dir / "app.lock").is_file()
        with pytest.raises(RuntimeError):
            acquire_instance_lock(settings)
    finally:
        release_instance_lock(first)

    again = acquire_instance_lock(settings)
    release_instance_lock(again)
