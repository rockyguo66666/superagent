"""Outer macOS seatbelt profiles for the CLI executors.

Every executor command (DSH, Codex, OpenCode) is wrapped in
``sandbox-exec`` with a profile generated here.  The profile is a plain
string; :func:`wrap` prefixes it onto an argv.  Keeping profile generation
pure makes the policy unit-testable without launching a process.

The policy is intentionally coarse:

* reads are allowed by default except for credential/config trees that no
  executor should ever see (SSH keys, cloud credentials, the bridge token,
  Magpie provider credentials, Claude Code state);
* writes are denied everywhere except the workspace, the executor's private
  runtime directory, and the system temporary directory;
* ``loopback`` networking denies everything except Magpie on
  ``localhost:3425`` (the only upstream the executors are supposed to use),
  while ``open`` adds no network rules at all.

Seatbelt matches against resolved paths (``/tmp`` is really
``/private/tmp``), so every path is resolved before it is emitted.
"""

from __future__ import annotations

import re
import tempfile
from collections.abc import Iterable
from pathlib import Path

DEFAULT_SANDBOX_EXEC = "/usr/bin/sandbox-exec"
MAGPIE_ENDPOINT = "localhost:3425"
MDNS_RESPONDER = "/private/var/run/mDNSResponder"

VALID_NETWORKS = frozenset({"loopback", "open"})
VALID_BACKENDS = frozenset({"dsh", "codex", "opencode"})

# Read-deny trees shared by every backend (relative to the real home dir).
_COMMON_READ_DENY_SUBPATHS = (
    ".ssh",
    ".aws",
    ".gnupg",
    ".config/superagent",
    ".config/magpie",
    ".claude",
)

# The bridge bearer token is a single file, not a tree.
_BRIDGE_TOKEN_RELATIVE = "Library/Application Support/Superagent/bridge-token"

# Backend-specific trees the executor should not read.  Codex and OpenCode
# also lose the real ``~/.dsh``; DSH is allowed to read its own home because
# its profile and node_modules live there, with the secrets denied below.
_BACKEND_READ_DENY_SUBPATHS: dict[str, tuple[str, ...]] = {
    "codex": (".codex", ".dsh", ".config/opencode", ".local/share/opencode"),
    "opencode": (".codex", ".dsh", ".config/opencode", ".local/share/opencode"),
    "dsh": (".codex", ".config/opencode", ".local/share/opencode"),
}

# DSH's headless profile root.  DSH rewrites this one file with a fixed
# 223-byte body on every boot, before it can run a task, so without it in the
# write allow-list ``dsh`` exits with EPERM.  Nothing else under ``profiles/``
# is writable.
_DSH_PROFILE_ROOT_RELATIVE = "profiles/headless/cordis.yml"

# DSH secrets inside the otherwise-readable ``~/.dsh``.
_DSH_SECRET_SUBPATHS = (
    ".dsh/bili-duty",
    ".dsh/dsh-pocket",
    ".dsh/channel-pack",
)
_DSH_SECRET_LITERALS = (".dsh/.env",)


def _escape(value: str) -> str:
    """Escape *value* for use inside a double-quoted SBPL string."""
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _resolve(path: str | Path) -> Path:
    return Path(path).expanduser().resolve()


def build_profile(
    *,
    workspace: Path,
    runtime_dirs: Iterable[Path],
    backend: str,
    network: str,
    home: Path | None = None,
    state_dir: Path | None = None,
) -> str:
    """Return an SBPL profile for one executor command.

    ``home`` defaults to :func:`Path.home` and exists so tests can point the
    credential deny rules at a fake home directory.  When ``state_dir`` is
    given, reads below it are denied (it holds every executor's credential
    copies) except for the runtime dirs passed in ``runtime_dirs``.
    """
    if backend not in VALID_BACKENDS:
        raise ValueError(f"unknown backend: {backend}")
    if network not in VALID_NETWORKS:
        raise ValueError(f"unknown network policy: {network}")

    home_path = _resolve(home if home is not None else Path.home())
    workspace_path = _resolve(workspace)
    runtime_paths: list[Path] = []
    for item in runtime_dirs:
        resolved = _resolve(item)
        if resolved not in runtime_paths:
            runtime_paths.append(resolved)

    lines = ["(version 1)", "(allow default)"]

    # Reads: deny credential trees shared by every backend, then the
    # backend-specific trees.  Later rules win, so these come before the
    # write allow-list but there are no read allows to conflict with.
    shared_denies = [
        f'(subpath "{_escape(str(home_path / relative))}")'
        for relative in _COMMON_READ_DENY_SUBPATHS
    ]
    shared_denies.append(
        f'(literal "{_escape(str(home_path / _BRIDGE_TOKEN_RELATIVE))}")'
    )
    lines.append("(deny file-read* " + " ".join(shared_denies) + ")")

    backend_denies = [
        f'(subpath "{_escape(str(home_path / relative))}")'
        for relative in _BACKEND_READ_DENY_SUBPATHS[backend]
    ]
    if backend_denies:
        lines.append("(deny file-read* " + " ".join(backend_denies) + ")")

    if backend == "dsh":
        dsh_home = home_path / ".dsh"
        # ``.credentials.yaml`` and every suffixed variant (``.bak`` etc.):
        # a subpath rule cannot express a filename glob, so use a regex.
        lines.append(
            '(deny file-read* (regex #"^'
            + re.escape(str(dsh_home))
            + r'/\.credentials\.yaml.*$"))'
        )
        # ``backup*`` is likewise a glob.
        lines.append(
            '(deny file-read* (regex #"^'
            + re.escape(str(dsh_home))
            + r'/backup.*$"))'
        )
        dsh_literals = [
            f'(literal "{_escape(str(dsh_home / name))}")'
            for name in (".env",)
        ]
        dsh_subpaths = [
            f'(subpath "{_escape(str(dsh_home / name))}")'
            for name in ("bili-duty", "dsh-pocket", "channel-pack")
        ]
        lines.append(
            "(deny file-read* " + " ".join(dsh_literals + dsh_subpaths) + ")"
        )

    if state_dir is not None:
        # Every executor keeps credential copies under state/runtime/<slug>;
        # deny the whole state tree, then let this executor read only its own
        # runtime dirs (SBPL applies the last matching rule).
        state_path = _resolve(state_dir)
        lines.append(
            f'(deny file-read* (subpath "{_escape(str(state_path))}"))'
        )
        if runtime_paths:
            read_allows = " ".join(
                f'(subpath "{_escape(str(path))}")' for path in runtime_paths
            )
            lines.append(f"(allow file-read* {read_allows})")
            # An executor canonicalizes its own paths (``realpath(3)`` walks
            # every ancestor), and the deny above refuses the ancestors'
            # metadata, so e.g. Codex dies with "failed to canonicalize
            # CODEX_HOME".  Allow metadata on the directories between
            # state_dir and each runtime dir: names and timestamps only, so
            # the state tree still cannot be listed and another executor's
            # files still cannot be read.
            metadata_paths: list[Path] = []
            for path in runtime_paths:
                ancestor = path.parent
                while ancestor == state_path or state_path in ancestor.parents:
                    if ancestor not in metadata_paths:
                        metadata_paths.append(ancestor)
                    ancestor = ancestor.parent
            if metadata_paths:
                metadata_allows = " ".join(
                    f'(literal "{_escape(str(path))}")'
                    for path in sorted(metadata_paths)
                )
                lines.append(f"(allow file-read-metadata {metadata_allows})")

    # Writes: deny everywhere, then allow the places a workspace-scoped
    # executor legitimately needs.
    write_subpaths = [workspace_path, *runtime_paths, _resolve(tempfile.gettempdir())]
    write_denies = " ".join(
        f'(subpath "{_escape(str(path))}")' for path in write_subpaths
    )
    lines.append("(deny file-write*)")
    lines.append(
        "(allow file-write* "
        f'(literal "/dev/null") (literal "/dev/stdout") '
        f'(literal "/dev/stderr") {write_denies})'
    )

    if backend == "dsh":
        # DSH runs with its real DSH_HOME (profiles and node_modules live
        # there).  Its operational state must stay writable or a headless
        # run cannot record sessions/logs.  Credentials remain read-denied
        # above and are not in this write allow-list.
        dsh_home = home_path / ".dsh"
        dsh_state_subpaths = " ".join(
            f'(subpath "{_escape(str(dsh_home / name))}")'
            for name in ("logs", "sessions", "tmp", "cache")
        )
        dsh_state_literals = " ".join(
            f'(literal "{_escape(str(dsh_home / name))}")'
            for name in (
                ".dshw-size.json",
                ".dshw-turn.json",
                ".dshw-usage.json",
            )
        )
        # One file, not the directory: DSH must rewrite the headless profile
        # root at boot, and nothing else under ``profiles/`` may change.
        dsh_profile_root = (
            f'(literal "{_escape(str(dsh_home / _DSH_PROFILE_ROOT_RELATIVE))}")'
        )
        lines.append(
            "(allow file-write* "
            f"{dsh_state_subpaths} {dsh_state_literals} {dsh_profile_root})"
        )

    # Network: loopback keeps the process talking to Magpie (and mDNS so
    # ``localhost`` resolves) while denying everything else.
    if network == "loopback":
        lines.append("(deny network*)")
        lines.append(
            f'(allow network-outbound (remote ip "{MAGPIE_ENDPOINT}"))'
        )
        lines.append(
            f'(allow network-outbound (literal "{MDNS_RESPONDER}"))'
        )

    return "\n".join(lines) + "\n"


def wrap(
    command: list[str],
    profile: str,
    sandbox_exec: str = DEFAULT_SANDBOX_EXEC,
) -> list[str]:
    """Prefix *command* so it runs under ``sandbox-exec`` with *profile*."""
    return [sandbox_exec, "-p", profile, *command]


__all__ = [
    "DEFAULT_SANDBOX_EXEC",
    "MAGPIE_ENDPOINT",
    "MDNS_RESPONDER",
    "VALID_BACKENDS",
    "VALID_NETWORKS",
    "build_profile",
    "wrap",
]
