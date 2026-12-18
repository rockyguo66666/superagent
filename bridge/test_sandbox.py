"""Unit and execution tests for the outer seatbelt profiles."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import sandbox


class SandboxProfileTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.home = self.root / "home"
        self.workspace = self.root / "ws"
        self.runtime = self.root / "runtime"

    def profile(
        self,
        *,
        backend: str = "dsh",
        network: str = "loopback",
        home: Path | None = None,
    ) -> str:
        return sandbox.build_profile(
            workspace=self.workspace,
            runtime_dirs=[self.runtime],
            backend=backend,
            network=network,
            home=home if home is not None else self.home,
        )

    def home_path(self) -> str:
        return str(self.home.resolve())

    def test_starts_with_version_and_allow_default(self) -> None:
        profile = self.profile()
        lines = profile.splitlines()
        self.assertEqual(lines[0], "(version 1)")
        self.assertEqual(lines[1], "(allow default)")

    def test_loopback_denies_network_except_magpie(self) -> None:
        profile = self.profile(network="loopback")
        self.assertIn("(deny network*)", profile)
        self.assertIn(
            '(allow network-outbound (remote ip "localhost:3425"))',
            profile,
        )
        self.assertIn(
            '(allow network-outbound (literal "/private/var/run/mDNSResponder"))',
            profile,
        )

    def test_open_profile_has_no_network_rules(self) -> None:
        profile = self.profile(network="open")
        self.assertNotIn("network*", profile)
        self.assertNotIn("network-outbound", profile)

    def test_write_allowlist_confines_writes(self) -> None:
        profile = self.profile()
        self.assertIn("(deny file-write*)", profile)
        self.assertLess(
            profile.index("(deny file-write*)"),
            profile.index("(allow file-write*"),
        )
        for allowed in (
            str(self.workspace.resolve()),
            str(self.runtime.resolve()),
            str(Path(tempfile.gettempdir()).resolve()),
        ):
            self.assertIn(f'(subpath "{allowed}")', profile)
        for literal in ("/dev/null", "/dev/stdout", "/dev/stderr"):
            self.assertIn(f'(literal "{literal}")', profile)

    def test_dsh_state_writes_are_allowed_but_codex_gets_none(self) -> None:
        dsh_profile = self.profile(backend="dsh")
        dsh_home = str((self.home / ".dsh").resolve())
        for name in ("logs", "sessions", "tmp", "cache"):
            self.assertIn(
                f'(subpath "{dsh_home}/{name}")', dsh_profile
            )
        for name in (".dshw-size.json", ".dshw-turn.json", ".dshw-usage.json"):
            self.assertIn(f'(literal "{dsh_home}/{name}")', dsh_profile)

        codex_profile = self.profile(backend="codex")
        self.assertNotIn(f'(subpath "{dsh_home}/logs")', codex_profile)

    def test_dsh_may_rewrite_only_the_headless_profile_root(self) -> None:
        """DSH rewrites this one file with a fixed 223-byte body on every boot.

        Without it in the write allow-list ``dsh`` exits with EPERM before it
        can run a task.  Nothing else under ``profiles/`` becomes writable.
        """
        dsh_home = str((self.home / ".dsh").resolve())
        profile = self.profile(backend="dsh")
        self.assertIn(
            f'(literal "{dsh_home}/profiles/headless/cordis.yml")', profile
        )
        self.assertNotIn(f'(subpath "{dsh_home}/profiles")', profile)
        self.assertNotIn(f'(subpath "{dsh_home}/profiles/headless")', profile)

        codex_profile = self.profile(backend="codex")
        self.assertNotIn("profiles/headless/cordis.yml", codex_profile)

    def test_common_read_denies_cover_credentials(self) -> None:
        profile = self.profile()
        home = self.home_path()
        for relative in (
            ".ssh",
            ".aws",
            ".gnupg",
            ".config/superagent",
            ".config/magpie",
            ".claude",
        ):
            self.assertIn(f'(subpath "{home}/{relative}")', profile)
        self.assertIn(
            f'(literal "{home}/Library/Application Support/'
            'Superagent/bridge-token")',
            profile,
        )

    def test_dsh_secret_read_denies(self) -> None:
        profile = self.profile(backend="dsh")
        home = self.home_path()
        # The credentials file and every suffix variant (e.g. .bak).
        self.assertIn(r"/\.credentials\.yaml.*$", profile)
        self.assertIn(r"/backup.*$", profile)
        self.assertIn(f'(literal "{home}/.dsh/.env")', profile)
        for name in ("bili-duty", "dsh-pocket", "channel-pack"):
            self.assertIn(f'(subpath "{home}/.dsh/{name}")', profile)
        # DSH may read its home wholesale (profile + node_modules live there).
        self.assertNotIn(f'(subpath "{home}/.dsh")', profile)

    def test_codex_and_opencode_deny_real_dsh_home(self) -> None:
        home = self.home_path()
        for backend in ("codex", "opencode"):
            with self.subTest(backend=backend):
                profile = self.profile(backend=backend)
                self.assertIn(f'(subpath "{home}/.dsh")', profile)
                self.assertNotIn(r"\.credentials\.yaml", profile)
                for relative in (
                    ".codex",
                    ".config/opencode",
                    ".local/share/opencode",
                ):
                    self.assertIn(
                        f'(subpath "{home}/{relative}")', profile
                    )

    def test_codex_and_opencode_both_deny_their_own_homes(self) -> None:
        # Codex must not read the real ~/.codex; OpenCode must not read the
        # real OpenCode config even though it gets an isolated copy.
        for backend in ("codex", "opencode"):
            profile = self.profile(backend=backend)
            self.assertIn(
                f'(subpath "{self.home_path()}/.codex")', profile
            )

    def test_unknown_network_and_backend_rejected(self) -> None:
        with self.assertRaises(ValueError):
            self.profile(network="public")
        with self.assertRaises(ValueError):
            self.profile(backend="claude")

    def test_wrap_prefixes_sandbox_exec(self) -> None:
        wrapped = sandbox.wrap(
            ["/bin/echo", "hi"], "PROFILE", "/x/sandbox-exec"
        )
        self.assertEqual(
            wrapped,
            ["/x/sandbox-exec", "-p", "PROFILE", "/bin/echo", "hi"],
        )
        default = sandbox.wrap(["/bin/echo"], "P")
        self.assertEqual(default[0], sandbox.DEFAULT_SANDBOX_EXEC)

    def test_paths_are_sbpl_escaped(self) -> None:
        odd_home = self.root / 'odd"home'
        profile = self.profile(home=odd_home)
        resolved = str(odd_home.resolve())
        escaped = resolved.replace("\\", "\\\\").replace('"', '\\"')
        self.assertIn(f'(subpath "{escaped}/.ssh")', profile)
        self.assertIn('\\"', profile)

    def test_state_dir_denied_before_own_runtime_read_allow(self) -> None:
        state = self.root / "state"
        runtime_a = state / "runtime" / "a"
        profile = sandbox.build_profile(
            workspace=self.workspace,
            runtime_dirs=[runtime_a],
            backend="dsh",
            network="loopback",
            home=self.home,
            state_dir=state,
        )
        deny = f'(deny file-read* (subpath "{state.resolve()}"))'
        allow = f'(allow file-read* (subpath "{runtime_a.resolve()}"))'
        self.assertIn(deny, profile)
        self.assertIn(allow, profile)
        # SBPL uses the last matching rule, so the allow must follow the deny.
        self.assertLess(profile.index(deny), profile.index(allow))
        self.assertLess(profile.index(allow), profile.index("(deny file-write*)"))

    def test_state_dir_omitted_keeps_no_read_allows(self) -> None:
        profile = self.profile()
        self.assertNotIn("(allow file-read*", profile)

    def test_runtime_ancestors_allow_metadata_only(self) -> None:
        """An executor must be able to canonicalize a path under its runtime.

        Codex resolves CODEX_HOME with realpath(3), which walks every
        ancestor; a metadata read on any of them is denied by the state-dir
        rule, so the run dies with "failed to canonicalize CODEX_HOME".
        """
        state = self.root / "state"
        runtime_a = state / "runtime" / "a"
        profile = sandbox.build_profile(
            workspace=self.workspace,
            runtime_dirs=[runtime_a],
            backend="codex",
            network="loopback",
            home=self.home,
            state_dir=state,
        )
        # The runtime dir itself is already covered by the read allow-list
        # (file-read* includes metadata); only its ancestors need the rule.
        metadata = (
            "(allow file-read-metadata "
            f'(literal "{state.resolve()}") '
            f'(literal "{(state / "runtime").resolve()}"))'
        )
        self.assertIn(metadata, profile)
        # It must follow the deny and the read allow-list: SBPL takes the
        # last matching rule.
        deny = f'(deny file-read* (subpath "{state.resolve()}"))'
        self.assertLess(profile.index(deny), profile.index(metadata))
        self.assertLess(
            profile.index("(allow file-read*"), profile.index(metadata)
        )
        # Nothing above the state dir is opened.
        self.assertNotIn(f'(literal "{self.root.resolve()}")', metadata)

    def test_metadata_allow_stays_inside_the_state_dir(self) -> None:
        """Only directories between state_dir and a runtime dir are opened."""
        state = self.root / "state"
        outside = self.root / "elsewhere"
        profile = sandbox.build_profile(
            workspace=self.workspace,
            runtime_dirs=[state / "runtime" / "a", outside / "deep" / "b"],
            backend="codex",
            network="loopback",
            home=self.home,
            state_dir=state,
        )
        metadata_lines = [
            line
            for line in profile.splitlines()
            if line.startswith("(allow file-read-metadata")
        ]
        self.assertEqual(len(metadata_lines), 1)
        self.assertNotIn(str(outside.resolve()), metadata_lines[0])
        self.assertIn(f'(literal "{state.resolve()}")', metadata_lines[0])
        self.assertIn(
            f'(literal "{(state / "runtime").resolve()}")', metadata_lines[0]
        )

    def test_state_dir_omitted_keeps_no_metadata_allow(self) -> None:
        profile = self.profile()
        self.assertNotIn("file-read-metadata", profile)


@unittest.skipUnless(
    os.path.exists(sandbox.DEFAULT_SANDBOX_EXEC),
    "sandbox-exec is not available on this machine",
)
class SandboxExecutionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(
            tempfile.mkdtemp(prefix="superagent-sandbox-", dir="/tmp")
        ).resolve()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.home = self.root / "home"
        self.workspace = self.root / "ws"
        self.runtime = self.root / "runtime"
        (self.home / ".ssh").mkdir(parents=True)
        self.workspace.mkdir()
        self.runtime.mkdir()
        (self.home / ".ssh" / "id").write_text("secret\n", encoding="utf-8")
        (self.workspace / "ok.txt").write_text("ok\n", encoding="utf-8")

    def profile(self) -> str:
        return sandbox.build_profile(
            workspace=self.workspace,
            runtime_dirs=[self.runtime],
            backend="dsh",
            network="loopback",
            home=self.home,
        )

    def run_wrapped(self, argv: list[str]) -> subprocess.CompletedProcess:
        return subprocess.run(
            sandbox.wrap(argv, self.profile()),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

    def test_secret_read_is_denied_and_workspace_read_allowed(self) -> None:
        denied = self.run_wrapped(["/bin/cat", str(self.home / ".ssh" / "id")])
        self.assertNotEqual(denied.returncode, 0)
        self.assertIn("Operation not permitted", denied.stderr)

        allowed = self.run_wrapped(
            ["/bin/cat", str(self.workspace / "ok.txt")]
        )
        self.assertEqual(allowed.returncode, 0)
        self.assertEqual(allowed.stdout.strip(), "ok")

    def test_write_is_confined_to_workspace_and_runtime(self) -> None:
        outside = self.home / "escape.txt"
        denied = self.run_wrapped(
            ["/bin/sh", "-c", f"echo x > {outside}"]
        )
        self.assertNotEqual(denied.returncode, 0)
        self.assertFalse(outside.exists())

        inside = self.workspace / "inside.txt"
        allowed = self.run_wrapped(
            ["/bin/sh", "-c", f"echo x > {inside}"]
        )
        self.assertEqual(allowed.returncode, 0)
        self.assertEqual(inside.read_text(encoding="utf-8").strip(), "x")

        runtime_file = self.runtime / "state.txt"
        allowed_runtime = self.run_wrapped(
            ["/bin/sh", "-c", f"echo y > {runtime_file}"]
        )
        self.assertEqual(allowed_runtime.returncode, 0)
        self.assertTrue(runtime_file.exists())

    def test_dsh_state_writes_only_its_own_state_dirs(self) -> None:
        (self.home / ".dsh" / "logs").mkdir(parents=True)
        (self.home / ".dsh" / "sessions").mkdir(parents=True)

        log_file = self.home / ".dsh" / "logs" / "run.log"
        allowed = self.run_wrapped(
            ["/bin/sh", "-c", f"echo log > {log_file}"]
        )
        self.assertEqual(allowed.returncode, 0)
        self.assertTrue(log_file.exists())

        session_file = self.home / ".dsh" / "sessions" / "s1.json"
        allowed_session = self.run_wrapped(
            ["/bin/sh", "-c", f"echo s > {session_file}"]
        )
        self.assertEqual(allowed_session.returncode, 0)

        denied_file = self.home / ".dsh" / "roots.txt"
        denied = self.run_wrapped(
            ["/bin/sh", "-c", f"echo n > {denied_file}"]
        )
        self.assertNotEqual(denied.returncode, 0)
        self.assertFalse(denied_file.exists())

    def test_dsh_may_rewrite_the_profile_root_but_not_its_neighbours(self) -> None:
        profile_dir = self.home / ".dsh" / "profiles" / "headless"
        profile_dir.mkdir(parents=True)
        root_config = profile_dir / "cordis.yml"
        root_config.write_text("[]\n", encoding="utf-8")
        patch = profile_dir / "cordis.patch.yml"
        patch.write_text("# user layer\n", encoding="utf-8")
        new_file = profile_dir / "new.yml"

        allowed = self.run_wrapped(
            ["/bin/sh", "-c", f"echo rewritten > {root_config}"]
        )
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        self.assertEqual(
            root_config.read_text(encoding="utf-8").strip(), "rewritten"
        )

        denied_patch = self.run_wrapped(
            ["/bin/sh", "-c", f"echo x > {patch}"]
        )
        self.assertNotEqual(denied_patch.returncode, 0)
        self.assertEqual(patch.read_text(encoding="utf-8"), "# user layer\n")

        denied_new = self.run_wrapped(
            ["/bin/sh", "-c", f"echo x > {new_file}"]
        )
        self.assertNotEqual(denied_new.returncode, 0)
        self.assertFalse(new_file.exists())

    def test_state_dir_reads_are_limited_to_own_runtime(self) -> None:
        state = self.root / "state"
        runtime_a = state / "runtime" / "a"
        runtime_b = state / "runtime" / "b"
        runtime_a.mkdir(parents=True)
        runtime_b.mkdir(parents=True)
        (runtime_a / "secret.txt").write_text("a\n", encoding="utf-8")
        (runtime_b / "secret.txt").write_text("b\n", encoding="utf-8")
        profile = sandbox.build_profile(
            workspace=self.workspace,
            runtime_dirs=[runtime_a],
            backend="dsh",
            network="loopback",
            home=self.home,
            state_dir=state,
        )

        allowed = subprocess.run(
            sandbox.wrap(["/bin/cat", str(runtime_a / "secret.txt")], profile),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        self.assertEqual(allowed.stdout.strip(), "a")

        denied = subprocess.run(
            sandbox.wrap(["/bin/cat", str(runtime_b / "secret.txt")], profile),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertNotEqual(denied.returncode, 0)
        self.assertIn("Operation not permitted", denied.stderr)

    def test_codex_runtime_runs_writable_state_runs_denied(self) -> None:
        state = self.root / "state"
        runtime_root = state / "runtime" / "codex"
        (runtime_root / "runs").mkdir(parents=True)
        (state / "runs").mkdir(parents=True)
        profile = sandbox.build_profile(
            workspace=self.workspace,
            runtime_dirs=[runtime_root],
            backend="codex",
            network="loopback",
            home=self.home,
            state_dir=state,
        )

        allowed = subprocess.run(
            sandbox.wrap(
                ["/usr/bin/touch", str(runtime_root / "runs" / "last.json")],
                profile,
            ),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        self.assertTrue((runtime_root / "runs" / "last.json").exists())

        denied = subprocess.run(
            sandbox.wrap(
                ["/usr/bin/touch", str(state / "runs" / "last.json")], profile
            ),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertNotEqual(denied.returncode, 0)
        self.assertFalse((state / "runs" / "last.json").exists())

    def test_realpath_of_own_runtime_dir_succeeds(self) -> None:
        """The call Codex makes on CODEX_HOME must work inside the sandbox."""
        state = self.root / "state"
        runtime_a = state / "runtime" / "a"
        codex_home = runtime_a / "codex-home"
        codex_home.mkdir(parents=True)
        (codex_home / "config.toml").write_text("model = \"x\"\n", encoding="utf-8")
        (state / "runtime" / "b").mkdir(parents=True)
        (state / "runtime" / "b" / "secret.txt").write_text("b\n", encoding="utf-8")
        profile = sandbox.build_profile(
            workspace=self.workspace,
            runtime_dirs=[runtime_a],
            backend="codex",
            network="loopback",
            home=self.home,
            state_dir=state,
        )
        # libc realpath(3), which is what Rust's fs::canonicalize calls.
        # os.path.realpath swallows the same failure and returns the path
        # unchanged, so it would pass even with the bug.
        script = (
            "import ctypes, sys\n"
            "libc = ctypes.CDLL(None, use_errno=True)\n"
            "libc.realpath.restype = ctypes.c_char_p\n"
            "libc.realpath.argtypes = [ctypes.c_char_p, ctypes.c_char_p]\n"
            "for path in sys.argv[1:]:\n"
            "    buffer = ctypes.create_string_buffer(4096)\n"
            "    if libc.realpath(path.encode(), buffer) is None:\n"
            "        print('fail', ctypes.get_errno())\n"
            "    else:\n"
            "        print('ok')\n"
        )
        resolved = subprocess.run(
            sandbox.wrap(
                [sys.executable, "-c", script, str(codex_home), str(state)],
                profile,
            ),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(resolved.returncode, 0, resolved.stderr)
        self.assertEqual(resolved.stdout.split(), ["ok", "ok"])

    def test_metadata_allow_does_not_expose_other_executors(self) -> None:
        """Opening ancestors for metadata must not open their contents."""
        state = self.root / "state"
        runtime_a = state / "runtime" / "a"
        runtime_b = state / "runtime" / "b"
        runtime_a.mkdir(parents=True)
        runtime_b.mkdir(parents=True)
        (runtime_a / "own.txt").write_text("a\n", encoding="utf-8")
        (runtime_b / "secret.txt").write_text("b\n", encoding="utf-8")
        profile = sandbox.build_profile(
            workspace=self.workspace,
            runtime_dirs=[runtime_a],
            backend="codex",
            network="loopback",
            home=self.home,
            state_dir=state,
        )
        for argv in (
            ["/bin/cat", str(runtime_b / "secret.txt")],
            ["/bin/ls", str(state)],
            ["/bin/ls", str(state / "runtime")],
        ):
            denied = subprocess.run(
                sandbox.wrap(argv, profile),
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            self.assertNotEqual(denied.returncode, 0, argv)
            self.assertIn("Operation not permitted", denied.stderr)

        allowed = subprocess.run(
            sandbox.wrap(["/bin/cat", str(runtime_a / "own.txt")], profile),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
if __name__ == "__main__":
    unittest.main()
