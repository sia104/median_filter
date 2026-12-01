"""Builder sandbox for unattended runs on the Linux box (specification §6.2, §9).

``asf sandbox exec RUN -- COMMAND`` runs a builder (an agent CLI or any
command) under bubblewrap:

* the whole filesystem is read-only, with a private ``/tmp``, ``/dev`` and ``/proc``;
* the project worktree is writable, except the protected paths (the core and its
  evidence, acceptance tests, gates, workflows, the spec, the constitution and
  the agent instructions), which are re-mounted read-only;
* the sealed store and the host's credentials (Git, GitHub CLI, SSH) are hidden
  behind empty directories, so holdouts and credentials never reach the builder;
* the agent's own state (``~/.claude``, ``~/.codex``) and caches stay writable;
* ``--no-network`` unshares the network as well (for git-only or lab work).

A run whose builders all ran this way is ``execution.sandbox``. Its sealed
holdouts then count as sealed, and a high-tier change can land after a passing
evaluation (§6.2). Running a builder outside the sandbox cannot be prevented
here; ``asf audit`` (step 4) makes it detectable after the fact.
"""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import evidence
from evidence import EvidenceError
from holdouts import store_root

PROTECTED = (
    ".adlc",
    ".asf",
    ".github",
    ".codex",
    ".claude",
    ".agents",
    "spec",
    "specs",
    "tests/acceptance",
    "CONSTITUTION.md",
    "AGENTS.md",
    "CLAUDE.md",
)
HIDDEN_HOME = (".ssh", ".config/gh", ".git-credentials", ".netrc", ".gnupg", ".asf")
WRITABLE_HOME = (".claude", ".claude.json", ".codex", ".cache", ".local/share/uv")


def available() -> bool:
    return platform.system() == "Linux" and shutil.which("bwrap") is not None


def bwrap_argv(
    project_root: Path, command: Sequence[str], *, network: bool = True
) -> list[str]:
    home = Path.home()
    argv = ["bwrap", "--die-with-parent", "--new-session", "--unshare-all"]
    if network:
        argv.append("--share-net")
    argv += ["--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc"]
    argv += ["--tmpfs", "/tmp"]
    for name in WRITABLE_HOME:
        path = home / name
        if path.exists():
            argv += ["--bind", str(path), str(path)]
    argv += ["--bind", str(project_root), str(project_root)]
    for relative in PROTECTED:
        path = project_root / relative
        if path.exists():
            argv += ["--ro-bind", str(path), str(path)]
    for hidden in (store_root(), *(home / name for name in HIDDEN_HOME)):
        if hidden.is_dir():
            argv += ["--tmpfs", str(hidden)]
        elif hidden.exists():
            argv += ["--ro-bind", "/dev/null", str(hidden)]
    argv += ["--chdir", str(project_root), "--", *command]
    return argv


def mark_sandboxed(root: Path, run_id: str) -> None:
    """Record that this run's builders run sandboxed; only before building."""

    def record(manifest: dict[str, Any]) -> bool:
        state = evidence.require_open_run(manifest).current_state
        execution = manifest.get("execution") or {}
        if execution.get("sandbox") is True:
            return False
        if state not in ("intake", "awaiting-go", "planning", "sealing"):
            raise EvidenceError(
                "a run becomes sandboxed before building, so every builder ran "
                "inside the sandbox"
            )
        manifest["execution"] = {
            "sandbox": True,
            "runner": "bwrap",
            "host": platform.node(),
            "recorded_at": evidence.utc_now(),
        }
        return True

    evidence.update_manifest(root, run_id, record, event_type="execution.sandboxed")


def execute(
    root: Path, project_root: Path, run_id: str, command: Sequence[str], network: bool
) -> int:
    if not command:
        raise EvidenceError("give the command after --")
    if not available():
        raise EvidenceError("the sandbox needs Linux with bubblewrap (bwrap)")
    manifest = evidence.load_run(root, run_id)
    if (manifest.get("execution") or {}).get("sandbox") is not True:
        mark_sandboxed(root, run_id)
    argv = bwrap_argv(project_root, command, network=network)
    return subprocess.run(argv, env=dict(os.environ), check=False).returncode
