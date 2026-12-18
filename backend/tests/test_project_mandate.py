"""Does a queued task on an unmandated project wait for the boss's 立项?

Written to pin the gate in ``dispatch_once`` (project mandate).  A project
is UNmandated until the boss (or the CEO, on the boss's word) fills its
立项书: goal, reason, KPI, acceptance criteria.  Concentric rule:

* the project's own lead (and any position above it in the org, e.g. the
  CEO ``hermes``) may start the project's first draft without the boss:
  its first task goes to ``input_required`` asking for the 立项书, and the
  answer records the mandate on the project and resumes the task;
* an executor (``executor`` role) or the letter-matched verifier must not
  start before the mandate exists: its task fails ``mandate_required``;
* a mandated project dispatches as before.
"""

from __future__ import annotations

import json

import httpx

from app.events import EventBus
from app.main import create_app
from app.projects import set_project_mandate
from app.tasks import add_followup, create_task, dispatch_once

from tests.test_projects import ORIGIN, _client, _config

QUESTION_MARK = "立项书"


async def _boot(app, client):
    await client.get("/")
    return app


def _task_state(conn, task_id: str) -> str:
    return conn.execute(
        "SELECT state FROM tasks WHERE id = ?", (task_id,)
    ).fetchone()["state"]


def _messages(conn, task_id: str) -> list[str]:
    rows = conn.execute(
        "SELECT role, parts_json FROM messages WHERE task_id = ? "
        "ORDER BY rowid",
        (task_id,),
    ).fetchall()
    return [
        f"{row['role']}: {json.loads(row['parts_json'])[0]['text']}"
        for row in rows
    ]


def _mandate(conn, project_id: str = "project-a") -> dict[str, str]:
    row = conn.execute(
        "SELECT goal, reason, kpi, acceptance_criteria FROM projects "
        "WHERE id = ?",
        (project_id,),
    ).fetchone()
    return {
        "goal": row["goal"],
        "reason": row["reason"],
        "kpi": row["kpi"],
        "acceptance_criteria": row["acceptance_criteria"],
    }


async def test_unmandated_project_lead_task_asks_the_boss_before_working(
    tmp_path, fake_peer,
):
    app = create_app(_config(tmp_path, fake_peer.url))
    conn = app.state.conn
    task = create_task(
        conn, EventBus(), title="启动项目 A", description="",
        assignee_id="lead-a",
    )
    async with _client(app) as client:
        await _boot(app, client)
        dispatched = await dispatch_once(
            conn, app.state.settings, app.state.a2a_client, app.state.bus
        )
    assert dispatched is True
    assert _task_state(conn, task["id"]) == "input_required"
    # The peer never saw the task: no paid work before the mandate.
    assert fake_peer.requests == []
    text = "\n".join(_messages(conn, task["id"]))
    for word in ("目标", "原因", "KPI", "验收标准"):
        assert word in text
    assert QUESTION_MARK in text


async def test_answering_the_mandate_question_records_it_and_resumes(
    tmp_path, fake_peer,
):
    app = create_app(_config(tmp_path, fake_peer.url))
    conn = app.state.conn
    task = create_task(
        conn, EventBus(), title="启动项目 A", description="",
        assignee_id="lead-a",
    )
    async with _client(app) as client:
        await _boot(app, client)
        await dispatch_once(
            conn, app.state.settings, app.state.a2a_client, app.state.bus
        )
        answer = (
            "目标：整理资料\n原因：老板下周要看\n"
            "KPI：三份报告\n验收标准：资料齐全、格式统一"
        )
        posted = await client.post(
            f"/api/tasks/{task['id']}/messages",
            headers=ORIGIN,
            json={"text": answer},
        )
        assert posted.status_code == 202
    assert _task_state(conn, task["id"]) == "queued"
    mandate = _mandate(conn)
    assert mandate["goal"] == "整理资料"
    assert mandate["reason"] == "老板下周要看"
    assert mandate["kpi"] == "三份报告"
    assert mandate["acceptance_criteria"] == "资料齐全、格式统一"
    # The answer went back to the task, not swallowed by the project.
    assert "user: " + answer in _messages(conn, task["id"])


async def test_executor_work_waits_until_the_project_is_mandated(
    tmp_path, fake_peer,
):
    app = create_app(_config(tmp_path, fake_peer.url))
    conn = app.state.conn
    async with _client(app) as client:
        await _boot(app, client)
        executor = (
            await client.post(
                "/api/projects/project-a/executors",
                headers=ORIGIN,
                json={"name": "资料员", "purpose": "找资料"},
            )
        ).json()
        task = create_task(
            conn, EventBus(), title="找资料", description="",
            assignee_id=executor["id"],
        )
        dispatched = await dispatch_once(
            conn, app.state.settings, app.state.a2a_client, app.state.bus
        )
    assert dispatched is True
    assert _task_state(conn, task["id"]) == "failed"
    assert fake_peer.requests == []
    error = conn.execute(
        "SELECT error FROM tasks WHERE id = ?", (task["id"],)
    ).fetchone()["error"]
    assert error == "mandate_required"


async def test_verifier_work_waits_until_the_project_is_mandated(
    tmp_path, fake_peer, monkeypatch,
):
    """The verifier is a conversation-only position, so the gate is shown
    through an executor of the same project: its task fails fast, not
    silently, and no request reaches the peer."""
    app = create_app(_config(tmp_path, fake_peer.url))
    conn = app.state.conn
    async with _client(app) as client:
        await _boot(app, client)
        executor = (
            await client.post(
                "/api/projects/project-a/executors",
                headers=ORIGIN,
                json={"name": "核验员副手", "purpose": "核验"},
            )
        ).json()
        task = create_task(
            conn, EventBus(), title="核验", description="",
            assignee_id=executor["id"],
        )
        dispatched = await dispatch_once(
            conn, app.state.settings, app.state.a2a_client, app.state.bus
        )
    assert dispatched is True
    assert _task_state(conn, task["id"]) == "failed"
    assert fake_peer.requests == []


async def test_a_mandated_project_dispatches_normally(tmp_path, fake_peer):
    app = create_app(_config(tmp_path, fake_peer.url))
    conn = app.state.conn
    async with _client(app) as client:
        await _boot(app, client)
        mandate = {
            "goal": "整理资料",
            "reason": "老板下周要看",
            "kpi": "三份报告",
            "acceptance_criteria": "资料齐全、格式统一",
        }
        set_project_mandate(
            conn, app.state.bus, "project-a", mandate
        )
        task = create_task(
            conn, EventBus(), title="找资料", description="",
            assignee_id="lead-a",
        )
        dispatched = await dispatch_once(
            conn, app.state.settings, app.state.a2a_client, app.state.bus
        )
    assert dispatched is True
    assert _task_state(conn, task["id"]) in ("completed", "working")
    assert fake_peer.requests != []


async def test_an_unlabeled_answer_leaves_the_task_held_and_asks_for_labels(
    tmp_path, fake_peer,
):
    app = create_app(_config(tmp_path, fake_peer.url))
    conn = app.state.conn
    task = create_task(
        conn, EventBus(), title="启动项目 A", description="",
        assignee_id="lead-a",
    )
    async with _client(app) as client:
        await _boot(app, client)
        await dispatch_once(
            conn, app.state.settings, app.state.a2a_client, app.state.bus
        )
        posted = await client.post(
            f"/api/tasks/{task['id']}/messages",
            headers=ORIGIN,
            json={"text": "先做 A，再做 B"},
        )
        assert posted.status_code == 400
        assert posted.json()["error"]["code"] == "mandate_incomplete"
    assert _task_state(conn, task["id"]) == "input_required"
    assert _mandate(conn)["goal"] == ""
    # The task thread tells the boss how to answer.
    assert "目标：" in "\n".join(_messages(conn, task["id"]))


async def test_answering_after_the_card_is_filled_resumes_the_task(
    tmp_path, fake_peer,
):
    app = create_app(_config(tmp_path, fake_peer.url))
    conn = app.state.conn
    task = create_task(
        conn, EventBus(), title="启动项目 A", description="",
        assignee_id="lead-a",
    )
    async with _client(app) as client:
        await _boot(app, client)
        await dispatch_once(
            conn, app.state.settings, app.state.a2a_client, app.state.bus
        )
        set_project_mandate(
            conn, app.state.bus, "project-a",
            {
                "goal": "整理资料",
                "reason": "老板下周要看",
                "kpi": "三份报告",
                "acceptance_criteria": "资料齐全、格式统一",
            },
        )
        posted = await client.post(
            f"/api/tasks/{task['id']}/messages",
            headers=ORIGIN,
            json={"text": "填好了，继续"},
        )
        assert posted.status_code == 202
    assert _task_state(conn, task["id"]) == "queued"
    assert _mandate(conn)["goal"] == "整理资料"


def test_mandate_survives_reseeding(tmp_path, fake_peer):
    from app.org import seed_org
    from app.positions import seed_positions
    from app.projects import seed_projects, set_project_mandate

    settings = _config(tmp_path, fake_peer.url)
    app = create_app(settings)
    conn = app.state.conn
    set_project_mandate(
        conn, app.state.bus, "project-a",
        {"goal": "整理资料", "reason": "老板要看", "kpi": "三份报告",
         "acceptance_criteria": "齐全"},
    )
    seed_org(conn, settings)
    seed_positions(conn, settings)
    seed_projects(conn, settings)
    mandate = _mandate(conn)
    assert mandate["goal"] == "整理资料"
    assert mandate["acceptance_criteria"] == "齐全"
    project = next(
        row for row in _list_projects(conn, settings) if row["id"] == "project-a"
    )
    assert project["mandated"] is True


def test_project_dict_reports_whether_it_is_mandated(
    tmp_path, fake_peer,
):
    from app.projects import list_projects

    settings = _config(tmp_path, fake_peer.url)
    app = create_app(settings)
    projects = _list_projects(app.state.conn, settings)
    project = next(row for row in projects if row["id"] == "project-a")
    assert project["mandated"] is False
    assert project["goal"] == ""
    assert project["kpi"] == ""


def test_mandate_rejects_blank_values(tmp_path, fake_peer):
    from app.projects import ProjectValidationError, set_project_mandate

    settings = _config(tmp_path, fake_peer.url)
    app = create_app(settings)
    try:
        set_project_mandate(
            app.state.conn, app.state.bus, "project-a",
            {"goal": "  ", "reason": "", "kpi": "", "acceptance_criteria": ""},
        )
    except ProjectValidationError as exc:
        assert exc.code == "invalid_mandate"
    else:
        raise AssertionError("a blank mandate must be rejected")


async def test_the_lead_can_hold_tasks_behind_an_unmandated_executor_task(
    tmp_path, fake_peer,
):
    """The unauthorised executor queued first, and the lead's own task was
    the right task; the gate must not hold the lead, so the executor task's
    failure does not wedge the pipeline for the lead."""
    app = create_app(_config(tmp_path, fake_peer.url))
    conn = app.state.conn
    async with _client(app) as client:
        await _boot(app, client)
        executor = (
            await client.post(
                "/api/projects/project-a/executors",
                headers=ORIGIN,
                json={"name": "资料员", "purpose": "找资料"},
            )
        ).json()
        first = create_task(
            conn, EventBus(), title="找资料", description="",
            assignee_id=executor["id"],
        )
        second = create_task(
            conn, EventBus(), title="立案", description="",
            assignee_id="lead-a",
        )
    assert first["id"] != second["id"]
    # Dispatch the executor task: it fails fast and releases the pipeline.
    await dispatch_once(
        conn, app.state.settings, app.state.a2a_client, app.state.bus
    )
    assert _task_state(conn, first["id"]) == "failed"
    # Now the lead's task reaches the mandate gate: held, not failed.
    await dispatch_once(
        conn, app.state.settings, app.state.a2a_client, app.state.bus
    )
    assert _task_state(conn, second["id"]) == "input_required"


async def test_the_mandate_route_records_the_立项书(tmp_path, fake_peer):
    app = create_app(_config(tmp_path, fake_peer.url))
    async with _client(app) as client:
        await _boot(app, client)
        patched = await client.patch(
            "/api/projects/project-a/mandate",
            headers=ORIGIN,
            json={
                "goal": "整理资料",
                "reason": "老板下周要看",
                "kpi": "三份报告",
                "acceptance_criteria": "资料齐全、格式统一",
            },
        )
        assert patched.status_code == 200
        body = patched.json()
        assert body["mandated"] is True
        assert body["goal"] == "整理资料"
        assert body["acceptance_criteria"] == "资料齐全、格式统一"
        listed = (await client.get("/api/projects")).json()
        assert next(
            row for row in listed if row["id"] == "project-a"
        )["mandated"] is True

        blank = await client.patch(
            "/api/projects/project-a/mandate",
            headers=ORIGIN,
            json={
                "goal": "   ",
                "reason": "为了",
                "kpi": "越多越好",
                "acceptance_criteria": "无",
            },
        )
        assert blank.status_code == 400
        assert blank.json()["error"]["code"] == "invalid_mandate"

        unknown = await client.patch(
            "/api/projects/project-z/mandate",
            headers=ORIGIN,
            json={
                "goal": "a", "reason": "b", "kpi": "c",
                "acceptance_criteria": "d",
            },
        )
        assert unknown.status_code == 404


async def test_the_ceo_task_uses_the_route_the_lead_is_told_about(
    tmp_path, fake_peer,
):
    """A held task carries the discipline the mandate route is being used
    for: the question names the web card and the PATCH endpoint, so the boss
    can fill the 立项书 where they are, or by replying with the four labels."""
    app = create_app(_config(tmp_path, fake_peer.url))
    conn = app.state.conn
    task = create_task(
        conn, EventBus(), title="整理资料", description="",
        assignee_id="lead-a",
    )
    async with _client(app) as client:
        await _boot(app, client)
        await dispatch_once(
            conn, app.state.settings, app.state.a2a_client, app.state.bus
        )
    assert _task_state(conn, task["id"]) == "input_required"
    question = "\n".join(_messages(conn, task["id"]))
    assert "/api/projects/project-a/mandate" in question
    assert "目标：" in question
    assert "验收标准" in question

def _list_projects(conn, settings):
    from app.projects import list_projects

    return list_projects(conn, settings)
