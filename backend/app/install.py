"""One-command install for a fresh machine.

``python -m app.install prepare``      generate the bridge token and config
``python -m app.install render``       render the plist templates
``python -m app.install check``        report external dependencies
``python -m app.install verify``       probe the running services
``python -m app.install services install --yes``   launchd (needs approval)

Everything a fresh machine needs is here or in ``scripts/bootstrap.sh``; the
CEO skill drives this module instead of improvising setup steps.

Why the token exists twice: the two A2A bridges read a bearer token from a
file (``--token-file``), and the app sends that same value to them (agents
configured ``auth_type = "bearer"``, ``auth_ref = "bridge_token"`` ->
``[secrets].bridge_token``).  A mismatch is a 401 on every call, so
:func:`prepare` writes both from one value.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tomllib
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .config import default_config_path, ensure_default_config, load_settings

REPO_ROOT = Path(__file__).resolve().parents[2]
TEMPLATE_DIR = REPO_ROOT / "deploy"
BRIDGE_TOKEN_NAME = "bridge-token"
_BRIDGE_TOKEN_LINE = re.compile(r"(?m)^\s*bridge_token\s*=\s*.*$")
_SECRETS_SECTION = re.compile(r"(?m)^\s*\[secrets\]\s*$")

MACOS_ONLY = "superagent runs on macOS: seatbelt sandbox and launchd are required."


def _set_bridge_token(text: str, token: str) -> str:
    """Return *text* with ``[secrets].bridge_token`` set to *token*."""
    line = f'bridge_token = "{token}"'
    if _BRIDGE_TOKEN_LINE.search(text):
        return _BRIDGE_TOKEN_LINE.sub(line, text, count=1)
    if _SECRETS_SECTION.search(text):
        return _SECRETS_SECTION.sub(f"[secrets]\n{line}", text, count=1)
    return text.rstrip("\n") + f"\n\n[secrets]\n{line}\n"


def _write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(0o600)


def prepare(config_path: Path, data_dir: Path) -> dict[str, Any]:
    """Create the token file and the config, and make their values agree.

    Idempotent: a token or config that already exists is kept, and the config
    is only repaired when its ``bridge_token`` disagrees with the file the
    bridges actually read.
    """
    config_path = Path(config_path).expanduser()
    data_dir = Path(data_dir).expanduser()
    token_file = data_dir / BRIDGE_TOKEN_NAME

    existing = ""
    if token_file.is_file():
        existing = token_file.read_text(encoding="utf-8").strip()
    token_created = not existing
    if token_created:
        existing = secrets.token_urlsafe(32)
        _write_private(token_file, existing + "\n")

    config_created = not config_path.is_file()
    if config_created:
        ensure_default_config(config_path)

    text = config_path.read_text(encoding="utf-8")
    updated = _set_bridge_token(text, existing)
    if updated != text:
        _write_private(config_path, updated)

    return {
        "config_path": str(config_path),
        "token_file": str(token_file),
        "config_created": config_created,
        "token_created": token_created,
    }


def render_templates(
    template_dir: Path,
    out_dir: Path,
    *,
    home: Path,
    repo_dir: Path,
    python_bin: Path,
    log_dir: Path | None = None,
    workspace: Path | None = None,
    token_file: Path | None = None,
    review_fixture: Path | None = None,
) -> list[Path]:
    """Turn every ``*.plist.template`` into a launchd plist for this machine.

    The repository never stores an absolute path: the templates carry
    ``@@HOME@@``-style placeholders and the installer resolves them.
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    log_dir = log_dir or (home / "Library" / "Logs")
    workspace = workspace or (home / "superagent-workspace")
    review_fixture = review_fixture or Path("/tmp/superagent-review-fixture")
    token_file = token_file or (
        home / "Library" / "Application Support" / "Superagent"
        / BRIDGE_TOKEN_NAME
    )
    values = {
        "@@HOME@@": str(home),
        "@@REPO_DIR@@": str(repo_dir),
        "@@PYTHON_BIN@@": str(python_bin),
        "@@LOG_DIR@@": str(log_dir),
        "@@WORKSPACE@@": str(workspace),
        "@@TOKEN_FILE@@": str(token_file),
        "@@REVIEW_FIXTURE@@": str(review_fixture),
        "@@PATH@@": (
            f"{home}/.npm-global/bin:/usr/local/bin:/opt/homebrew/bin:"
            "/usr/bin:/bin:/usr/sbin:/sbin"
        ),
    }
    written: list[Path] = []
    for template in sorted(Path(template_dir).glob("*.plist.template")):
        text = template.read_text(encoding="utf-8")
        for key, value in values.items():
            text = text.replace(key, value)
        remaining = re.findall(r"@@[A-Z_]+@@", text)
        if remaining:
            raise ValueError(
                f"{template.name} still has placeholders: {remaining}"
            )
        target = out_dir / template.name.removesuffix(".template")
        _write_private(target, text)
        written.append(target)
    if not written:
        raise FileNotFoundError(f"no *.plist.template in {template_dir}")
    return written


def check() -> dict[str, bool]:
    """Report the external tools a fresh machine needs."""
    def has(name: str, *fallbacks: Path) -> bool:
        found = shutil.which(name)
        if found:
            return True
        return any(path.is_file() for path in fallbacks)

    home = Path.home()
    npm_bin = home / ".npm-global" / "bin"
    return {
        "python3.12": sys.version_info >= (3, 12),
        "uv": has("uv", home / ".local" / "bin" / "uv"),
        "node": has("node", Path("/usr/local/bin/node")),
        "claude": has("claude", npm_bin / "claude"),
        "dsh": has("dsh", npm_bin / "dsh"),
        "codex": has("codex", npm_bin / "codex"),
        "opencode": has("opencode", npm_bin / "opencode"),
        "sandbox-exec": Path("/usr/bin/sandbox-exec").is_file(),
    }


def _get(url: str, token: str | None = None) -> tuple[int, dict[str, Any]]:
    request = urllib.request.Request(url)
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            body = response.read().decode("utf-8")
            return response.status, (json.loads(body) if body else {})
    except urllib.error.HTTPError as exc:  # type: ignore[attr-defined]
        return exc.code, {}
    except (urllib.error.URLError, TimeoutError, ValueError):  # type: ignore[attr-defined]
        return 0, {}


def verify(config_path: Path | None = None) -> dict[str, Any]:
    """Probe the app and both bridges exactly as a fresh install would.

    Read-only: one healthz per service plus every role/agent ``readyz``.
    Returns ``{"ok": bool, "checks": [...]}``; the CEO skill only reports,
    it does not retry with fixes of its own.
    """
    settings = load_settings(config_path)
    checks: list[dict[str, Any]] = []
    status, _ = _get(f"http://{settings.host}:{settings.port}/api/healthz",
                     settings.api_token)
    checks.append({"name": "app", "url": f"http://{settings.host}:{settings.port}",
                   "ok": status == 200, "status": status})
    for slug in ("lead-a", "risk"):
        status, body = _get(f"http://127.0.0.1:9901/{slug}/readyz")
        checks.append({"name": f"role:{slug}", "url": "http://127.0.0.1:9901",
                       "ok": bool(body.get("ready")), "status": status})
    for slug in ("dsh", "codex", "opencode"):
        status, body = _get(f"http://127.0.0.1:9902/{slug}/readyz")
        checks.append({"name": f"executor:{slug}",
                       "url": "http://127.0.0.1:9902",
                       "ok": bool(body.get("ready")), "status": status})
    return {"ok": all(item["ok"] for item in checks), "checks": checks}


def services(action: str, *, yes: bool) -> dict[str, Any]:
    """Install or uninstall the three launchd jobs — a system change.

    Refuses without ``--yes``: ``~/Library/LaunchAgents`` is a system
    configuration change that needs the owner's explicit approval.
    """
    if action not in {"install", "uninstall"}:
        raise ValueError("services action must be install or uninstall")
    if not yes:
        raise SystemExit(
            "services %s changes ~/Library/LaunchAgents; re-run with --yes "
            "after the owner approves" % action
        )
    labels = [
        "com.superagent.app",
        "com.superagent.role-bridge",
        "com.superagent.cli-bridge",
    ]
    agents = Path.home() / "Library" / "LaunchAgents"
    uid = str(os.getuid())
    results: list[dict[str, Any]] = []
    for label in labels:
        target = agents / f"{label}.plist"
        if action == "install":
            source = REPO_ROOT / "deploy" / f"{label}.plist"
            if not source.is_file():
                results.append({"label": label, "ok": False,
                                "detail": f"missing {source}; run render first"})
                continue
            agents.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
            subprocess.run(["launchctl", "bootout", f"gui/{uid}", str(target)],
                           capture_output=True, check=False)
            done = subprocess.run(
                ["launchctl", "bootstrap", f"gui/{uid}", str(target)],
                capture_output=True, check=False,
            )
        else:
            subprocess.run(["launchctl", "bootout", f"gui/{uid}", str(target)],
                           capture_output=True, check=False)
            done = subprocess.CompletedProcess([], 0)
        results.append({"label": label, "ok": done.returncode == 0,
                        "detail": (done.stderr or b"").decode("utf-8", "replace").strip()
                        or (done.stdout or b"").decode("utf-8", "replace").strip()})
    return {"action": action, "results": results}


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    prep = commands.add_parser("prepare")
    prep.add_argument("--config", default=str(default_config_path()))
    prep.add_argument(
        "--data-dir",
        default="~/Library/Application Support/Superagent",
    )

    render = commands.add_parser("render")
    render.add_argument("--out", default=str(TEMPLATE_DIR))

    commands.add_parser("check")
    commands.add_parser("verify")

    svc = commands.add_parser("services")
    svc.add_argument("action", choices=("install", "uninstall"))
    svc.add_argument("--yes", action="store_true")

    args = parser.parse_args(argv)
    if args.command == "prepare":
        print(json.dumps(prepare(
            Path(args.config), Path(args.data_dir).expanduser()
        ), ensure_ascii=False, indent=2))
    elif args.command == "render":
        written = render_templates(
            TEMPLATE_DIR,
            Path(args.out),
            home=Path.home(),
            repo_dir=REPO_ROOT,
            python_bin=Path(sys.executable),
        )
        print(json.dumps([str(path) for path in written], indent=2))
    elif args.command == "check":
        result = check()
        print(json.dumps(result, indent=2))
        return 0 if all(result.values()) else 1
    elif args.command == "verify":
        result = verify()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["ok"] else 1
    elif args.command == "services":
        result = services(args.action, yes=args.yes)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if all(item["ok"] for item in result["results"]) else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
