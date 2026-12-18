import base64
import json
from pathlib import Path

import httpx
import pytest
from conftest import settings_with_fake_peer

from app.a2a_client import A2AClient
from app.artifacts import (
    ArtifactTooLarge,
    artifact_path,
    list_artifacts,
    sanitize_filename,
    store_artifacts,
)
from app.db import connect, init_db
from app.events import EventBus
from app.main import create_app
from app.org import seed_org
from app.tasks import create_task, dispatch_once, get_task_detail


def _setup(tmp_path, endpoint="http://127.0.0.1:1"):
    s = settings_with_fake_peer(tmp_path, endpoint)
    conn = connect(s.db_path)
    init_db(conn)
    seed_org(conn, s)
    return s, conn


def _task(conn, bus=None):
    return create_task(
        conn,
        bus or EventBus(),
        title="t",
        description="",
        assignee_id="hermes",
    )


def test_store_text_raw_and_url(tmp_path):
    s, conn = _setup(tmp_path)
    task = _task(conn)
    ids = store_artifacts(conn, s, task["id"], [
        {"artifactId": "a1", "parts": [{"text": "hello", "mediaType": "text/plain"}]},
        {"artifactId": "a2", "parts": [{"raw": "aGVsbG8=", "filename": "hi.bin"}]},
        {"artifactId": "a3", "parts": [{"url": "http://example.com/x", "filename": "x"}]},
    ])
    arts = list_artifacts(conn, task["id"])
    assert Path(arts[0]["path"]).read_text() == "hello"
    assert Path(arts[1]["path"]).read_bytes() == b"hello"
    assert arts[2]["url"] == "http://example.com/x"
    assert arts[2]["path"] is None
    assert len(ids) == 3


def test_reject_oversized_raw(tmp_path):
    s, conn = _setup(tmp_path)
    task = _task(conn)
    payload = base64.b64encode(b"x" * (25 * 1024 * 1024 + 1)).decode()
    with pytest.raises(ArtifactTooLarge):
        store_artifacts(conn, s, task["id"],
                        [{"artifactId": "a", "parts": [{"raw": payload}]}])


def test_filename_traversal_is_sanitized():
    assert ".." not in sanitize_filename("../../etc/passwd")
    assert "/" not in sanitize_filename("../../etc/passwd")


def test_sanitize_filename_edge_cases():
    assert sanitize_filename("") == "artifact"
    assert sanitize_filename("..") == "artifact"
    assert sanitize_filename("...") == "artifact"
    assert sanitize_filename("../../etc/passwd") == "passwd"
    assert sanitize_filename("..\\..\\windows.txt") == "windows.txt"
    assert "\\" not in sanitize_filename("a\\b.bin")
    assert sanitize_filename("report\x00\x01.txt") == "report.txt"
    assert ".." not in sanitize_filename("a..b.txt")
    capped = sanitize_filename("x" * 5000 + ".txt")
    assert len(capped) <= 120
    assert capped.endswith(".txt")


def test_data_part_is_written_as_json(tmp_path):
    s, conn = _setup(tmp_path)
    task = _task(conn)
    store_artifacts(conn, s, task["id"], [
        {
            "artifactId": "d1",
            "name": "payload",
            "parts": [
                {"data": {"a": 1, "b": "中文"}, "mediaType": "application/x-custom"}
            ],
        },
        {"artifactId": "d2", "parts": [{"data": [1, 2, 3]}]},
    ])
    arts = list_artifacts(conn, task["id"])
    assert arts[0]["name"] == "payload.json"
    assert arts[0]["media_type"] == "application/x-custom"
    assert json.loads(Path(arts[0]["path"]).read_text()) == {
        "a": 1,
        "b": "中文",
    }
    assert arts[1]["name"] == "d2.json"
    assert arts[1]["media_type"] == "application/json"
    assert json.loads(Path(arts[1]["path"]).read_text()) == [1, 2, 3]


def test_text_suffix_and_name_precedence(tmp_path):
    s, conn = _setup(tmp_path)
    task = _task(conn)
    store_artifacts(conn, s, task["id"], [
        {
            "artifactId": "a1",
            "name": "artifact-name",
            "parts": [
                {"text": "hi", "filename": "notes.md"},
                {"text": "again"},
                {},
                {"unknown": "x"},
                {"text": ""},
                "not-a-part",
            ],
        },
        {"artifactId": "a2", "parts": [{"text": "still"}]},
    ])
    arts = list_artifacts(conn, task["id"])
    assert [a["name"] for a in arts] == [
        "notes.md",
        "artifact-name.txt",
        "a2.txt",
    ]
    assert len(arts) == 3


def test_raw_and_url_aliases(tmp_path):
    s, conn = _setup(tmp_path)
    task = _task(conn)
    store_artifacts(conn, s, task["id"], [
        {
            "artifactId": "raw",
            "parts": [
                {"fileWithBytes": "aGk=", "filename": "alias.bin"}
            ],
        },
        {
            "artifactId": "url",
            "parts": [
                {
                    "fileWithUri": "https://example.com/y",
                    "filename": "y.bin",
                    "mediaType": "application/pdf",
                }
            ],
        },
    ])
    arts = list_artifacts(conn, task["id"])
    assert Path(arts[0]["path"]).read_bytes() == b"hi"
    assert arts[0]["media_type"] == "application/octet-stream"
    assert arts[1]["url"] == "https://example.com/y"
    assert arts[1]["path"] is None
    assert arts[1]["size"] == 0
    assert arts[1]["media_type"] == "application/pdf"


def test_invalid_base64_raises_without_writing(tmp_path):
    s, conn = _setup(tmp_path)
    task = _task(conn)
    with pytest.raises(ValueError):
        store_artifacts(
            conn,
            s,
            task["id"],
            [{"artifactId": "bad", "parts": [{"raw": "not base64!!!"}]}],
        )
    assert list_artifacts(conn, task["id"]) == []
    files = (
        [p for p in s.artifacts_dir.rglob("*") if p.is_file()]
        if s.artifacts_dir.exists()
        else []
    )
    assert files == []


def test_artifact_path_rejects_missing_foreign_and_unsafe(tmp_path):
    s, conn = _setup(tmp_path)
    task = _task(conn)
    ids = store_artifacts(
        conn,
        s,
        task["id"],
        [{"artifactId": "local", "parts": [{"text": "hello"}]}],
    )
    assert artifact_path(conn, s, task["id"], ids[0]) is not None
    assert artifact_path(conn, s, task["id"], "missing") is None

    other = _task(conn)
    assert artifact_path(conn, s, other["id"], ids[0]) is None

    outside = tmp_path / "outside.txt"
    outside.write_text("secret")
    with conn:
        conn.execute(
            "UPDATE artifacts SET path = ? WHERE id = ?",
            (str(outside), ids[0]),
        )
    assert artifact_path(conn, s, task["id"], ids[0]) is None

    with conn:
        conn.execute(
            "UPDATE artifacts SET path = ? WHERE id = ?",
            (str(s.artifacts_dir / "does-not-exist.bin"), ids[0]),
        )
    assert artifact_path(conn, s, task["id"], ids[0]) is None


async def test_dispatch_persists_artifact(tmp_path, fake_peer):
    fake_peer.mode = "completed"
    s = settings_with_fake_peer(tmp_path, fake_peer.url)
    conn = connect(s.db_path); init_db(conn); seed_org(conn, s)
    bus = EventBus()
    task = create_task(conn, bus, title="ping", description="",
                       assignee_id="hermes")
    await dispatch_once(conn, s, A2AClient(), bus)
    detail = get_task_detail(conn, task["id"])
    assert detail["artifacts"][0]["name"]
    assert detail["artifacts"][0]["path"] is not None


async def test_dispatch_polls_terminal_artifacts_and_merges(
    tmp_path, fake_peer
):
    """Non-blocking peers may only surface artifacts in the terminal GetTask.

    The artifact from the initial SendMessage reply and the one from the
    terminal poll are merged keyed by ``artifactId`` (no duplicate row) and
    stored before the task is finished, so both are downloadable.
    """
    fake_peer.mode = "slow"
    shared = {
        "artifactId": "shared-1",
        "name": "shared.txt",
        "parts": [{"text": "shared body"}],
    }
    fake_peer.send_artifacts = [shared]
    fake_peer.get_response = {
        "task": {
            "id": "peer-task-1",
            "contextId": "ctx",
            "status": {"state": "TASK_STATE_COMPLETED"},
            "artifacts": [
                {
                    "artifactId": "shared-1",
                    "name": "shared.txt",
                    "parts": [{"text": "shared body"}],
                },
                {
                    "artifactId": "late-1",
                    "name": "late.txt",
                    "parts": [{"text": "late artifact"}],
                },
            ],
        }
    }
    s = settings_with_fake_peer(tmp_path, fake_peer.url)
    conn = connect(s.db_path)
    init_db(conn)
    seed_org(conn, s)
    bus = EventBus()
    task = create_task(
        conn, bus, title="poll", description="", assignee_id="hermes"
    )

    assert (
        await dispatch_once(
            conn, s, A2AClient(), bus, poll_interval=0.01
        )
        is True
    )

    detail = get_task_detail(conn, task["id"])
    assert detail["task"]["state"] == "completed"
    assert [a["name"] for a in detail["artifacts"]] == [
        "shared.txt",
        "late.txt",
    ]
    late = detail["artifacts"][1]
    assert Path(late["path"]).read_text() == "late artifact"

    app = create_app(s)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1:7801",
    ) as c:
        await c.get("/")
        response = await c.get(
            f"/api/tasks/{task['id']}/artifacts/{late['id']}"
        )
        assert response.status_code == 200
        assert response.content == b"late artifact"


async def test_dispatch_artifact_failure_marks_task_failed(
    tmp_path, fake_peer, monkeypatch
):
    fake_peer.mode = "completed"
    s = settings_with_fake_peer(tmp_path, fake_peer.url)
    conn = connect(s.db_path)
    init_db(conn)
    seed_org(conn, s)
    bus = EventBus()
    task = create_task(
        conn, bus, title="ping", description="", assignee_id="hermes"
    )

    def explode(*args, **kwargs):
        raise ArtifactTooLarge("too large")

    monkeypatch.setattr("app.tasks.store_artifacts", explode)
    assert await dispatch_once(conn, s, A2AClient(), bus) is True
    detail = get_task_detail(conn, task["id"])
    assert detail["task"]["state"] == "failed"
    assert detail["task"]["error"] == "artifact_error"
    assert detail["artifacts"] == []
    assert any(e["type"] == "failed" for e in detail["events"])


async def test_download_local_and_url_only(tmp_path, fake_peer):
    s = settings_with_fake_peer(tmp_path, fake_peer.url)
    conn = connect(s.db_path); init_db(conn); seed_org(conn, s)
    task = create_task(conn, EventBus(), title="t", description="",
                       assignee_id="hermes")
    ids = store_artifacts(conn, s, task["id"], [
        {"artifactId": "local", "parts": [{"text": "hello"}]},
        {"artifactId": "remote", "parts": [{"url": "http://example.com/x"}]},
    ])
    app = create_app(s)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:7801"
    ) as c:
        await c.get("/session")
        r = await c.get(f"/api/tasks/{task['id']}/artifacts/{ids[0]}")
        assert r.status_code == 200 and r.content == b"hello"
        r2 = await c.get(f"/api/tasks/{task['id']}/artifacts/{ids[1]}")
        assert r2.status_code == 409


async def test_download_errors_and_auth(tmp_path, fake_peer):
    s = settings_with_fake_peer(tmp_path, fake_peer.url)
    conn = connect(s.db_path)
    init_db(conn)
    seed_org(conn, s)
    task = create_task(
        conn, EventBus(), title="t", description="", assignee_id="hermes"
    )
    other = create_task(
        conn, EventBus(), title="u", description="", assignee_id="hermes"
    )
    ids = store_artifacts(
        conn,
        s,
        task["id"],
        [{"artifactId": "local", "parts": [{"text": "hello"}]}],
    )
    app = create_app(s)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:7801"
    ) as anonymous:
        missing_cookie = await anonymous.get(
            f"/api/tasks/{task['id']}/artifacts/{ids[0]}"
        )
        assert missing_cookie.status_code == 401
        await anonymous.get("/session")
        missing = await anonymous.get(
            f"/api/tasks/{task['id']}/artifacts/nope"
        )
        assert missing.status_code == 404
        assert missing.json()["error"]["code"] == "not_found"
        foreign = await anonymous.get(
            f"/api/tasks/{other['id']}/artifacts/{ids[0]}"
        )
        assert foreign.status_code == 404
