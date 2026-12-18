"""Unit tests for the multi-role A2A bridge (fake Claude Code executable)."""

from __future__ import annotations

import json
import os
import signal
import stat
import subprocess
import tempfile
import threading
import time
import tomllib
import unittest
import urllib.request
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import role_a2a

FAKE_CLAUDE = r'''#!/usr/bin/env python3
import json, os, sys, time
args = sys.argv[1:]
with open(os.environ["FAKE_ARGS_FILE"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps(args, ensure_ascii=False) + "\n")
with open(os.environ["FAKE_ENV_FILE"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps({
        "config_dir": os.environ.get("CLAUDE_CONFIG_DIR")
    }, ensure_ascii=False) + "\n")
if any("SLEEP" in a for a in args):
    time.sleep(30)
structured = {
    "verdict": "pass",
    "summary": "整体良好。",
    "findings": [{"severity": "minor", "issue": "x", "claim": "c", "evidence": "e"}],
    "design": "设计方案",
    "risks": [{"risk": "r"}],
    "open_questions": ["q"],
    "sources": ["s"],
    "goal": "goal-ok",
    "tasks": [{"title": "t", "description": "d"}],
    "level": "low",
    "needs_human": False,
    "reason": "只读操作",
    "permissions": [],
    "consequences": "几乎没有影响",
    "standard": "测试通过",
    "recommendation": "采用方案 A",
    "options": [],
    "archive_tags": ["test"]
}
# Ask only on the first run; the continuation prompt echoes the original
# task text, which itself contains "ASK".
is_continuation = any("用户补充" in a for a in args)
if any("ASK" in a for a in args) and not is_continuation:
    structured = {"input_required": {"question": "请补充验收标准。"}}
elif any("REJECT" in a for a in args):
    structured = {"rejected": {"reason": "超出只读评审范围。"}}
print(json.dumps({
    "type": "result",
    "subtype": "success",
    "is_error": False,
    "result": "任务完成",
    "session_id": "fake-session",
    "total_cost_usd": 0.01,
    "structured_output": structured
}, ensure_ascii=False))
'''


def _post(port: int, slug: str, method: str, params: dict) -> dict:
    payload = json.dumps(
        {"jsonrpc": "2.0", "id": "r1", "method": method, "params": params}
    ).encode("utf-8")
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/{slug}/",
        data=payload,
        headers={"Content-Type": "application/json", "A2A-Version": "1.0"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        return json.loads(response.read().decode("utf-8"))


def _get_json(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=5) as response:
        return json.loads(response.read().decode("utf-8"))


class RoleBridgeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        cls.args_file = root / "args.jsonl"
        cls.env_file = root / "env.jsonl"
        fake = root / "fake-claude"
        fake.write_text(FAKE_CLAUDE, encoding="utf-8")
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        settings = root / "settings.json"
        settings.write_text("{}", encoding="utf-8")
        os.environ["FAKE_ARGS_FILE"] = str(cls.args_file)
        os.environ["FAKE_ENV_FILE"] = str(cls.env_file)
        parser = role_a2a.build_parser()
        args = parser.parse_args(
            [
                "--port",
                "0",
                "--claude-bin",
                str(fake),
                "--claude-settings",
                str(settings),
                "--config-dir",
                str(root / "claude-config"),
                "--state-dir",
                str(root / "state"),
                "--cwd",
                str(root),
                "--timeout",
                "10",
            ]
        )
        cls.server = role_a2a.build_server(args)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(
            target=cls.server.serve_forever, name="role-test", daemon=True
        )
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)
        cls.tmp.cleanup()
        os.environ.pop("FAKE_ARGS_FILE", None)
        os.environ.pop("FAKE_ENV_FILE", None)

    def _send(
        self,
        slug: str,
        text: str,
        context: str | None,
        *,
        task_id: str | None = None,
        immediate: bool = True,
        message_id: str | None = None,
        metadata: dict | None = None,
    ) -> dict:
        message: dict = {
            "role": "ROLE_USER",
            "parts": [{"text": text}],
            "messageId": message_id or f"m-{uuid.uuid4()}",
        }
        if context is not None:
            message["contextId"] = context
        if task_id is not None:
            message["taskId"] = task_id
        if metadata is not None:
            message["metadata"] = metadata
        params: dict = {"message": message}
        if immediate:
            params["configuration"] = {"returnImmediately": True}
        body = _post(self.port, slug, "SendMessage", params)
        self.assertIn("result", body, body)
        self.assertIn("task", body["result"])
        return body["result"]["task"]

    def _wait(
        self, task_id: str, slug: str = "lead-a", timeout: float = 10.0
    ) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            task = _post(self.port, slug, "GetTask", {"id": task_id})["result"]
            state = task["status"]["state"]
            if state in (
                "TASK_STATE_COMPLETED",
                "TASK_STATE_FAILED",
                "TASK_STATE_CANCELED",
                "TASK_STATE_REJECTED",
                "TASK_STATE_INPUT_REQUIRED",
                "TASK_STATE_AUTH_REQUIRED",
            ):
                return task
            time.sleep(0.05)
        self.fail(f"task {task_id} did not finish")

    def _wait_idle(self, slug: str = "lead-a", timeout: float = 5.0) -> None:
        lock = self.server.run_locks[slug]
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and lock.locked():
            time.sleep(0.05)
        self.assertFalse(lock.locked(), f"{slug} lock was not released")

    def _recorded_args(self) -> list[list[str]]:
        return [
            json.loads(line)
            for line in self.args_file.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def _recorded_envs(self) -> list[dict[str, str | None]]:
        return [
            json.loads(line)
            for line in self.env_file.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def test_removed_roles_are_gone_and_chat_roles_exist(self) -> None:
        for slug in ("reviewer", "architect", "researcher", "coordinator"):
            self.assertNotIn(slug, role_a2a.ROLES)
        for slug in (
            "consultant-a",
            "consultant-b",
            "consultant-c",
            "verifier-a",
            "verifier-b",
            "verifier-c",
        ):
            self.assertIn(slug, role_a2a.ROLES)
            self.assertEqual(role_a2a.ROLES[slug].tools, "Read,Grep,Glob")
            self.assertEqual(role_a2a.ROLES[slug].budget, 1.0)
        self.assertIn("consequences", role_a2a.RISK_SCHEMA["required"])
        self.assertIn(
            "permission_request",
            role_a2a.CLAUDE_CHAT_SCHEMA["properties"],
        )
        self.assertIn(
            "executor_request",
            role_a2a.CLAUDE_CHAT_SCHEMA["properties"],
        )
        self.assertIn("executor_request", role_a2a.LEAD_PROMPT)

    def test_executor_roles_say_they_execute_assigned_work(self) -> None:
        # The lead plans by executor name; each executor agent also has its
        # own read-only conversation role in the bridge.
        for slug in (
            "executor-a",
            "executor-b",
            "executor-c",
        ):
            role = role_a2a.ROLES[slug]
            self.assertEqual(role.tools, "Read,Grep,Glob")
            self.assertEqual(role.config_subdir, slug)
            self.assertIn("执行", role.system_prompt)
            self.assertIn("指派", role.system_prompt)
        self.assertIn("executor_request", role_a2a.LEAD_PROMPT)
        self.assertIn("执行 Agent", role_a2a.LEAD_PROMPT)
        # The pool application ids no longer stand in for executors.
        self.assertNotIn("dsh、codex、opencode", role_a2a.LEAD_PROMPT)

    def test_cards_for_every_role(self) -> None:
        for slug in (
            "risk",
            "qa",
            "strategy",
            "lead-a",
            "lead-b",
            "lead-c",
            "claude",
            "consultant-a",
            "consultant-b",
            "consultant-c",
            "verifier-a",
            "verifier-b",
            "verifier-c",
        ):
            card = _get_json(
                f"http://127.0.0.1:{self.port}/{slug}/.well-known/agent-card.json"
            )
            interface = card["supportedInterfaces"][0]
            self.assertEqual(
                interface["url"], f"http://127.0.0.1:{self.port}/{slug}/"
            )
            self.assertEqual(interface["protocolVersion"], "1.0")
            self.assertEqual(interface["protocolBinding"], "JSONRPC")
            self.assertNotIn("protocolVersion", card)
            self.assertIn("Claude Code", card["name"])

    def test_lead_task_completed(self) -> None:
        task = self._send("lead-a", "做个计划", "ctx-review")
        self.assertIn(
            task["status"]["state"],
            ("TASK_STATE_SUBMITTED", "TASK_STATE_WORKING"),
        )
        task = self._wait(task["id"])
        self.assertEqual(task["status"]["state"], "TASK_STATE_COMPLETED")
        self.assertIn("结论：goal-ok", task["status"]["message"]["parts"][0]["text"])
        self.assertEqual(task["status"]["message"]["taskId"], task["id"])
        artifact = task["artifacts"][0]
        self.assertEqual(artifact["name"], "plan.json")
        self.assertNotIn("mediaType", artifact)
        self.assertEqual(
            artifact["parts"][0]["mediaType"], "application/json"
        )
        recorded = self._recorded_args()[-1]
        self.assertIn("Read,Grep,Glob", recorded)
        self.assertEqual(recorded[recorded.index("--max-budget-usd") + 1], "1")
        self.assertIn("--session-id", recorded)

    def test_get_task_returns_raw_task(self) -> None:
        sent = self._send("lead-a", "做个计划", "ctx-raw")
        task = self._wait(sent["id"])
        body = _post(self.port, "lead-a", "GetTask", {"id": task["id"]})
        result = body["result"]
        self.assertNotIn("task", result)
        self.assertEqual(result["id"], task["id"])
        self.assertEqual(result["status"]["state"], "TASK_STATE_COMPLETED")

    def test_send_message_blocks_by_default(self) -> None:
        task = self._send("lead-a", "做个计划", "ctx-block", immediate=False)
        self.assertEqual(task["status"]["state"], "TASK_STATE_COMPLETED")
        self.assertTrue(task["artifacts"])

    def test_chat_roles_complete_with_their_reply_artifact(self) -> None:
        for slug in (
            "consultant-a",
            "consultant-b",
            "consultant-c",
            "verifier-a",
            "verifier-b",
            "verifier-c",
            "claude",
        ):
            with self.subTest(slug=slug):
                task = self._wait(
                    self._send(slug, "聊一下", f"ctx-{slug}")["id"],
                    slug=slug,
                )
                self.assertEqual(
                    task["status"]["state"], "TASK_STATE_COMPLETED"
                )
                self.assertEqual(
                    task["artifacts"][0]["name"], f"{slug}-reply.json"
                )
                recorded = self._recorded_args()[-1]
                self.assertEqual(
                    recorded[recorded.index("--tools") + 1], "Read,Grep,Glob"
                )
                self.assertEqual(
                    recorded[recorded.index("--max-budget-usd") + 1], "1"
                )
                prompt = recorded[
                    recorded.index("--append-system-prompt") + 1
                ]
                self.assertIn("permission_request", prompt)

    def test_new_departments_complete_with_their_artifacts(self) -> None:
        cases = (
            ("risk", "risk.json", "结论：low"),
            ("qa", "qa.json", "结论：pass"),
            ("strategy", "strategy.json", "结论：采用方案 A"),
            ("lead-a", "plan.json", "结论：goal-ok"),
        )
        for slug, artifact_name, headline in cases:
            with self.subTest(slug=slug):
                task = self._wait(
                    self._send(slug, "处理一下", f"ctx-{slug}")["id"],
                    slug=slug,
                )
                self.assertEqual(
                    task["status"]["state"], "TASK_STATE_COMPLETED"
                )
                self.assertEqual(task["artifacts"][0]["name"], artifact_name)
                self.assertIn(
                    headline,
                    task["status"]["message"]["parts"][0]["text"],
                )
                if slug == "risk":
                    payload = json.loads(
                        task["artifacts"][0]["parts"][0]["text"]
                    )
                    self.assertIn("consequences", payload)

    def test_role_config_dir_is_isolated(self) -> None:
        parser = role_a2a.build_parser()
        base = Path(self.tmp.name) / "isolated-config"
        args = parser.parse_args(["--config-dir", str(base)])
        lead_dir = role_a2a.role_config_dir(args, role_a2a.ROLES["lead-a"])
        self.assertEqual(lead_dir, base / "lead-a")
        self.assertTrue(lead_dir.is_dir())
        consultant_dir = role_a2a.role_config_dir(
            args, role_a2a.ROLES["consultant-a"]
        )
        self.assertEqual(consultant_dir, base / "consultant-a")
        self.assertTrue(consultant_dir.is_dir())

    def test_lead_task_uses_its_isolated_config_dir(self) -> None:
        self._wait(
            self._send("lead-a", "做个计划", "ctx-lead-config")["id"],
            slug="lead-a",
        )
        config_dir = self._recorded_envs()[-1]["config_dir"]
        self.assertIsNotNone(config_dir)
        self.assertTrue(str(config_dir).endswith("/lead-a"), config_dir)

    def test_sessions_are_per_role(self) -> None:
        self._wait(self._send("lead-a", "评审", "ctx-shared")["id"])
        lead_first = self._recorded_args()[-1]
        self.assertIn("--session-id", lead_first)

        self._wait(
            self._send("lead-b", "设计", "ctx-shared")["id"], slug="lead-b"
        )
        other_first = self._recorded_args()[-1]
        self.assertIn("--session-id", other_first)

        self._wait(self._send("lead-a", "继续评审", "ctx-shared")["id"])
        lead_second = self._recorded_args()[-1]
        self.assertIn("--resume", lead_second)
        self.assertEqual(
            lead_second[lead_second.index("--resume") + 1],
            lead_first[lead_first.index("--session-id") + 1],
        )
        self.assertNotEqual(
            other_first[other_first.index("--session-id") + 1],
            lead_first[lead_first.index("--session-id") + 1],
        )

    def test_input_required_then_continue_with_task_id(self) -> None:
        first = self._send("lead-a", "ASK 评审", "ctx-input")
        first = self._wait(first["id"])
        self.assertEqual(first["status"]["state"], "TASK_STATE_INPUT_REQUIRED")
        self.assertEqual(
            first["status"]["message"]["parts"][0]["text"], "请补充验收标准。"
        )
        self.assertFalse(first["artifacts"])
        first_args = self._recorded_args()[-1]
        self.assertIn("--session-id", first_args)
        session_id = first_args[first_args.index("--session-id") + 1]

        # A continuation names only the task; the bridge infers contextId.
        second = self._send(
            "lead-a",
            "补充：验收标准是测试全绿。",
            None,
            task_id=first["id"],
        )
        self.assertEqual(second["id"], first["id"])
        second = self._wait(second["id"])
        self.assertEqual(second["status"]["state"], "TASK_STATE_COMPLETED")
        self.assertEqual(second["contextId"], "ctx-input")
        self.assertGreaterEqual(len(second["history"]), 4)
        self.assertEqual(second["history"][0]["parts"][0]["text"], "ASK 评审")
        self.assertEqual(
            second["history"][2]["parts"][0]["text"],
            "补充：验收标准是测试全绿。",
        )
        second_args = self._recorded_args()[-1]
        self.assertEqual(
            second_args[second_args.index("--resume") + 1], session_id
        )
        self.assertTrue(any("ASK 评审" in arg for arg in second_args))
        self.assertTrue(
            any("补充：验收标准是测试全绿。" in arg for arg in second_args)
        )

        trimmed = _post(
            self.port, "lead-a", "GetTask", {"id": first["id"], "historyLength": 1}
        )["result"]
        self.assertEqual(len(trimmed["history"]), 1)

    def test_rejected_is_terminal(self) -> None:
        task = self._send("lead-a", "REJECT 评审", "ctx-reject")
        task = self._wait(task["id"])
        self.assertEqual(task["status"]["state"], "TASK_STATE_REJECTED")
        self.assertTrue(
            task["status"]["message"]["parts"][0]["text"].startswith("已拒绝：")
        )

        followup = _post(
            self.port,
            "lead-a",
            "SendMessage",
            {
                "message": {
                    "role": "ROLE_USER",
                    "parts": [{"text": "再试一次"}],
                    "messageId": "m2",
                    "taskId": task["id"],
                }
            },
        )
        self.assertEqual(followup["error"]["code"], -32004)

        cancel = _post(self.port, "lead-a", "CancelTask", {"id": task["id"]})
        self.assertEqual(cancel["error"]["code"], -32002)

    def test_unknown_task_errors(self) -> None:
        get_body = _post(
            self.port, "lead-a", "GetTask", {"id": "missing-task"}
        )
        self.assertEqual(get_body["error"]["code"], -32001)
        cancel_body = _post(
            self.port, "lead-a", "CancelTask", {"id": "missing-task"}
        )
        self.assertEqual(cancel_body["error"]["code"], -32001)

    def test_busy_role_returns_unsupported(self) -> None:
        task = self._send("lead-a", "SLEEP 评审", "ctx-busy")
        try:
            body = _post(
                self.port,
                "lead-a",
                "SendMessage",
                {
                    "message": {
                        "role": "ROLE_USER",
                        "parts": [{"text": "并发任务"}],
                        "messageId": "m-busy",
                        "contextId": "ctx-busy-2",
                    },
                    "configuration": {"returnImmediately": True},
                },
            )
            self.assertEqual(body["error"]["code"], -32004)
        finally:
            _post(self.port, "lead-a", "CancelTask", {"id": task["id"]})
            self._wait_idle()

    def test_push_notification_rejected(self) -> None:
        body = _post(
            self.port,
            "lead-a",
            "SendMessage",
            {
                "message": {
                    "role": "ROLE_USER",
                    "parts": [{"text": "评审"}],
                    "messageId": "m-push",
                    "contextId": "ctx-push",
                },
                "configuration": {
                    "taskPushNotificationConfig": {
                        "url": "https://example.invalid/hook"
                    }
                },
            },
        )
        self.assertEqual(body["error"]["code"], -32003)

    def test_pre_1_0_aliases(self) -> None:
        body = _post(
            self.port,
            "lead-a",
            "message/send",
            {
                "role": "ROLE_USER",
                "parts": [{"text": "旧协议"}],
                "messageId": "old-1",
                "contextId": "ctx-old",
            },
        )
        task = body["result"]
        self.assertEqual(task["status"]["state"], "TASK_STATE_COMPLETED")
        self.assertIn("timestamp", task["status"])
        got = _post(
            self.port, "lead-a", "tasks/get", {"id": task["id"]}
        )["result"]
        self.assertEqual(got["status"]["state"], "TASK_STATE_COMPLETED")
        cancel = _post(
            self.port, "lead-a", "tasks/cancel", {"id": task["id"]}
        )
        self.assertEqual(cancel["error"]["code"], -32002)

    def test_cancel(self) -> None:
        task = self._send("lead-a", "SLEEP 评审", "ctx-cancel")
        time.sleep(0.3)
        result = _post(
            self.port, "lead-a", "CancelTask", {"id": task["id"]}
        )["result"]
        self.assertEqual(result["status"]["state"], "TASK_STATE_CANCELED")
        task = self._wait(task["id"], timeout=5)
        self.assertEqual(task["status"]["state"], "TASK_STATE_CANCELED")
        self._wait_idle()

    def test_duplicate_message_id_in_flight_is_idempotent(self) -> None:
        message_id = f"dup-live-{uuid.uuid4()}"
        first = self._send(
            "lead-a", "SLEEP 评审", "ctx-dup-live", message_id=message_id
        )
        try:
            second = self._send(
                "lead-a", "SLEEP 评审", "ctx-dup-live", message_id=message_id
            )
            self.assertEqual(second["id"], first["id"])
            self.assertIn(
                second["status"]["state"],
                ("TASK_STATE_SUBMITTED", "TASK_STATE_WORKING"),
            )
        finally:
            _post(self.port, "lead-a", "CancelTask", {"id": first["id"]})
            self._wait_idle()

    def test_duplicate_message_id_does_not_rerun(self) -> None:
        message_id = f"dup-done-{uuid.uuid4()}"
        first = self._wait(
            self._send(
                "lead-a", "请评审", "ctx-dup-done", message_id=message_id
            )["id"]
        )
        calls = len(self._recorded_args())
        second = self._send(
            "lead-a",
            "请评审",
            "ctx-dup-done",
            message_id=message_id,
            immediate=False,
        )
        self.assertEqual(second["id"], first["id"])
        self.assertEqual(second["status"]["state"], "TASK_STATE_COMPLETED")
        self.assertEqual(len(second["history"]), len(first["history"]))
        self.assertEqual(len(self._recorded_args()), calls)

    def test_duplicate_message_id_other_context_errors(self) -> None:
        message_id = f"dup-ctx-{uuid.uuid4()}"
        self._wait(
            self._send(
                "lead-a", "请评审", "ctx-dup-a", message_id=message_id
            )["id"]
        )
        body = _post(
            self.port,
            "lead-a",
            "SendMessage",
            {
                "message": {
                    "role": "ROLE_USER",
                    "parts": [{"text": "请评审"}],
                    "messageId": message_id,
                    "contextId": "ctx-dup-b",
                },
                "configuration": {"returnImmediately": True},
            },
        )
        self.assertEqual(body["error"]["code"], -32602)

    def test_metadata_model_reaches_the_claude_command(self) -> None:
        calls = len(self._recorded_args())
        self._wait(
            self._send(
                "lead-a",
                "请评审",
                "ctx-model",
                metadata={"model": "workbuddy/minimax-m4"},
            )["id"]
        )
        recorded = self._recorded_args()[-1]
        self.assertEqual(len(self._recorded_args()), calls + 1)
        self.assertEqual(
            recorded[recorded.index("--model") + 1], "workbuddy/minimax-m4"
        )

    def test_no_model_metadata_keeps_the_default_model(self) -> None:
        self._wait(self._send("lead-a", "请评审", "ctx-no-model")["id"])
        self.assertNotIn("--model", self._recorded_args()[-1])

    def test_continue_uses_the_model_of_the_latest_message(self) -> None:
        first = self._send(
            "lead-a",
            "ASK 评审",
            "ctx-model-continue",
            metadata={"model": "workbuddy/minimax-m4"},
        )
        self._wait(first["id"])
        self._wait(
            self._send(
                "lead-a",
                "补充说明",
                "ctx-model-continue",
                task_id=first["id"],
                metadata={"model": "workbuddy/deepseek-v4.1-flash"},
            )["id"]
        )
        second = self._recorded_args()[-1]
        self.assertEqual(
            second[second.index("--model") + 1],
            "workbuddy/deepseek-v4.1-flash",
        )
        self.assertIn("--resume", second)

    def test_malformed_model_fails_without_running_claude(self) -> None:
        for index, model in enumerate(
            ("", "   ", "bad model", "x;rm -rf /", 7, ["a"])
        ):
            with self.subTest(model=model):
                calls = len(self._recorded_args())
                task = self._wait(
                    self._send(
                        "lead-a",
                        "请评审",
                        f"ctx-bad-model-{index}",
                        metadata={"model": model},
                    )["id"]
                )
                self.assertEqual(task["status"]["state"], "TASK_STATE_FAILED")
                text = task["status"]["message"]["parts"][0]["text"]
                self.assertIn("invalid_model", text)
                self.assertEqual(task["metadata"]["errorCode"], "invalid_model")
                self.assertEqual(len(self._recorded_args()), calls)

    def test_model_outside_the_allowlist_fails(self) -> None:
        original = self.server.args.models
        self.server.args.models = "workbuddy/minimax-m4"
        try:
            calls = len(self._recorded_args())
            task = self._wait(
                self._send(
                    "lead-a",
                    "请评审",
                    "ctx-model-allowlist",
                    metadata={"model": "workbuddy/deepseek-v4.1-flash"},
                )["id"]
            )
        finally:
            self.server.args.models = original
        self.assertEqual(task["status"]["state"], "TASK_STATE_FAILED")
        self.assertIn(
            "invalid_model", task["status"]["message"]["parts"][0]["text"]
        )
        self.assertEqual(task["metadata"]["errorCode"], "invalid_model")
        self.assertEqual(len(self._recorded_args()), calls)

    def test_allowlisted_model_runs(self) -> None:
        original = self.server.args.models
        self.server.args.models = "workbuddy/minimax-m4"
        try:
            self._wait(
                self._send(
                    "lead-a",
                    "请评审",
                    "ctx-model-allowed",
                    metadata={"model": "workbuddy/minimax-m4"},
                )["id"]
            )
        finally:
            self.server.args.models = original
        recorded = self._recorded_args()[-1]
        self.assertEqual(
            recorded[recorded.index("--model") + 1], "workbuddy/minimax-m4"
        )

    def test_state_dir_is_single_instance(self) -> None:
        root = Path(self.tmp.name) / "lock"
        root.mkdir()
        args = role_a2a.build_parser().parse_args(
            [
                "--port",
                "0",
                "--claude-bin",
                str(root / "fake-claude"),
                "--claude-settings",
                str(root / "settings.json"),
                "--config-dir",
                str(root / "claude-config"),
                "--state-dir",
                str(root / "state"),
                "--cwd",
                str(root),
            ]
        )
        first = role_a2a.build_server(args)
        try:
            with self.assertRaises(SystemExit) as caught:
                role_a2a.build_server(args)
            self.assertIn("another bridge", str(caught.exception))
        finally:
            first.server_close()
        again = role_a2a.build_server(args)
        again.server_close()


class TaskStoreUnitTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state_dir = Path(self.tmp.name) / "state"
        self.store = role_a2a.TaskStore(self.state_dir)

    def test_persistence_across_instances(self) -> None:
        metadata = {
            "network": "loopback",
            "budgetCredits": 2.5,
            "verifyCommand": "make test",
            "extra": {"nested": [1, 2]},
        }
        task, _, resume, duplicate = self.store.create(
            "lead-a", "ctx-persist", "请评审", "mid-persist", metadata
        )
        self.assertFalse(duplicate)
        self.assertFalse(resume)
        self.assertEqual(self.store.metadata(task["id"]), metadata)
        self.store.mark_working(task["id"])
        artifact = {
            "artifactId": "a-1",
            "name": "review.json",
            "parts": [{"text": "{}", "mediaType": "application/json"}],
        }
        self.store.finish(
            task["id"],
            state=role_a2a.TASK_STATE_COMPLETED,
            text="完成",
            artifact=artifact,
        )
        reopened = role_a2a.TaskStore(self.state_dir)
        snapshot = reopened.snapshot(task["id"])
        self.assertEqual(snapshot["contextId"], "ctx-persist")
        self.assertEqual(
            snapshot["status"]["state"], "TASK_STATE_COMPLETED"
        )
        self.assertEqual(
            snapshot["status"]["message"]["parts"][0]["text"], "完成"
        )
        self.assertEqual(snapshot["artifacts"], [artifact])
        self.assertEqual(
            snapshot["history"][0]["parts"][0]["text"], "请评审"
        )
        self.assertEqual(snapshot["metadata"], metadata)
        self.assertEqual(reopened.metadata(task["id"]), metadata)

    def test_finish_metadata_updates_merge_and_persist(self) -> None:
        task, _, _, _ = self.store.create(
            "lead-a",
            "ctx-meta-updates",
            "请评审",
            "mid-meta-updates",
            {"network": "loopback", "budgetCredits": 2},
        )
        self.store.mark_working(task["id"])
        self.store.finish(
            task["id"],
            state=role_a2a.TASK_STATE_FAILED,
            text="验收失败",
            metadata_updates={"errorCode": "verification_failed"},
        )

        snapshot = self.store.snapshot(task["id"])
        self.assertEqual(
            snapshot["metadata"]["errorCode"], "verification_failed"
        )
        self.assertEqual(snapshot["metadata"]["network"], "loopback")
        self.assertEqual(snapshot["metadata"]["budgetCredits"], 2)

        reopened = role_a2a.TaskStore(self.state_dir)
        reopened_snapshot = reopened.snapshot(task["id"])
        self.assertEqual(
            reopened_snapshot["metadata"]["errorCode"],
            "verification_failed",
        )
        self.assertEqual(
            reopened.metadata(task["id"]),
            {
                "network": "loopback",
                "budgetCredits": 2,
                "errorCode": "verification_failed",
            },
        )

    def test_finish_metadata_updates_merge_after_terminal(self) -> None:
        task, _, _, _ = self.store.create(
            "lead-a", "ctx-meta-late", "请评审", "mid-meta-late"
        )
        self.store.finish(
            task["id"],
            state=role_a2a.TASK_STATE_COMPLETED,
            text="完成",
        )
        self.store.finish(
            task["id"],
            state=role_a2a.TASK_STATE_FAILED,
            text="迟到的写入",
            metadata_updates={"errorCode": "too_late"},
        )
        snapshot = self.store.snapshot(task["id"])
        self.assertEqual(
            snapshot["status"]["state"], role_a2a.TASK_STATE_COMPLETED
        )
        # Metadata is merged, but the status and its message stay untouched.
        self.assertEqual(snapshot["metadata"]["errorCode"], "too_late")
        self.assertEqual(
            snapshot["status"]["message"]["parts"][0]["text"], "完成"
        )

    def test_finish_after_cancel_merges_artifacts_and_metadata(self) -> None:
        task, _, _, _ = self.store.create(
            "lead-a", "ctx-cancel-merge", "请评审", "mid-cancel-merge"
        )
        self.store.mark_working(task["id"])
        self.store.cancel(task["id"])
        runtime = self.store._runtime[task["id"]]
        runtime["event"].clear()

        usage = {
            "artifactId": "usage-1",
            "name": "usage.json",
            "parts": [{"text": "{}", "mediaType": "application/json"}],
        }
        diff = {
            "artifactId": "diff-1",
            "name": "workspace-diff.json",
            "parts": [],
        }
        self.store.finish(
            task["id"],
            state=role_a2a.TASK_STATE_CANCELED,
            text="任务已取消。",
            artifact=usage,
            extra_artifacts=[diff, dict(usage)],
            metadata_updates={"errorCode": "canceled_after_runner"},
        )

        snapshot = self.store.snapshot(task["id"])
        self.assertEqual(
            snapshot["status"]["state"], role_a2a.TASK_STATE_CANCELED
        )
        self.assertEqual(
            [item["artifactId"] for item in snapshot["artifacts"]],
            ["usage-1", "diff-1"],
        )
        self.assertEqual(
            snapshot["metadata"]["errorCode"], "canceled_after_runner"
        )
        self.assertTrue(runtime["event"].is_set())

        # Repeating the same artifactIds must not duplicate them.
        self.store.finish(
            task["id"],
            state=role_a2a.TASK_STATE_CANCELED,
            text="任务已取消。",
            extra_artifacts=[usage, diff],
        )
        again = self.store.snapshot(task["id"])
        self.assertEqual(
            [item["artifactId"] for item in again["artifacts"]],
            ["usage-1", "diff-1"],
        )

    def test_shutdown_sets_flag_and_cancels_runtimes(self) -> None:
        task, _, _, _ = self.store.create(
            "lead-a", "ctx-shutdown", "请评审", "mid-shutdown"
        )
        self.store.mark_working(task["id"])

        self.store.shutdown()

        self.assertTrue(self.store.is_shutting_down())
        self.assertTrue(self.store._runtime[task["id"]]["canceled"])
        snapshot = self.store.snapshot(task["id"])
        self.assertEqual(
            snapshot["status"]["state"], role_a2a.TASK_STATE_FAILED
        )
        self.assertIn(
            "桥已停止", snapshot["status"]["message"]["parts"][0]["text"]
        )

    def test_history_is_capped_at_20(self) -> None:
        task, _, _, _ = self.store.create(
            "lead-a", "ctx-cap", "first", "cap-0"
        )
        self.store.finish(
            task["id"],
            state=role_a2a.TASK_STATE_INPUT_REQUIRED,
            text="question",
        )
        for index in range(1, 25):
            self.store.continue_task(
                task["id"], "lead-a", f"补充 {index}", f"cap-{index}"
            )
            self.store.finish(
                task["id"],
                state=role_a2a.TASK_STATE_INPUT_REQUIRED,
                text="question",
            )
        snapshot = self.store.snapshot(task["id"])
        self.assertEqual(len(snapshot["history"]), 20)
        self.assertEqual(
            snapshot["history"][-1]["parts"][0]["text"], "question"
        )

    def test_duplicate_message_id_dimensions(self) -> None:
        task, _, _, duplicate = self.store.create(
            "lead-a", "ctx-a", "hello", "mid-dup"
        )
        self.assertFalse(duplicate)
        same, _, _, duplicate = self.store.create(
            "lead-a", "ctx-a", "hello", "mid-dup"
        )
        self.assertTrue(duplicate)
        self.assertEqual(same["id"], task["id"])
        self.assertEqual(len(same["history"]), 1)
        with self.assertRaises(role_a2a.InvalidParams):
            self.store.create("lead-a", "ctx-b", "hello", "mid-dup")
        with self.assertRaises(role_a2a.InvalidParams):
            self.store.create("lead-b", "ctx-a", "hello", "mid-dup")
        other, _, _, _ = self.store.create(
            "lead-a", "ctx-other", "hello", "mid-other"
        )
        with self.assertRaises(role_a2a.InvalidParams):
            self.store.continue_task(
                other["id"], "lead-a", "more", "mid-dup"
            )

    def test_duplicate_continue_does_not_append(self) -> None:
        task, _, _, _ = self.store.create(
            "lead-a", "ctx-c", "hello", "mid-c-0"
        )
        self.store.finish(
            task["id"],
            state=role_a2a.TASK_STATE_INPUT_REQUIRED,
            text="question",
        )
        continued, _, _, duplicate = self.store.continue_task(
            task["id"], "lead-a", "answer", "mid-c-1"
        )
        self.assertFalse(duplicate)
        history = len(continued["history"])
        self.assertEqual(
            continued["status"]["state"], role_a2a.TASK_STATE_SUBMITTED
        )
        duplicate_task, _, _, duplicate = self.store.continue_task(
            task["id"], "lead-a", "answer", "mid-c-1"
        )
        self.assertTrue(duplicate)
        self.assertEqual(duplicate_task["id"], task["id"])
        self.assertEqual(len(duplicate_task["history"]), history)
        self.assertEqual(
            duplicate_task["status"]["state"],
            role_a2a.TASK_STATE_SUBMITTED,
        )
        other, _, _, _ = self.store.create(
            "lead-a", "ctx-d", "x", "mid-d-0"
        )
        with self.assertRaises(role_a2a.InvalidParams):
            self.store.continue_task(
                other["id"], "lead-a", "x", "mid-c-1"
            )

    def test_create_without_message_id_still_works(self) -> None:
        first, _, _, duplicate = self.store.create(
            "lead-a", "ctx-none", "hi"
        )
        second, _, _, duplicate_again = self.store.create(
            "lead-a", "ctx-none", "hi"
        )
        self.assertFalse(duplicate)
        self.assertFalse(duplicate_again)
        self.assertNotEqual(first["id"], second["id"])

    def test_restart_fails_unfinished_and_kills_orphan_group(self) -> None:
        task, _, _, _ = self.store.create(
            "dsh", "ctx-run", "SLEEP", "mid-run"
        )
        self.store.mark_working(task["id"])
        pending, _, _, _ = self.store.create(
            "dsh", "ctx-pending", "queued", "mid-pending"
        )
        proc = subprocess.Popen(["/bin/sleep", "30"], start_new_session=True)
        pgid = os.getpgid(proc.pid)

        def _cleanup() -> None:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)

        self.addCleanup(_cleanup)
        self.store.attach_proc(task["id"], proc)

        restarted = role_a2a.TaskStore(self.state_dir)
        snapshot = restarted.snapshot(task["id"])
        self.assertEqual(snapshot["status"]["state"], "TASK_STATE_FAILED")
        self.assertIn(
            "桥已停止", snapshot["status"]["message"]["parts"][0]["text"]
        )
        pending_snapshot = restarted.snapshot(pending["id"])
        self.assertEqual(
            pending_snapshot["status"]["state"], "TASK_STATE_FAILED"
        )
        proc.wait(timeout=10)
        self.assertIsNotNone(proc.returncode)
        with self.assertRaises(ProcessLookupError):
            os.killpg(pgid, 0)
        row = restarted._db.execute(
            "SELECT ended_at FROM runs WHERE task_id = ?", (task["id"],)
        ).fetchone()
        self.assertIsNotNone(row["ended_at"])

    def test_close_tasks_joins_registered_runner(self) -> None:
        server = role_a2a.RoleServer(
            ("127.0.0.1", 0),
            role_a2a.Handler,
            args=None,
            store=self.store,
            roles={},
        )
        self.addCleanup(server.server_close)
        started = threading.Event()

        def runner() -> None:
            started.set()
            time.sleep(0.5)

        thread = threading.Thread(target=runner, daemon=True)
        server.track_runner("task-join", thread)
        thread.start()
        self.assertTrue(started.wait(2))

        server.close_tasks()

        self.assertFalse(thread.is_alive())
        self.assertTrue(self.store.is_shutting_down())


class OrphanRecoveryTest(unittest.TestCase):
    """Restart cleanup must never kill a process that merely reuses a PID."""

    def setUp(self) -> None:
        self.procs: list[subprocess.Popen] = []

    def tearDown(self) -> None:
        for proc in self.procs:
            if proc.poll() is None:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except (OSError, ProcessLookupError, PermissionError):
                    pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass

    def _spawn(self) -> subprocess.Popen:
        proc = subprocess.Popen(
            ["/bin/sleep", "30"], start_new_session=True
        )
        self.procs.append(proc)
        return proc

    @staticmethod
    def _command(proc: subprocess.Popen) -> str:
        return " ".join(str(part) for part in proc.args)

    def test_command_match_handles_shebang_prefix_and_rejects_noise(
        self,
    ) -> None:
        inner = (
            "/Users/example/.dsh/bin/dsh --profile headless "
            "--permission-mode workspace-write --approval-policy never "
            + "任务" * 40
        )
        self.assertTrue(
            role_a2a._looks_like_bridge_process(inner, inner)
        )
        self.assertTrue(
            role_a2a._looks_like_bridge_process(
                inner, f"/usr/bin/env node {inner}"
            )
        )
        self.assertTrue(
            role_a2a._looks_like_bridge_process(inner, f"node {inner}")
        )
        self.assertFalse(
            role_a2a._looks_like_bridge_process(
                inner,
                "node /usr/bin/other --some unrelated long command "
                + "x" * 80,
            )
        )
        # A trivially short command only matches exactly; it must not match
        # an unrelated line that merely contains it.
        self.assertFalse(
            role_a2a._looks_like_bridge_process(
                "/bin/sleep 30", "node /bin/sleep 30"
            )
        )
        self.assertTrue(
            role_a2a._looks_like_bridge_process(
                "/bin/sleep 30", "/bin/sleep 30"
            )
        )

    def test_matching_fingerprint_is_killed(self) -> None:
        proc = self._spawn()
        role_a2a._terminate_orphan(
            proc.pid,
            os.getpgid(proc.pid),
            self._command(proc),
            role_a2a._now_iso(),
        )
        proc.wait(timeout=10)
        self.assertIsNotNone(proc.returncode)

    def test_command_mismatch_survives(self) -> None:
        proc = self._spawn()
        role_a2a._terminate_orphan(
            proc.pid,
            os.getpgid(proc.pid),
            "/bin/sleep 999",
            role_a2a._now_iso(),
        )
        time.sleep(0.5)
        self.assertIsNone(proc.poll())

    def test_stale_started_at_survives_pid_reuse(self) -> None:
        proc = self._spawn()
        stale = (
            datetime.now(UTC) - timedelta(hours=1)
        ).isoformat(timespec="seconds").replace("+00:00", "Z")
        role_a2a._terminate_orphan(
            proc.pid, os.getpgid(proc.pid), self._command(proc), stale
        )
        time.sleep(0.5)
        self.assertIsNone(proc.poll())

    def test_sandbox_wrapped_orphan_matches_inner_command(self) -> None:
        # Production spawns through ``sandbox-exec``, which execs the target:
        # ``ps`` shows the inner command while ``runs.command`` must record
        # that same inner form or recovery can never kill the paid CLI.
        profile = "(version 1)\n(allow default)"
        proc = subprocess.Popen(
            ["/usr/bin/sandbox-exec", "-p", profile, "/bin/sleep", "30"],
            start_new_session=True,
        )
        self.procs.append(proc)
        deadline = time.monotonic() + 5
        actual = ""
        while time.monotonic() < deadline:
            elapsed, actual = role_a2a._process_fingerprint(proc.pid)
            if elapsed is not None and "/bin/sleep" in actual:
                break
            time.sleep(0.05)
        self.assertIn("/bin/sleep 30", actual)
        role_a2a._terminate_orphan(
            proc.pid,
            os.getpgid(proc.pid),
            "/bin/sleep 30",
            role_a2a._now_iso(),
        )
        proc.wait(timeout=10)
        self.assertIsNotNone(proc.returncode)

    def test_attach_proc_stores_the_provided_inner_command(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = role_a2a.TaskStore(Path(tmp.name) / "state")
        proc = self._spawn()
        store.attach_proc(
            "inner-command-task", proc, command="/bin/sleep 30"
        )
        row = store._db.execute(
            "SELECT command FROM runs WHERE task_id = ?",
            ("inner-command-task",),
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["command"], "/bin/sleep 30")

    def test_recovery_row_mismatch_leaves_process_alive(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        state = Path(tmp.name) / "state"
        store = role_a2a.TaskStore(state)
        proc = self._spawn()
        store._db.execute(
            "INSERT INTO runs "
            "(task_id, pid, pgid, command, started_at, ended_at) "
            "VALUES (?, ?, ?, ?, ?, NULL)",
            (
                "orphan-task",
                proc.pid,
                os.getpgid(proc.pid),
                "/bin/sleep 999",
                role_a2a._now_iso(),
            ),
        )
        store._db.commit()

        role_a2a.TaskStore(state)  # recovery runs on startup

        time.sleep(0.5)
        self.assertIsNone(proc.poll())


class RoleTimeoutTest(unittest.TestCase):
    """The bridge's kill limit must outlast the app's own role timeout.

    The app gives every role agent a per-agent timeout (900s in the live
    config) and, when it expires, sends a best-effort CancelTask.  If the
    bridge's limit is shorter, the bridge kills the paid CLI first and the app
    never reaches its own timeout.
    """

    LIVE_CONFIG = Path.home() / ".config" / "superagent" / "config.toml"
    ROLE_BRIDGE = "http://127.0.0.1:9901"

    def _live_role_timeouts(self) -> list[int]:
        with self.LIVE_CONFIG.open("rb") as handle:
            config = tomllib.load(handle)
        return [
            int(agent.get("timeout_seconds", 300))
            for agent in config.get("agents", [])
            if str(agent.get("endpoint", "")).startswith(self.ROLE_BRIDGE)
        ]

    @unittest.skipUnless(
        LIVE_CONFIG.is_file(), "the live SuperAgent config is not installed"
    )
    def test_default_timeout_exceeds_every_live_role_timeout(self) -> None:
        timeouts = self._live_role_timeouts()
        self.assertTrue(timeouts, "no agent in the live config points at 9901")
        longest = max(timeouts)
        self.assertGreaterEqual(
            role_a2a.DEFAULT_TIMEOUT,
            longest + role_a2a.TIMEOUT_MARGIN,
            f"role agents wait {longest}s in the app, so the bridge must not "
            f"kill at {role_a2a.DEFAULT_TIMEOUT}s",
        )

    def test_margin_is_a_positive_number_of_seconds(self) -> None:
        self.assertGreater(role_a2a.TIMEOUT_MARGIN, 0)

    def test_parser_default_is_the_constant(self) -> None:
        """A bridge started without ``--timeout`` uses the constant."""
        args = role_a2a.build_parser().parse_args([])
        self.assertEqual(args.timeout, role_a2a.DEFAULT_TIMEOUT)


if __name__ == "__main__":
    unittest.main()
