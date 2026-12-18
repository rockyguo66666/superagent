"""Unit tests for the DSH / Codex / OpenCode A2A executor bridge."""

from __future__ import annotations

import json
import os
import secrets
import stat
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.request
import uuid
from pathlib import Path

import cli_a2a
import role_a2a

FAKE_CLI = r'''#!/usr/bin/env python3
import json, os, sys, time
args = sys.argv[1:]
env_keys = ("HOME", "CODEX_HOME", "XDG_CONFIG_HOME", "DSH_HOME",
            "MAGPIE_GATEWAY_KEY", "FAKE_ARGS_FILE", "FAKE_USAGE_LOG", "PATH")
with open(os.environ["FAKE_ARGS_FILE"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps({
        "argv": args,
        "cwd": os.getcwd(),
        "env": {key: os.environ.get(key) for key in env_keys},
    }, ensure_ascii=False) + "\n")


def backend():
    if os.environ.get("DSH_HOME"):
        return "dsh"
    if os.environ.get("CODEX_HOME"):
        return "codex"
    if os.environ.get("XDG_CONFIG_HOME"):
        return "opencode"
    return "unknown"


def write_usage(rows, credits):
    path = os.environ.get("FAKE_USAGE_LOG")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as fh:
        for index in range(rows):
            fh.write(json.dumps({
                "t": "2026-12-13T12:00:0%d+08:00" % index,
                "agent": backend(),
                "provider": "fake",
                "model": "fake-model",
                "in": 10,
                "out": 5,
                "cache_read": 1,
                "cache_write": 2,
                "credits": credits,
                "status": 200,
            }) + "\n")


if any("SLEEP" in a for a in args):
    time.sleep(30)
if any("BUDGET" in a for a in args):
    write_usage(2, 5.0)
    time.sleep(30)
if any("USAGE" in a for a in args):
    write_usage(1, 0.75)
if any("WRITE" in a for a in args):
    with open(os.path.join(os.getcwd(), "out.txt"), "w", encoding="utf-8") as fh:
        fh.write("written by fake cli\n")
result = {
    "status": "done",
    "summary": "已完成。",
    "actions": ["写了一个文件"],
    "files_changed": ["out.txt"],
    "tests": ["make test"],
    "blockers": [],
    "question": "",
    "reason": "",
}
is_continuation = any("用户补充" in a for a in args)
if any("ASK" in a for a in args) and not is_continuation:
    result.update(status="input_required", summary="", question="请补充目标。")
elif any("REJECT" in a for a in args):
    result.update(status="rejected", summary="", reason="超出工作区边界。")
elif any("BLOCK" in a for a in args):
    result.update(status="blocked", summary="", reason="缺依赖。")
elif any("TEXT" in a for a in args):
    print("这是纯文本结果")
    sys.exit(0)
elif any("FAIL" in a for a in args):
    sys.stderr.write("boom\n")
    sys.exit(3)
if "--output-last-message" in args:
    path = args[args.index("--output-last-message") + 1]
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(result, ensure_ascii=False))
    print("progress")
else:
    print(json.dumps(result, ensure_ascii=False))
'''

FAKE_SANDBOX_EXEC = r'''#!/usr/bin/env python3
import json, os, sys
with open(os.environ["FAKE_SANDBOX_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps(sys.argv[1:], ensure_ascii=False) + "\n")
os.execv("/usr/bin/sandbox-exec", ["/usr/bin/sandbox-exec", *sys.argv[1:]])
'''

TOKEN: str | None = None


def _post_response(
    port: int,
    slug: str,
    method: str,
    params: dict,
    headers_extra: dict[str, str] | None = None,
) -> tuple[int, dict]:
    payload = json.dumps(
        {"jsonrpc": "2.0", "id": "r1", "method": method, "params": params}
    ).encode("utf-8")
    headers = {"Content-Type": "application/json", "A2A-Version": "1.0"}
    if TOKEN:
        headers["Authorization"] = f"Bearer {TOKEN}"
    if headers_extra:
        headers.update(headers_extra)
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/{slug}/",
        data=payload,
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(
                response.read().decode("utf-8")
            )
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def _post(port: int, slug: str, method: str, params: dict) -> dict:
    status, body = _post_response(port, slug, method, params)
    if status != 200:
        raise AssertionError(f"unexpected HTTP {status}: {body}")
    return body


def _get_json(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=5) as response:
        return json.loads(response.read().decode("utf-8"))


class CliBridgeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        global TOKEN
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        cls.args_file = root / "args.jsonl"
        cls.usage_log = root / "usage.jsonl"
        fake = root / "fake-cli"
        fake.write_text(FAKE_CLI, encoding="utf-8")
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        os.environ["FAKE_ARGS_FILE"] = str(cls.args_file)
        os.environ["FAKE_USAGE_LOG"] = str(cls.usage_log)
        # A DSH home of our own: the bridge reads the gateway key from
        # ``<DSH_HOME>/.env``, and the suite must never load the real one.
        cls.dsh_home = root / "dsh-home"
        cls.dsh_home.mkdir()
        (cls.dsh_home / ".env").write_text(
            "MAGPIE_GATEWAY_KEY=test-only-key\n", encoding="utf-8"
        )
        os.environ["DSH_HOME"] = str(cls.dsh_home)
        cls.token = secrets.token_urlsafe(18)
        token_file = root / "token"
        token_file.write_text(cls.token, encoding="utf-8")
        TOKEN = cls.token
        args = cli_a2a.build_parser().parse_args(
            [
                "--port",
                "0",
                "--workspace",
                str(root / "ws"),
                "--state-dir",
                str(root / "state"),
                "--timeout",
                "10",
                "--dsh-bin",
                str(fake),
                "--codex-bin",
                str(fake),
                "--opencode-bin",
                str(fake),
                "--token-file",
                str(token_file),
                "--usage-log",
                str(cls.usage_log),
                "--pass-env",
                "FAKE_ARGS_FILE",
                "--pass-env",
                "FAKE_USAGE_LOG",
            ]
        )
        cls.server = cli_a2a.build_server(args)
        cls.args = args
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(
            target=cls.server.serve_forever, name="cli-test", daemon=True
        )
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        global TOKEN
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)
        cls.tmp.cleanup()
        os.environ.pop("FAKE_ARGS_FILE", None)
        os.environ.pop("FAKE_USAGE_LOG", None)
        os.environ.pop("DSH_HOME", None)
        TOKEN = None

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
        return body["result"]["task"]

    def _wait(
        self, task_id: str, slug: str, timeout: float = 10.0
    ) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            task = _post(self.port, slug, "GetTask", {"id": task_id})["result"]
            if task["status"]["state"] in (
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

    def _wait_idle(self, slug: str, timeout: float = 5.0) -> None:
        lock = self.server.run_locks[slug]
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and lock.locked():
            time.sleep(0.05)
        self.assertFalse(lock.locked(), f"{slug} lock was not released")

    def _records(self) -> list[dict]:
        return [
            json.loads(line)
            for line in self.args_file.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def _run(
        self,
        slug: str,
        text: str,
        context: str,
        *,
        metadata: dict | None = None,
    ) -> tuple[dict, dict]:
        task = self._wait(
            self._send(slug, text, context, metadata=metadata)["id"], slug
        )
        return task, self._records()[-1]

    def test_cards(self) -> None:
        for slug in ("dsh", "codex", "opencode"):
            card = _get_json(
                f"http://127.0.0.1:{self.port}/{slug}/.well-known/agent-card.json"
            )
            self.assertEqual(
                card["supportedInterfaces"][0]["url"],
                f"http://127.0.0.1:{self.port}/{slug}/",
            )
            self.assertEqual(
                card["supportedInterfaces"][0]["protocolVersion"], "1.0"
            )
            self.assertNotIn("protocolVersion", card)
            self.assertIn("执行 Agent", card["name"])

    def test_readyz_reports_checks(self) -> None:
        body = _get_json(f"http://127.0.0.1:{self.port}/dsh/readyz")
        self.assertEqual(body["agent"], "dsh")
        self.assertTrue(body["checks"]["binary"])
        self.assertTrue(body["checks"]["workspace"])
        self.assertTrue(body["checks"]["runtime"])
        self.assertTrue(body["checks"]["sandbox"])
        self.assertEqual(body["ready"], all(body["checks"].values()))

    def test_readyz_degrades_when_binary_missing(self) -> None:
        original = self.args.dsh_bin
        self.args.dsh_bin = str(Path(self.tmp.name) / "missing-dsh")
        try:
            body = _get_json(f"http://127.0.0.1:{self.port}/dsh/readyz")
            self.assertFalse(body["checks"]["binary"])
            self.assertFalse(body["ready"])
        finally:
            self.args.dsh_bin = original

    def test_rpc_requires_bearer_token(self) -> None:
        params = {"id": "missing-task"}
        status, body = _post_response(
            self.port,
            "dsh",
            "GetTask",
            params,
            headers_extra={"Authorization": ""},
        )
        self.assertEqual(status, 401)
        status, body = _post_response(
            self.port,
            "dsh",
            "GetTask",
            params,
            headers_extra={"Authorization": "Bearer wrong-token"},
        )
        self.assertEqual(status, 401)
        body = _post(self.port, "dsh", "GetTask", params)
        self.assertEqual(body["error"]["code"], -32001)

    def test_executor_env_is_isolated(self) -> None:
        base = self.args.state_dir / "runtime"
        _, dsh_record = self._run("dsh", "请执行", "ctx-env-dsh")
        self.assertEqual(
            dsh_record["env"]["HOME"], str(base / "dsh" / "home")
        )
        self.assertEqual(
            dsh_record["env"]["DSH_HOME"], str(self.dsh_home)
        )
        self.assertEqual(
            dsh_record["env"]["FAKE_ARGS_FILE"], str(self.args_file)
        )
        _, codex_record = self._run("codex", "请执行", "ctx-env-codex")
        self.assertEqual(
            codex_record["env"]["HOME"], str(base / "codex" / "home")
        )
        self.assertEqual(
            codex_record["env"]["CODEX_HOME"],
            str(base / "codex" / "codex-home"),
        )
        _, opencode_record = self._run(
            "opencode", "请执行", "ctx-env-opencode"
        )
        self.assertEqual(
            opencode_record["env"]["XDG_CONFIG_HOME"],
            str(base / "opencode" / "config"),
        )

    def test_workspace_diff_artifact(self) -> None:
        marker = self.args.workspace / "dsh" / "out.txt"
        marker.unlink(missing_ok=True)
        task, _ = self._run("dsh", "WRITE 执行", "ctx-diff")
        self.assertEqual(task["status"]["state"], "TASK_STATE_COMPLETED")
        names = [artifact["name"] for artifact in task["artifacts"]]
        self.assertIn("dsh-result.json", names)
        self.assertIn("workspace-diff.json", names)
        diff = next(
            artifact
            for artifact in task["artifacts"]
            if artifact["name"] == "workspace-diff.json"
        )
        payload = json.loads(diff["parts"][0]["text"])
        self.assertIn("out.txt", payload["added"])
        self.assertFalse(payload["truncated"])

    def test_shutdown_kills_running_task(self) -> None:
        root = Path(self.tmp.name) / "shutdown"
        fake = Path(self.tmp.name) / "fake-cli"
        args = cli_a2a.build_parser().parse_args(
            [
                "--port",
                "0",
                "--workspace",
                str(root / "ws"),
                "--state-dir",
                str(root / "state"),
                "--timeout",
                "30",
                "--dsh-bin",
                str(fake),
                "--usage-log",
                str(root / "usage.jsonl"),
                "--pass-env",
                "FAKE_ARGS_FILE",
            ]
        )
        server = cli_a2a.build_server(args)
        port = server.server_address[1]
        thread = threading.Thread(
            target=server.serve_forever, name="cli-shutdown", daemon=True
        )
        thread.start()
        try:
            task = _post(
                port,
                "dsh",
                "SendMessage",
                {
                    "message": {
                        "role": "ROLE_USER",
                        "parts": [{"text": "SLEEP 执行"}],
                        "messageId": "m-shutdown",
                        "contextId": "ctx-shutdown",
                    },
                    "configuration": {"returnImmediately": True},
                },
            )["result"]["task"]
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                runtime = server.store._runtime.get(task["id"])
                if runtime and runtime.get("proc") is not None:
                    break
                time.sleep(0.05)
            else:
                self.fail("CLI process was never attached")
            server.close_tasks()
            detail = server.store.snapshot(task["id"])
            self.assertEqual(
                detail["status"]["state"], "TASK_STATE_FAILED"
            )
            self.assertIn(
                "桥已停止",
                detail["status"]["message"]["parts"][0]["text"],
            )
            deadline = time.monotonic() + 5
            while (
                time.monotonic() < deadline
                and server.run_locks["dsh"].locked()
            ):
                time.sleep(0.05)
            self.assertFalse(server.run_locks["dsh"].locked())
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_dsh_completed(self) -> None:
        task, record = self._run("dsh", "请执行", "ctx-dsh")
        self.assertEqual(task["status"]["state"], "TASK_STATE_COMPLETED")
        self.assertEqual(task["artifacts"][0]["name"], "dsh-result.json")
        self.assertEqual(
            record["cwd"], str(self.args.workspace / "dsh")
        )
        argv = record["argv"]
        self.assertIn("--profile", argv)
        self.assertIn("headless", argv)
        self.assertEqual(
            argv[argv.index("--permission-mode") + 1], "workspace-write"
        )
        self.assertEqual(
            argv[argv.index("--approval-policy") + 1], "never"
        )

    def test_runs_records_inner_command_not_sandbox_wrapper(self) -> None:
        # ``ps`` sees the post-exec inner command, so orphan recovery only
        # works when the runs row stores that form rather than the
        # ``sandbox-exec -p <profile>`` wrapper.
        task, _ = self._run("dsh", "请执行", "ctx-inner-command")
        row = self.server.store._db.execute(
            "SELECT command FROM runs WHERE task_id = ?", (task["id"],)
        ).fetchone()
        self.assertIsNotNone(row)
        command = row["command"]
        self.assertNotIn("sandbox-exec", command)
        self.assertTrue(command.startswith(str(self.args.dsh_bin)))
        self.assertIn("--permission-mode workspace-write", command)

    def test_codex_completed(self) -> None:
        task, record = self._run("codex", "请执行", "ctx-codex")
        self.assertEqual(task["status"]["state"], "TASK_STATE_COMPLETED")
        self.assertEqual(task["artifacts"][0]["name"], "codex-result.json")
        argv = record["argv"]
        self.assertEqual(argv[0], "exec")
        self.assertNotIn("-p", argv)
        self.assertIn("model_provider=magpie", argv)
        self.assertIn("model=workbuddy/deepseek-v4.1-flash", argv)
        self.assertEqual(argv[argv.index("--sandbox") + 1], "workspace-write")
        self.assertEqual(
            argv[argv.index("-C") + 1], str(self.args.workspace / "codex")
        )
        self.assertIn("--output-schema", argv)
        self.assertIn("--output-last-message", argv)
        self.assertIn("mcp_servers={}", argv)
        # Run files live in codex's own runtime and are cleaned up afterwards;
        # the shared state/runs dir must not exist at all.
        runtime_runs = (
            self.args.state_dir / "runtime" / "codex" / "runs"
        )
        self.assertEqual(
            list(runtime_runs.glob("codex-*-last.json")), []
        )
        self.assertFalse((self.args.state_dir / "runs").exists())

    def test_codex_run_files_use_own_runtime(self) -> None:
        agent = self.server.roles["codex"]
        cmd, last_path = cli_a2a.build_cli_command(
            self.args, agent, "prompt", "task-runs"
        )
        expected = self.args.state_dir / "runtime" / "codex" / "runs"
        self.assertEqual(last_path.parent, expected)
        schema_path = Path(cmd[cmd.index("--output-schema") + 1])
        self.assertEqual(schema_path.parent, expected)
        self.assertTrue(schema_path.is_file())
        self.assertFalse((self.args.state_dir / "runs").exists())
        schema_path.unlink(missing_ok=True)

    def test_opencode_completed(self) -> None:
        task, record = self._run("opencode", "请执行", "ctx-opencode")
        self.assertEqual(task["status"]["state"], "TASK_STATE_COMPLETED")
        self.assertEqual(task["artifacts"][0]["name"], "opencode-result.json")
        self.assertEqual(
            record["cwd"], str(self.args.workspace / "opencode")
        )
        argv = record["argv"]
        self.assertEqual(argv[0], "run")
        self.assertEqual(
            argv[argv.index("--dir") + 1],
            str(self.args.workspace / "opencode"),
        )
        # ``--pure`` skips external plugins, and the magpie provider's models
        # come from the copied ``plugins/magpie-models.js``: with ``--pure``
        # the provider has no models and ``opencode run`` dies with
        # "Provider not found" (reported as UnknownError by its server).
        self.assertNotIn("--pure", argv)
        self.assertIn("--auto", argv)

    def test_opencode_command_is_bare(self) -> None:
        agent = self.server.roles["opencode"]
        cmd, last_path = cli_a2a.build_cli_command(
            self.args, agent, "prompt", "task-1"
        )
        self.assertIsNone(last_path)
        self.assertEqual(cmd[0], self.args.opencode_bin)
        self.assertNotIn(self.args.sandbox_exec, cmd)

    def test_only_dsh_gets_the_gateway_key(self) -> None:
        """The key is read from ``<DSH_HOME>/.env`` for DSH alone.

        DSH cannot read that file inside the sandbox, and its magpie route
        names this variable, so without it the run fails with
        ``MISSING_CREDENTIAL``.  Codex and OpenCode carry their own copies.
        """
        _, dsh_record = self._run("dsh", "请执行", "ctx-key-dsh")
        _, codex_record = self._run("codex", "请执行", "ctx-key-codex")
        _, opencode_record = self._run("opencode", "请执行", "ctx-key-opencode")
        self.assertEqual(
            dsh_record["env"]["MAGPIE_GATEWAY_KEY"], "test-only-key"
        )
        self.assertIsNone(codex_record["env"]["MAGPIE_GATEWAY_KEY"])
        self.assertIsNone(opencode_record["env"]["MAGPIE_GATEWAY_KEY"])

    def test_input_required_then_continue(self) -> None:
        first = self._wait(
            self._send("dsh", "ASK 执行", "ctx-input")["id"], "dsh"
        )
        self.assertEqual(first["status"]["state"], "TASK_STATE_INPUT_REQUIRED")
        self.assertEqual(
            first["status"]["message"]["parts"][0]["text"], "请补充目标。"
        )
        second = self._send(
            "dsh", "目标：写一个 hello.txt", None, task_id=first["id"]
        )
        self.assertEqual(second["id"], first["id"])
        second = self._wait(second["id"], "dsh")
        self.assertEqual(second["status"]["state"], "TASK_STATE_COMPLETED")
        self.assertGreaterEqual(len(second["history"]), 4)
        prompt = self._records()[-1]["argv"][-1]
        self.assertIn("用户补充", prompt)
        self.assertIn("ASK 执行", prompt)
        self.assertIn("目标：写一个 hello.txt", prompt)

    def test_rejected_is_terminal(self) -> None:
        task = self._wait(
            self._send("codex", "REJECT 执行", "ctx-reject")["id"], "codex"
        )
        self.assertEqual(task["status"]["state"], "TASK_STATE_REJECTED")
        self.assertTrue(
            task["status"]["message"]["parts"][0]["text"].startswith("已拒绝：")
        )
        followup = _post(
            self.port,
            "codex",
            "SendMessage",
            {
                "message": {
                    "role": "ROLE_USER",
                    "parts": [{"text": "再试"}],
                    "messageId": "m2",
                    "taskId": task["id"],
                }
            },
        )
        self.assertEqual(followup["error"]["code"], -32004)
        cancel = _post(self.port, "codex", "CancelTask", {"id": task["id"]})
        self.assertEqual(cancel["error"]["code"], -32002)

    def test_blocked_fails(self) -> None:
        task = self._wait(
            self._send("opencode", "BLOCK 执行", "ctx-block")["id"],
            "opencode",
        )
        self.assertEqual(task["status"]["state"], "TASK_STATE_FAILED")
        self.assertIn(
            "执行受阻：缺依赖", task["status"]["message"]["parts"][0]["text"]
        )

    def test_text_output_artifact(self) -> None:
        task = self._wait(
            self._send("dsh", "TEXT 执行", "ctx-text")["id"], "dsh"
        )
        self.assertEqual(task["status"]["state"], "TASK_STATE_FAILED")
        message = task["status"]["message"]["parts"][0]["text"]
        self.assertIn("invalid_output", message)
        self.assertEqual(task["artifacts"][0]["name"], "result.md")
        self.assertEqual(
            task["artifacts"][0]["parts"][0]["mediaType"], "text/markdown"
        )
        self.assertIn("纯文本结果", task["artifacts"][0]["parts"][0]["text"])

    def test_nonzero_exit_fails(self) -> None:
        task = self._wait(
            self._send("codex", "FAIL 执行", "ctx-fail")["id"], "codex"
        )
        self.assertEqual(task["status"]["state"], "TASK_STATE_FAILED")
        message = task["status"]["message"]["parts"][0]["text"]
        self.assertIn("退出码 3", message)
        self.assertIn("boom", message)
        names = [item["name"] for item in task["artifacts"]]
        self.assertIn("usage.json", names)
        self.assertIn("workspace-diff.json", names)

    def test_verify_command_pass(self) -> None:
        marker = self.args.workspace / "dsh" / "out.txt"
        marker.unlink(missing_ok=True)
        task, _ = self._run(
            "dsh",
            "WRITE 请执行",
            "ctx-verify-ok",
            metadata={"verifyCommand": 'grep -q "written by fake cli" out.txt'},
        )
        self.assertEqual(task["status"]["state"], "TASK_STATE_COMPLETED")
        artifacts = {item["name"]: item for item in task["artifacts"]}
        self.assertEqual(
            set(artifacts),
            {
                "dsh-result.json",
                "verification.json",
                "usage.json",
                "workspace-diff.json",
            },
        )
        verification = json.loads(
            artifacts["verification.json"]["parts"][0]["text"]
        )
        self.assertEqual(verification["exitCode"], 0)
        self.assertFalse(verification["timedOut"])
        self.assertEqual(verification["stdout"], "")
        self.assertEqual(
            verification["command"],
            'grep -q "written by fake cli" out.txt',
        )
        result = json.loads(
            artifacts["dsh-result.json"]["parts"][0]["text"]
        )
        self.assertEqual(result["status"], "done")

    def test_verify_command_failure(self) -> None:
        task, _ = self._run(
            "codex",
            "请执行",
            "ctx-verify-fail",
            metadata={"verifyCommand": "exit 7"},
        )
        self.assertEqual(task["status"]["state"], "TASK_STATE_FAILED")
        message = task["status"]["message"]["parts"][0]["text"]
        self.assertIn("verification_failed", message)
        self.assertIn("验收失败", message)
        self.assertIn("退出码 7", message)
        self.assertEqual(
            task["metadata"]["errorCode"], "verification_failed"
        )
        artifacts = {item["name"]: item for item in task["artifacts"]}
        self.assertIn("codex-result.json", artifacts)
        self.assertIn("verification.json", artifacts)
        self.assertIn("usage.json", artifacts)
        self.assertIn("workspace-diff.json", artifacts)
        verification = json.loads(
            artifacts["verification.json"]["parts"][0]["text"]
        )
        self.assertEqual(verification["exitCode"], 7)
        self.assertFalse(verification["timedOut"])

    def test_budget_exceeded_kills_executor(self) -> None:
        started = time.monotonic()
        task, _ = self._run(
            "dsh",
            "BUDGET 执行",
            "ctx-budget",
            metadata={"budgetCredits": 1.0},
        )
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 10.0)
        self.assertEqual(task["status"]["state"], "TASK_STATE_FAILED")
        message = task["status"]["message"]["parts"][0]["text"]
        self.assertIn("budget_exceeded", message)
        self.assertIn("已超出预算", message)
        self.assertEqual(task["metadata"]["errorCode"], "budget_exceeded")
        usage = next(
            item
            for item in task["artifacts"]
            if item["name"] == "usage.json"
        )
        payload = json.loads(usage["parts"][0]["text"])
        self.assertEqual(payload["requests"], 2)
        self.assertGreater(payload["credits"], 1.0)
        self.assertAlmostEqual(payload["credits"], 10.0)

    def _standalone_agent(
        self, root: Path, slug: str = "dsh"
    ) -> cli_a2a.CliAgent:
        workspace = root / "ws" / slug
        workspace.mkdir(parents=True, exist_ok=True)
        return cli_a2a.CliAgent(
            slug=slug,
            name=f"Fake {slug}",
            description="fake executor",
            backend=slug,
            workspace=workspace,
            artifact_name=f"{slug}-result.json",
        )

    def test_shutdown_prevents_spawning_cli(self) -> None:
        root = Path(self.tmp.name) / "shutdown-spawn"
        fake = Path(self.tmp.name) / "fake-cli"
        args = cli_a2a.build_parser().parse_args(
            [
                "--agents",
                "dsh",
                "--workspace",
                str(root / "ws"),
                "--state-dir",
                str(root / "state"),
                "--timeout",
                "10",
                "--dsh-bin",
                str(fake),
                "--usage-log",
                str(root / "usage.jsonl"),
                "--pass-env",
                "FAKE_ARGS_FILE",
            ]
        )
        # build_server() normally normalizes these two paths.
        args.state_dir = Path(args.state_dir).expanduser()
        args.workspace = Path(args.workspace).expanduser().resolve()
        store = role_a2a.TaskStore(Path(args.state_dir))
        agent = self._standalone_agent(root)
        task, _, _, _ = store.create(
            "dsh", "ctx-shutdown-spawn", "WRITE 执行"
        )
        calls_before = len(self._records())
        store.begin_shutdown()

        cli_a2a.run_cli_task(args, agent, store, task["id"], "WRITE 执行")

        snapshot = store.snapshot(task["id"])
        self.assertEqual(
            snapshot["status"]["state"], role_a2a.TASK_STATE_FAILED
        )
        self.assertIn(
            "桥已停止",
            snapshot["status"]["message"]["parts"][0]["text"],
        )
        self.assertTrue(store.is_shutting_down())
        # Nothing was spawned: no CLI invocation and no workspace marker.
        self.assertEqual(len(self._records()), calls_before)
        self.assertFalse((agent.workspace / "out.txt").exists())

    def test_budget_final_poll_failure_still_finishes(self) -> None:
        root = Path(self.tmp.name) / "budget-final-poll"
        fake = Path(self.tmp.name) / "fake-cli"
        args = cli_a2a.build_parser().parse_args(
            [
                "--agents",
                "dsh",
                "--workspace",
                str(root / "ws"),
                "--state-dir",
                str(root / "state"),
                "--timeout",
                "10",
                "--dsh-bin",
                str(fake),
                "--usage-log",
                str(self.usage_log),
                "--pass-env",
                "FAKE_ARGS_FILE",
                "--pass-env",
                "FAKE_USAGE_LOG",
            ]
        )
        # build_server() normally normalizes these two paths.
        args.state_dir = Path(args.state_dir).expanduser()
        args.workspace = Path(args.workspace).expanduser().resolve()
        store = role_a2a.TaskStore(Path(args.state_dir))
        agent = self._standalone_agent(root)
        task, _, _, _ = store.create(
            "dsh", "ctx-budget-final-poll", "BUDGET 执行"
        )
        original = cli_a2a._poll_usage

        def fake_poll(tracker: object) -> dict:
            # The monitor sees real totals and trips the budget; the runner's
            # final poll degrades to {} as if the log became unreadable.
            if threading.current_thread().name.startswith("budget-"):
                return original(tracker)
            return {}

        cli_a2a._poll_usage = fake_poll
        try:
            cli_a2a.run_cli_task(
                args,
                agent,
                store,
                task["id"],
                "BUDGET 执行",
                {"budgetCredits": 1.0},
            )
        finally:
            cli_a2a._poll_usage = original

        snapshot = store.snapshot(task["id"])
        self.assertEqual(
            snapshot["status"]["state"], role_a2a.TASK_STATE_FAILED
        )
        text = snapshot["status"]["message"]["parts"][0]["text"]
        self.assertIn("budget_exceeded", text)
        self.assertIn("credits 0", text)
        self.assertEqual(
            snapshot["metadata"]["errorCode"], "budget_exceeded"
        )
        names = [item["name"] for item in snapshot["artifacts"]]
        self.assertIn("usage.json", names)

    def test_timeout_includes_usage_artifact(self) -> None:
        root = Path(self.tmp.name) / "timeout"
        fake = Path(self.tmp.name) / "fake-cli"
        args = cli_a2a.build_parser().parse_args(
            [
                "--port",
                "0",
                "--agents",
                "dsh",
                "--workspace",
                str(root / "ws"),
                "--state-dir",
                str(root / "state"),
                "--timeout",
                "1",
                "--dsh-bin",
                str(fake),
                "--usage-log",
                str(root / "usage.jsonl"),
                "--pass-env",
                "FAKE_ARGS_FILE",
            ]
        )
        server = cli_a2a.build_server(args)
        port = server.server_address[1]
        thread = threading.Thread(
            target=server.serve_forever, name="cli-timeout", daemon=True
        )
        thread.start()
        try:
            body = _post(
                port,
                "dsh",
                "SendMessage",
                {
                    "message": {
                        "role": "ROLE_USER",
                        "parts": [{"text": "SLEEP 执行"}],
                        "messageId": f"timeout-{uuid.uuid4()}",
                        "contextId": "ctx-timeout",
                    },
                    "configuration": {"returnImmediately": True},
                },
            )
            task_id = body["result"]["task"]["id"]
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                task = _post(
                    port, "dsh", "GetTask", {"id": task_id}
                )["result"]
                if task["status"]["state"] == "TASK_STATE_FAILED":
                    break
                time.sleep(0.05)
            self.assertEqual(task["status"]["state"], "TASK_STATE_FAILED")
            self.assertIn(
                "超时",
                task["status"]["message"]["parts"][0]["text"],
            )
            names = [item["name"] for item in task["artifacts"]]
            self.assertIn("usage.json", names)
            self.assertIn("workspace-diff.json", names)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_usage_artifact_on_completion(self) -> None:
        task, _ = self._run("codex", "USAGE 请执行", "ctx-usage")
        self.assertEqual(task["status"]["state"], "TASK_STATE_COMPLETED")
        usage = next(
            item
            for item in task["artifacts"]
            if item["name"] == "usage.json"
        )
        self.assertEqual(usage["parts"][0]["mediaType"], "application/json")
        payload = json.loads(usage["parts"][0]["text"])
        self.assertEqual(payload["requests"], 1)
        self.assertEqual(payload["errors"], 0)
        self.assertEqual(payload["in"], 10)
        self.assertEqual(payload["out"], 5)
        self.assertEqual(payload["cache_read"], 1)
        self.assertEqual(payload["cache_write"], 2)
        self.assertAlmostEqual(payload["credits"], 0.75)
        self.assertEqual(
            payload["by_model"],
            {"fake-model": {"requests": 1, "credits": 0.75}},
        )
        self.assertEqual(
            payload["first_at"], "2026-12-13T12:00:00+08:00"
        )
        self.assertEqual(payload["last_at"], "2026-12-13T12:00:00+08:00")

    def test_invalid_metadata_network(self) -> None:
        calls_before = len(self._records())
        task = self._wait(
            self._send(
                "dsh",
                "请执行",
                "ctx-bad-network",
                metadata={"network": "public"},
            )["id"],
            "dsh",
        )
        self.assertEqual(task["status"]["state"], "TASK_STATE_FAILED")
        message = task["status"]["message"]["parts"][0]["text"]
        self.assertIn("invalid_metadata", message)
        self.assertIn("network", message)
        self.assertEqual(task["metadata"]["errorCode"], "invalid_metadata")
        self.assertEqual(len(self._records()), calls_before)

    def test_invalid_metadata_budget_and_verify(self) -> None:
        for context, metadata in (
            ("ctx-bad-budget-bool", {"budgetCredits": True}),
            ("ctx-bad-budget-zero", {"budgetCredits": 0}),
            ("ctx-bad-budget-string", {"budgetCredits": "1.5"}),
            ("ctx-bad-verify", {"verifyCommand": "   "}),
        ):
            with self.subTest(metadata=metadata):
                task = self._wait(
                    self._send(
                        "codex", "请执行", context, metadata=metadata
                    )["id"],
                    "codex",
                )
                self.assertEqual(
                    task["status"]["state"], "TASK_STATE_FAILED"
                )
                self.assertIn(
                    "invalid_metadata",
                    task["status"]["message"]["parts"][0]["text"],
                )
                self.assertEqual(
                    task["metadata"]["errorCode"], "invalid_metadata"
                )

    def test_executor_commands_are_sandboxed(self) -> None:
        root = Path(self.tmp.name) / "sandboxed"
        root.mkdir()
        wrapper = root / "fake-sandbox-exec"
        wrapper.write_text(FAKE_SANDBOX_EXEC, encoding="utf-8")
        wrapper.chmod(wrapper.stat().st_mode | stat.S_IEXEC)
        sandbox_log = root / "sandbox.jsonl"
        os.environ["FAKE_SANDBOX_LOG"] = str(sandbox_log)
        fake = Path(self.tmp.name) / "fake-cli"
        args = cli_a2a.build_parser().parse_args(
            [
                "--port",
                "0",
                "--agents",
                "dsh,codex,opencode",
                "--workspace",
                str(root / "ws"),
                "--state-dir",
                str(root / "state"),
                "--timeout",
                "10",
                "--dsh-bin",
                str(fake),
                "--codex-bin",
                str(fake),
                "--opencode-bin",
                str(fake),
                "--sandbox-exec",
                str(wrapper),
                "--usage-log",
                str(root / "usage.jsonl"),
                "--pass-env",
                "FAKE_ARGS_FILE",
                "--pass-env",
                "FAKE_SANDBOX_LOG",
            ]
        )
        server = cli_a2a.build_server(args)
        port = server.server_address[1]
        thread = threading.Thread(
            target=server.serve_forever, name="cli-sandbox", daemon=True
        )
        thread.start()
        terminal = {
            "TASK_STATE_COMPLETED",
            "TASK_STATE_FAILED",
            "TASK_STATE_CANCELED",
            "TASK_STATE_REJECTED",
            "TASK_STATE_INPUT_REQUIRED",
            "TASK_STATE_AUTH_REQUIRED",
        }
        try:
            for slug in ("dsh", "codex", "opencode"):
                body = _post(
                    port,
                    slug,
                    "SendMessage",
                    {
                        "message": {
                            "role": "ROLE_USER",
                            "parts": [{"text": "请执行"}],
                            "messageId": f"sbx-{uuid.uuid4()}",
                            "contextId": f"ctx-sbx-{slug}",
                        },
                        "configuration": {"returnImmediately": True},
                    },
                )
                task_id = body["result"]["task"]["id"]
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    task = _post(
                        port, slug, "GetTask", {"id": task_id}
                    )["result"]
                    if task["status"]["state"] in terminal:
                        break
                    time.sleep(0.05)
                self.assertEqual(
                    task["status"]["state"], "TASK_STATE_COMPLETED"
                )
            calls = [
                json.loads(line)
                for line in sandbox_log.read_text(
                    encoding="utf-8"
                ).splitlines()
                if line.strip()
            ]
            self.assertEqual(len(calls), 3)
            home = Path.home().resolve()
            state = Path(args.state_dir).resolve()
            for slug, call in zip(("dsh", "codex", "opencode"), calls):
                self.assertEqual(call[0], "-p")
                profile = call[1]
                self.assertEqual(call[2], str(fake))
                self.assertIn("(deny network*)", profile)
                self.assertIn('localhost:3425', profile)
                self.assertIn("(deny file-write*)", profile)
                self.assertIn(
                    str((args.workspace / slug).resolve()), profile
                )
                # C2: the whole state tree is read-denied, except this
                # executor's own runtime (the allow comes later and wins).
                deny = f'(deny file-read* (subpath "{state}"))'
                allow = (
                    f'(allow file-read* (subpath '
                    f'"{state / "runtime" / slug}")'
                )
                self.assertIn(deny, profile)
                self.assertIn(allow, profile)
                self.assertLess(profile.index(deny), profile.index(allow))
                if slug == "dsh":
                    self.assertIn(r"\.credentials\.yaml", profile)
                    self.assertNotIn(f'(subpath "{home}/.dsh")', profile)
                else:
                    self.assertIn(f'(subpath "{home}/.dsh")', profile)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
            os.environ.pop("FAKE_SANDBOX_LOG", None)

    def test_get_task_raw_and_unknown(self) -> None:
        task = self._wait(
            self._send("dsh", "请执行", "ctx-raw")["id"], "dsh"
        )
        raw = _post(self.port, "dsh", "GetTask", {"id": task["id"]})["result"]
        self.assertNotIn("task", raw)
        self.assertEqual(raw["id"], task["id"])
        missing = _post(
            self.port, "dsh", "GetTask", {"id": "missing-task"}
        )
        self.assertEqual(missing["error"]["code"], -32001)

    def test_busy(self) -> None:
        task = self._send("codex", "SLEEP 执行", "ctx-busy")
        try:
            body = _post(
                self.port,
                "codex",
                "SendMessage",
                {
                    "message": {
                        "role": "ROLE_USER",
                        "parts": [{"text": "并发"}],
                        "messageId": "m-busy",
                        "contextId": "ctx-busy-2",
                    },
                    "configuration": {"returnImmediately": True},
                },
            )
            self.assertEqual(body["error"]["code"], -32004)
        finally:
            _post(self.port, "codex", "CancelTask", {"id": task["id"]})
            self._wait_idle("codex")

    def test_cancel(self) -> None:
        task = self._send("opencode", "SLEEP 执行", "ctx-cancel")
        time.sleep(0.3)
        result = _post(
            self.port, "opencode", "CancelTask", {"id": task["id"]}
        )["result"]
        self.assertEqual(result["status"]["state"], "TASK_STATE_CANCELED")
        self._wait(task["id"], "opencode", timeout=5)
        self._wait_idle("opencode")

    def test_duplicate_message_id_does_not_rerun(self) -> None:
        message_id = f"dup-{uuid.uuid4()}"
        first = self._wait(
            self._send(
                "dsh", "请执行", "ctx-dup", message_id=message_id
            )["id"],
            "dsh",
        )
        calls = len(self._records())
        second = self._send(
            "dsh", "请执行", "ctx-dup", message_id=message_id
        )
        self.assertEqual(second["id"], first["id"])
        self.assertEqual(second["status"]["state"], "TASK_STATE_COMPLETED")
        self.assertEqual(second["history"], first["history"])
        self.assertEqual(len(self._records()), calls)

    def test_message_metadata_reaches_runner(self) -> None:
        metadata = {
            "network": "open",
            "budgetCredits": 1,
            "verifyCommand": None,
            "custom": {"a": 1},
        }
        received: list[dict | None] = []
        original = cli_a2a.run_cli_task

        def fake_run(args, agent, store, task_id, prompt, metadata=None):
            received.append(metadata)
            store.finish(
                task_id,
                state=role_a2a.TASK_STATE_COMPLETED,
                text="ok",
            )

        cli_a2a.run_cli_task = fake_run
        try:
            body = _post(
                self.port,
                "dsh",
                "SendMessage",
                {
                    "message": {
                        "role": "ROLE_USER",
                        "parts": [{"text": "请执行"}],
                        "messageId": f"meta-{uuid.uuid4()}",
                        "contextId": "ctx-meta",
                        "metadata": metadata,
                    },
                    "configuration": {"returnImmediately": True},
                },
            )
            self.assertIn("result", body, body)
            task = body["result"]["task"]
            self._wait(task["id"], "dsh")
        finally:
            cli_a2a.run_cli_task = original
        self.assertEqual(received, [metadata])
        self.assertEqual(self.server.store.metadata(task["id"]), metadata)

    def test_codex_uses_the_requested_model(self) -> None:
        task, record = self._run(
            "codex",
            "请执行",
            "ctx-codex-model",
            metadata={"model": "workbuddy/minimax-m4"},
        )
        self.assertEqual(task["status"]["state"], "TASK_STATE_COMPLETED")
        argv = record["argv"]
        self.assertIn("model=workbuddy/minimax-m4", argv)
        self.assertNotIn("model=workbuddy/deepseek-v4.1-flash", argv)
        self.assertEqual(task["metadata"]["model"], "workbuddy/minimax-m4")

    def test_opencode_uses_the_requested_model(self) -> None:
        task, record = self._run(
            "opencode",
            "请执行",
            "ctx-opencode-model",
            metadata={"model": "magpie/workbuddy/minimax-m4"},
        )
        self.assertEqual(task["status"]["state"], "TASK_STATE_COMPLETED")
        argv = record["argv"]
        self.assertEqual(
            argv[argv.index("-m") + 1], "magpie/workbuddy/minimax-m4"
        )

    def test_no_model_metadata_keeps_the_default_command(self) -> None:
        _task, record = self._run("codex", "请执行", "ctx-codex-default")
        self.assertIn("model=workbuddy/deepseek-v4.1-flash", record["argv"])
        _task, record = self._run("opencode", "请执行", "ctx-opencode-default")
        self.assertNotIn("--model", record["argv"])
        self.assertNotIn("-m", record["argv"])

    def test_dsh_rejects_a_requested_model(self) -> None:
        calls = len(self._records())
        task = self._wait(
            self._send(
                "dsh",
                "请执行",
                "ctx-dsh-model",
                metadata={"model": "workbuddy/minimax-m4"},
            )["id"],
            "dsh",
        )
        self.assertEqual(task["status"]["state"], "TASK_STATE_FAILED")
        text = task["status"]["message"]["parts"][0]["text"]
        self.assertIn("invalid_model", text)
        self.assertEqual(task["metadata"]["errorCode"], "invalid_model")
        self.assertEqual(len(self._records()), calls)

    def test_malformed_model_fails_without_running_the_cli(self) -> None:
        for index, model in enumerate(
            ("", "   ", "bad model", "x;rm -rf /", 7, ["a"])
        ):
            with self.subTest(model=model):
                calls = len(self._records())
                task = self._wait(
                    self._send(
                        "codex",
                        "请执行",
                        f"ctx-bad-model-{index}",
                        metadata={"model": model},
                    )["id"],
                    "codex",
                )
                self.assertEqual(task["status"]["state"], "TASK_STATE_FAILED")
                self.assertIn(
                    "invalid_model",
                    task["status"]["message"]["parts"][0]["text"],
                )
                self.assertEqual(
                    task["metadata"]["errorCode"], "invalid_model"
                )
                self.assertEqual(len(self._records()), calls)

    def test_model_outside_the_allowlist_fails(self) -> None:
        original = self.args.models
        self.args.models = "workbuddy/minimax-m4"
        try:
            calls = len(self._records())
            task = self._wait(
                self._send(
                    "codex",
                    "请执行",
                    "ctx-model-allowlist",
                    metadata={"model": "workbuddy/glm-5.3-flash"},
                )["id"],
                "codex",
            )
        finally:
            self.args.models = original
        self.assertEqual(task["status"]["state"], "TASK_STATE_FAILED")
        self.assertIn(
            "invalid_model", task["status"]["message"]["parts"][0]["text"]
        )
        self.assertEqual(task["metadata"]["errorCode"], "invalid_model")
        self.assertEqual(len(self._records()), calls)

    def test_allowlisted_model_runs(self) -> None:
        original = self.args.models
        self.args.models = "workbuddy/minimax-m4,magpie/workbuddy/minimax-m4"
        try:
            task, record = self._run(
                "codex",
                "请执行",
                "ctx-model-allowed",
                metadata={"model": "workbuddy/minimax-m4"},
            )
        finally:
            self.args.models = original
        self.assertEqual(task["status"]["state"], "TASK_STATE_COMPLETED")
        self.assertIn("model=workbuddy/minimax-m4", record["argv"])

    def test_state_dir_is_single_instance(self) -> None:
        root = Path(self.tmp.name) / "cli-lock"
        fake = Path(self.tmp.name) / "fake-cli"
        args = cli_a2a.build_parser().parse_args(
            [
                "--port",
                "0",
                "--agents",
                "dsh",
                "--workspace",
                str(root / "ws"),
                "--state-dir",
                str(root / "state"),
                "--dsh-bin",
                str(fake),
                "--pass-env",
                "FAKE_ARGS_FILE",
            ]
        )
        first = cli_a2a.build_server(args)
        try:
            with self.assertRaises(SystemExit) as caught:
                cli_a2a.build_server(args)
            self.assertIn("another bridge", str(caught.exception))
        finally:
            first.server_close()
        again = cli_a2a.build_server(args)
        again.server_close()


class OpencodeConfigCopyTest(unittest.TestCase):
    """``_copy_opencode_config`` copies what OpenCode needs to start."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.home = self.root / "home"
        (self.home / ".config" / "opencode" / "plugins").mkdir(parents=True)
        (self.home / ".local" / "share" / "opencode").mkdir(parents=True)
        self.runtime = {
            "xdg_config": self.root / "runtime" / "config",
            "xdg_data": self.root / "runtime" / "data",
        }
        self._real_home = Path.home
        Path.home = classmethod(lambda cls: self.home)  # type: ignore[assignment]
        self.addCleanup(setattr, Path, "home", self._real_home)

    def test_plugins_directory_is_copied(self) -> None:
        """OpenCode's provider models come from a plugin in this directory.

        Without it the copied config declares the ``magpie`` provider with
        no models, and ``opencode run`` dies with "Provider not found".
        """
        plugin = (
            self.home / ".config" / "opencode" / "plugins" / "magpie-models.js"
        )
        plugin.write_text("// injects the provider's models\n", encoding="utf-8")
        (self.home / ".config" / "opencode" / "plugins" / "sub").mkdir()
        (
            self.home / ".config" / "opencode" / "plugins" / "sub" / "helper.js"
        ).write_text("// nested\n", encoding="utf-8")

        cli_a2a._copy_opencode_config(self.runtime)

        target = self.runtime["xdg_config"] / "opencode" / "plugins"
        self.assertEqual(
            (target / "magpie-models.js").read_text(encoding="utf-8"),
            "// injects the provider's models\n",
        )
        self.assertEqual(
            (target / "sub" / "helper.js").read_text(encoding="utf-8"),
            "// nested\n",
        )

    def test_agents_and_skills_are_still_copied(self) -> None:
        for name in ("agents", "skills"):
            source = self.home / ".config" / "opencode" / name
            source.mkdir()
            (source / f"{name}-entry.md").write_text(f"# {name}\n", encoding="utf-8")

        cli_a2a._copy_opencode_config(self.runtime)

        config_dir = self.runtime["xdg_config"] / "opencode"
        for name in ("agents", "skills"):
            self.assertEqual(
                (config_dir / name / f"{name}-entry.md").read_text(encoding="utf-8"),
                f"# {name}\n",
            )

    def test_missing_plugins_directory_is_not_an_error(self) -> None:
        (self.home / ".config" / "opencode" / "plugins").rmdir()

        cli_a2a._copy_opencode_config(self.runtime)

        self.assertFalse(
            (self.runtime["xdg_config"] / "opencode" / "plugins").exists()
        )


class DshGatewayKeyTest(unittest.TestCase):
    """``_dsh_gateway_key`` reads the one variable DSH's profile names."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name) / "dsh-home"
        self.home.mkdir()
        self.env_file = self.home / ".env"

    def test_reads_a_plain_assignment(self) -> None:
        self.env_file.write_text(
            "MAGPIE_GATEWAY_KEY=plain-value\n", encoding="utf-8"
        )
        self.assertEqual(
            cli_a2a._dsh_gateway_key(self.home), "plain-value"
        )

    def test_reads_an_exported_quoted_assignment(self) -> None:
        self.env_file.write_text(
            "# gateway\nOTHER=1\nexport MAGPIE_GATEWAY_KEY=\"quoted value\"\n",
            encoding="utf-8",
        )
        self.assertEqual(
            cli_a2a._dsh_gateway_key(self.home), "quoted value"
        )

    def test_ignores_other_names(self) -> None:
        self.env_file.write_text(
            "OTHER_KEY=x\nMAGPIE_GATEWAY_KEY_EXTRA=y\nMY_MAGPIE_GATEWAY_KEY=z\n",
            encoding="utf-8",
        )
        self.assertIsNone(cli_a2a._dsh_gateway_key(self.home))

    def test_blank_value_is_not_a_key(self) -> None:
        self.env_file.write_text("MAGPIE_GATEWAY_KEY=\n", encoding="utf-8")
        self.assertIsNone(cli_a2a._dsh_gateway_key(self.home))

    def test_missing_file_is_not_an_error(self) -> None:
        self.assertIsNone(cli_a2a._dsh_gateway_key(self.home))

    def test_unreadable_file_is_not_an_error(self) -> None:
        self.env_file.mkdir()
        self.assertIsNone(cli_a2a._dsh_gateway_key(self.home))

    def _runtime_env(self, backend: str) -> dict[str, str]:
        """``_runtime_env`` for one backend against a throwaway home.

        The codex and opencode backends read the real user's config through
        ``Path.home()``; pointing it at a temporary directory keeps the test
        off the real machine's configuration.
        """
        fake_home = self.home.parent / "user-home"
        fake_home.mkdir(exist_ok=True)
        real_home = Path.home
        Path.home = classmethod(lambda cls: fake_home)  # type: ignore[assignment]
        self.addCleanup(setattr, Path, "home", real_home)
        args = types.SimpleNamespace(
            state_dir=self.home.parent / "state", pass_env=[]
        )
        agent = types.SimpleNamespace(backend=backend, slug=backend)
        return cli_a2a._runtime_env(args, agent)

    def test_runtime_env_carries_the_key_only_for_dsh(self) -> None:
        self.env_file.write_text(
            "MAGPIE_GATEWAY_KEY=from-file\n", encoding="utf-8"
        )
        os.environ["DSH_HOME"] = str(self.home)
        self.addCleanup(os.environ.pop, "DSH_HOME", None)
        for backend, expected in (
            ("dsh", "from-file"),
            ("codex", None),
            ("opencode", None),
        ):
            with self.subTest(backend=backend):
                env = self._runtime_env(backend)
                self.assertEqual(env.get("MAGPIE_GATEWAY_KEY"), expected)

    def test_inherited_key_wins_over_the_file(self) -> None:
        """DSH ranks the inherited environment above its ``.env`` file."""
        self.env_file.write_text(
            "MAGPIE_GATEWAY_KEY=from-file\n", encoding="utf-8"
        )
        os.environ["DSH_HOME"] = str(self.home)
        os.environ["MAGPIE_GATEWAY_KEY"] = "inherited"
        self.addCleanup(os.environ.pop, "DSH_HOME", None)
        self.addCleanup(os.environ.pop, "MAGPIE_GATEWAY_KEY", None)
        env = self._runtime_env("dsh")
        self.assertEqual(env["MAGPIE_GATEWAY_KEY"], "inherited")

    def test_key_from_an_unreadable_file_is_omitted_not_fatal(self) -> None:
        """A missing key must leave the variable unset, never raise."""
        self.env_file.mkdir()
        os.environ["DSH_HOME"] = str(self.home)
        self.addCleanup(os.environ.pop, "DSH_HOME", None)
        env = self._runtime_env("dsh")
        self.assertNotIn("MAGPIE_GATEWAY_KEY", env)


if __name__ == "__main__":
    unittest.main()
