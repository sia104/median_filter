"""Deterministic run-state ledger for the ASF core.

This module is a library. Run state is written only through the ``asf`` CLI
(``asf_cli.py``); running this file directly is refused.

Principles enforced here (specification section 4):

* P1 facts, not claims: a quality gate passes only when ``asf gate run``
  executed it itself; the result is bound to ``HEAD`` and the working-tree
  fingerprint and is stale as soon as either changes. No command records a
  pass from an assertion.
* Transitions carry no outcome argument. Each guarded edge checks executed
  facts; edges whose facts belong to a later delivery step fail closed.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import importlib
import json
import os
import platform
import re
import secrets
import shlex
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from adlc_config import ConfigError, load_config
from constitution import (
    ARTICLE_ID,
    ConstitutionError,
    approved_digests,
    constitution_weakening,
    inherited_weakening,
    load_constitution,
    ref_weakening,
    require_article,
)
from gitops import GitOpsError, bootstrap_project
from human import HumanConfirmationError, confirm_human
from lifecycle import (
    ABANDONED,
    ESCALATED,
    FAILURE_EDGES,
    PIPELINE_STATES,
    SUSPENDED_STATES,
    TERMINAL_STATES,
    WAITING_USAGE,
    LifecycleError,
    LifecycleState,
    advance_lifecycle,
    lifecycle_from_dict,
    new_lifecycle,
)
from plan_check import PLAN_FILE, TASKS_FILE, plan_issues, spec_issues
from preflight import (
    EXPECTED_ADLC_VERSION,
    QUALITY_GATE_ISSUE_CODES,
    TrustedBaseError,
    run_preflight,
    trusted_base_refs,
)
from preflight import quality_gate_issues as preflight_quality_gate_issues
from review_rules import ReviewError, family, read_findings, verdict
from risk import RiskError, base_published_on_origin, compute_tier
from workflow_config import (
    CostControls,
    WorkflowConfigError,
    change_size,
    effective_cost_controls,
)

SCHEMA_VERSION = "2.0"
EVENT_SCHEMA_VERSION = "1.0"
RAW_CATEGORIES = (
    "inputs",
    "outputs",
    "tests",
    "ci",
    "decisions",
    "logs",
    "observations",
)
DERIVED_CATEGORIES = ("summaries", "traceability", "failures")
LESSON_TARGETS = (
    "product-test",
    "deterministic-adlc-control",
    "skill-change",
    "agents-rule",
    "ci-change",
    "eval",
    "documentation",
    "no-action",
)
LESSON_STATUSES = ("proposed", "accepted", "rejected", "superseded")
LESSON_SOURCE_STATES = ("learning", "closed", ABANDONED)
GATE_SOURCE = "deterministic-execution"
MAX_ATTACHMENT_BYTES = 1_000_000
IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
SHA256 = re.compile(r"^[0-9a-f]{64}$")
THREAD_LOCK = threading.Lock()
FILE_LOCK = importlib.import_module("msvcrt" if os.name == "nt" else "fcntl")
SENSITIVE_NAMES = re.compile(
    r"(^|[._-])(\.env|credentials?|secrets?|tokens?|id_rsa|private[-_]?key)"
    r"($|[._-])",
    re.IGNORECASE,
)
SENSITIVE_CONTENT = (
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    re.compile(
        r"(?i)\b(password|passwd|secret|token|api[_-]?key|authorization)\b"
        r"\s*[:=]\s*[^\s]+"
    ),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
)
# Exits whose exit facts are produced by a later delivery step. They fail
# closed so that nothing passes silently before the check exists.
NOT_IMPLEMENTED_EXITS: dict[tuple[str, str], str] = {}
# Run bounds (§7): hitting one escalates; work never lands on a bound hit.
REMEDIATION_LOOPS = 5
BUILD_HOURS = 8.0
GOVERNANCE_CONTROLS: dict[str, dict[str, str]] = {
    "feature_branch": {
        "enforcement": "technical",
        "note": "asf refuses to enter building on the base branch",
    },
    "executed_gates_only": {
        "enforcement": "technical",
        "note": "gate passes only from asf gate run, bound to HEAD and tree",
    },
    "quality_gate_changes": {
        "enforcement": "technical",
        "note": "weakening against the base branch is a hard preflight error",
    },
    "human_decisions": {
        "enforcement": "procedural",
        "note": "interactive /dev/tty challenge; sandboxing arrives in step 3",
    },
    "ci_before_merge": {
        "enforcement": "technical",
        "note": "branch protection (asf github protect) and asf land require green CI",
    },
    "human_merge": {
        "enforcement": "procedural",
        "note": "asf land asks the human at their terminal; sandboxing makes it hold",
    },
}


class EvidenceError(Exception):
    """A predictable evidence-capture failure."""


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def sha256_bytes(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def json_bytes(value: object) -> bytes:
    return json.dumps(value, separators=(",", ":"), sort_keys=True).encode("utf-8")


def json_sha256(value: object) -> str:
    return sha256_bytes(json_bytes(value))


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(65_536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def run_command(*command: str, cwd: Path) -> str | None:
    try:
        result = subprocess.run(
            command,
            cwd=cwd,
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return None
    return result.stdout.strip() or None


def command_succeeds(*command: str, cwd: Path) -> bool:
    try:
        subprocess.run(
            command,
            cwd=cwd,
            check=True,
            capture_output=True,
            timeout=10,
        )
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return False
    return True


# Gates run with only these inherited variables, so host settings such as
# PYTEST_ADDOPTS, PYTHONPATH or tool configuration overrides cannot change what
# a required command actually checks.
GATE_ENVIRONMENT = (
    "GIT_CONFIG_GLOBAL",
    "GIT_CONFIG_NOSYSTEM",
    "HOME",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "LOGNAME",
    "PATH",
    "SHELL",
    "TMPDIR",
    "USER",
)


def gate_environment() -> dict[str, str]:
    return {name: os.environ[name] for name in GATE_ENVIRONMENT if name in os.environ}


def command_result(
    command: Sequence[str],
    cwd: Path,
    timeout: int = 600,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            command,
            cwd=cwd,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )
    except FileNotFoundError:
        return subprocess.CompletedProcess(
            list(command), 127, "", f"required command is unavailable: {command[0]}"
        )
    except subprocess.TimeoutExpired as error:
        stdout = error.stdout if isinstance(error.stdout, str) else ""
        stderr = error.stderr if isinstance(error.stderr, str) else ""
        return subprocess.CompletedProcess(
            list(command),
            124,
            stdout,
            stderr or f"command timed out after {timeout} seconds",
        )


def validate_identifier(value: str, label: str) -> None:
    if not IDENTIFIER.fullmatch(value):
        raise EvidenceError(f"invalid {label}: {value!r}")


def reject_sensitive_text(value: str | None, label: str) -> None:
    if value and any(pattern.search(value) for pattern in SENSITIVE_CONTENT):
        raise EvidenceError(f"{label} may contain a secret; sanitize it first")


def sanitized_repository_url(value: str | None) -> str | None:
    if value is None or "://" not in value:
        return value
    parsed = urlsplit(value)
    if not parsed.hostname:
        return None
    host = parsed.hostname
    if parsed.port:
        host = f"{host}:{parsed.port}"
    return urlunsplit((parsed.scheme, host, parsed.path, "", ""))


def load_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise EvidenceError(f"missing file: {path}") from error
    except json.JSONDecodeError as error:
        raise EvidenceError(f"invalid JSON in {path}: {error.msg}") from error
    if not isinstance(value, dict):
        raise EvidenceError(f"expected a JSON object in {path}")
    return value


def write_json_new(
    path: Path, value: dict[str, Any], *, readonly: bool = False
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("x", encoding="utf-8") as destination:
            json.dump(value, destination, indent=2, sort_keys=True)
            destination.write("\n")
    except FileExistsError as error:
        raise EvidenceError(
            f"refusing to overwrite existing evidence: {path}"
        ) from error
    if readonly:
        path.chmod(0o444)


def atomic_write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as destination:
            json.dump(value, destination, indent=2, sort_keys=True)
            destination.write("\n")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def run_directory(root: Path, run_id: str) -> Path:
    validate_identifier(run_id, "run ID")
    return root / "evidence" / "runs" / run_id


def manifest_path(root: Path, run_id: str) -> Path:
    return run_directory(root, run_id) / "manifest.json"


@contextmanager
def manifest_lock(root: Path, run_id: str) -> Iterator[None]:
    """Serialize manifest updates across threads and local processes."""
    lock_key = sha256_bytes(str(manifest_path(root, run_id)).encode("utf-8"))
    lock_path = Path(tempfile.gettempdir()) / f"adlc-{lock_key}.lock"
    with THREAD_LOCK, lock_path.open("a+b") as lock_file:
        if os.name == "nt":
            lock_file.seek(0)
            lock_file.write(b"\0")
            lock_file.flush()
            lock_file.seek(0)
            FILE_LOCK.locking(lock_file.fileno(), FILE_LOCK.LK_LOCK, 1)
        else:
            FILE_LOCK.flock(lock_file.fileno(), FILE_LOCK.LOCK_EX)
        try:
            yield
        finally:
            if os.name == "nt":
                lock_file.seek(0)
                FILE_LOCK.locking(lock_file.fileno(), FILE_LOCK.LK_UNLCK, 1)
            else:
                FILE_LOCK.flock(lock_file.fileno(), FILE_LOCK.LOCK_UN)


def canonical_adlc_version(root: Path) -> str:
    version_path = root / "VERSION"
    try:
        version = version_path.read_text(encoding="utf-8").strip()
    except FileNotFoundError as error:
        raise EvidenceError(
            f"missing canonical ADLC version: {version_path}"
        ) from error
    if not version:
        raise EvidenceError("canonical ADLC version is empty")
    return version


def quality_gate_definitions(root: Path) -> list[dict[str, Any]]:
    data = load_json(root / "quality-gates.json")
    gates: list[dict[str, Any]] = []
    for index, item in enumerate(data.get("required_gates", []), start=1):
        gate = require_mapping(item, f"required_gates[{index}]")
        command = gate.get("command")
        if not isinstance(command, str) or not command:
            raise EvidenceError("required gate command must be a non-empty string")
        mode = gate.get("execution_mode", "argv")
        if mode not in {"argv", "shell"}:
            raise EvidenceError("quality gate execution_mode must be argv or shell")
        gates.append(
            {
                "name": str(gate.get("name") or command),
                "command": command,
                "execution_mode": mode,
            }
        )
    for command in data.get("required_commands", []):
        if not isinstance(command, str) or not command:
            raise EvidenceError("required command must be a non-empty string")
        if not any(gate["command"] == command for gate in gates):
            gates.append(
                {"name": command, "command": command, "execution_mode": "argv"}
            )
    return gates


def git_head(project_root: Path) -> str | None:
    return run_command("git", "rev-parse", "HEAD", cwd=project_root)


def working_tree_fingerprint(project_root: Path) -> str:
    digest = hashlib.sha256()
    for command in (
        ("git", "status", "--porcelain=v1", "-z"),
        ("git", "diff", "--binary", "HEAD", "--"),
        ("git", "diff", "--cached", "--binary", "HEAD", "--"),
    ):
        result = command_result(command, project_root, timeout=60)
        digest.update(b"\0".join(part.encode("utf-8") for part in command))
        digest.update(str(result.returncode).encode("ascii"))
        digest.update(result.stdout.encode("utf-8", "surrogateescape"))
        digest.update(result.stderr.encode("utf-8", "surrogateescape"))
    untracked = command_result(
        ("git", "ls-files", "--others", "--exclude-standard", "-z"),
        project_root,
        timeout=60,
    )
    for name in sorted(filter(None, untracked.stdout.split("\0"))):
        path = project_root / name
        if path.is_file():
            digest.update(name.encode("utf-8", "surrogateescape"))
            digest.update(sha256_file(path).encode("ascii"))
    return digest.hexdigest()


def ensure_no_hidden_changes(project_root: Path) -> None:
    listing = command_result(("git", "ls-files", "-v", "-z"), project_root, timeout=60)
    hidden = [
        entry.partition(" ")[2]
        for entry in filter(None, listing.stdout.split("\0"))
        if entry.partition(" ")[0].islower() or entry.partition(" ")[0].upper() == "S"
    ]
    if hidden:
        raise EvidenceError(
            "assume-unchanged or skip-worktree flags hide working-tree changes: "
            + ", ".join(hidden[:5])
        )


def repository_state(project_root: Path) -> dict[str, Any]:
    ensure_no_hidden_changes(project_root)
    return {
        "head": git_head(project_root),
        "branch": run_command("git", "branch", "--show-current", cwd=project_root),
        "working_tree_status": run_command(
            "git", "status", "--porcelain", cwd=project_root
        )
        or "",
        "working_tree_fingerprint": working_tree_fingerprint(project_root),
    }


def changed_fields(
    before: object, after: object, prefix: str = ""
) -> list[dict[str, Any]]:
    """Return compact hashes for changed manifest paths."""
    if before == after:
        return []
    if isinstance(before, dict) and isinstance(after, dict):
        changes: list[dict[str, Any]] = []
        for key in sorted(before.keys() | after.keys()):
            path = f"{prefix}.{key}" if prefix else key
            if key not in before:
                changes.append(
                    {"path": path, "before": None, "after": json_sha256(after[key])}
                )
            elif key not in after:
                changes.append(
                    {"path": path, "before": json_sha256(before[key]), "after": None}
                )
            else:
                changes.extend(changed_fields(before[key], after[key], path))
        return changes
    return [
        {
            "path": prefix or "$",
            "before": json_sha256(before),
            "after": json_sha256(after),
        }
    ]


def event_path(root: Path, run_id: str, revision: int) -> Path:
    return run_directory(root, run_id) / "events" / f"event-{revision:04d}.json"


def append_event(
    root: Path,
    run_id: str,
    event_type: str,
    before: dict[str, Any] | None,
    after: dict[str, Any],
    directory: Path | None = None,
) -> None:
    revision = after["revision"]
    events = (directory or run_directory(root, run_id)) / "events"
    previous = events / f"event-{revision - 1:04d}.json"
    event = {
        "schema_version": EVENT_SCHEMA_VERSION,
        "run_id": run_id,
        "sequence": revision,
        "event_type": event_type,
        "recorded_at": utc_now(),
        "previous_event_sha256": sha256_file(previous) if previous.is_file() else None,
        "manifest_sha256": json_sha256(after),
        "changes": changed_fields(before or {}, after),
    }
    write_json_new(events / f"event-{revision:04d}.json", event, readonly=True)


def validate_timestamp(value: object, label: str, *, nullable: bool = False) -> None:
    if value is None and nullable:
        return
    if not isinstance(value, str):
        raise EvidenceError(f"{label} must be an RFC 3339 timestamp")
    try:
        datetime.fromisoformat(value)
    except ValueError as error:
        raise EvidenceError(f"{label} must be an RFC 3339 timestamp") from error


def require_mapping(value: object, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise EvidenceError(f"{label} must be an object")
    return value


def require_list(value: object, label: str) -> list[Any]:
    if not isinstance(value, list):
        raise EvidenceError(f"{label} must be an array")
    return value


def manifest_lifecycle(manifest: dict[str, Any]) -> LifecycleState:
    try:
        return lifecycle_from_dict(manifest.get("lifecycle"))
    except LifecycleError as error:
        raise EvidenceError(str(error)) from error


def validate_manifest(manifest: dict[str, Any], expected_run_id: str) -> None:
    required = {
        "schema_version",
        "run_id",
        "revision",
        "started_at",
        "ended_at",
        "project",
        "adlc",
        "context",
        "git",
        "lifecycle",
        "transitions",
        "governance",
        "retrospective",
        "verification",
        "risk_assessments",
        "human_decisions",
        "failures_and_interventions",
        "artifacts",
    }
    missing = sorted(required - manifest.keys())
    if missing:
        raise EvidenceError(f"manifest missing required fields: {', '.join(missing)}")
    if manifest["schema_version"] != SCHEMA_VERSION:
        raise EvidenceError("unsupported manifest schema_version")
    if manifest["run_id"] != expected_run_id:
        raise EvidenceError("manifest run_id does not match its run directory")
    validate_identifier(expected_run_id, "run ID")
    if not isinstance(manifest["revision"], int) or manifest["revision"] < 1:
        raise EvidenceError("manifest revision must be a positive integer")
    validate_timestamp(manifest["started_at"], "started_at")
    validate_timestamp(manifest["ended_at"], "ended_at", nullable=True)

    project = require_mapping(manifest["project"], "project")
    if not isinstance(project.get("name"), str) or not project["name"]:
        raise EvidenceError("project.name must be a non-empty string")
    adlc = require_mapping(manifest["adlc"], "adlc")
    if not isinstance(adlc.get("version"), str) or not adlc["version"]:
        raise EvidenceError("adlc.version must be a non-empty string")
    require_list(adlc.get("skills"), "adlc.skills")
    context = require_mapping(manifest["context"], "context")
    original_request = context.get("original_request")
    if not isinstance(original_request, str) or not original_request:
        raise EvidenceError("runs require context.original_request")
    specification = context.get("specification")
    if specification is not None:
        specification = require_mapping(specification, "context.specification")
        if not isinstance(specification.get("path"), str) or not SHA256.fullmatch(
            str(specification.get("sha256", ""))
        ):
            raise EvidenceError("context.specification requires a path and sha256")
    require_mapping(manifest["git"], "git")

    lifecycle = manifest_lifecycle(manifest)
    if lifecycle.active_run_id != expected_run_id:
        raise EvidenceError("lifecycle active_run_id does not match the run")
    if (manifest["ended_at"] is None) != lifecycle.open:
        raise EvidenceError("run closure timestamp does not match lifecycle state")
    transitions = require_list(manifest["transitions"], "transitions")
    if len(transitions) != len(lifecycle.history):
        raise EvidenceError("transition log does not match lifecycle history")
    path = (*lifecycle.history, lifecycle.current_state)
    for index, entry_value in enumerate(transitions):
        entry = require_mapping(entry_value, f"transitions[{index}]")
        if (entry.get("from"), entry.get("to")) != (path[index], path[index + 1]):
            raise EvidenceError(
                f"transitions[{index}] does not match lifecycle history"
            )

    governance = require_mapping(manifest["governance"], "governance")
    controls = require_mapping(governance.get("controls"), "governance.controls")
    for control in GOVERNANCE_CONTROLS:
        value = require_mapping(controls.get(control), f"governance.controls.{control}")
        if value.get("enforcement") not in {"procedural", "technical"}:
            raise EvidenceError(f"governance control {control} lacks enforcement")
    require_mapping(manifest["retrospective"], "retrospective")

    verification = require_mapping(manifest["verification"], "verification")
    for field in ("quality_gates", "unverified_acceptance_criteria"):
        require_list(verification.get(field), f"verification.{field}")
    for index, gate_value in enumerate(verification["quality_gates"]):
        gate = require_mapping(gate_value, f"verification.quality_gates[{index}]")
        if gate.get("source") != GATE_SOURCE:
            raise EvidenceError("quality gate results must come from asf gate run")
    require_list(manifest["risk_assessments"], "risk_assessments")
    citations_start = manifest.get("citations_from_decision", 0)
    if not isinstance(citations_start, int) or citations_start < 0:
        raise EvidenceError("citations_from_decision must be a non-negative integer")
    for index, decision_value in enumerate(
        require_list(manifest["human_decisions"], "human_decisions")
    ):
        decision = require_mapping(decision_value, f"human_decisions[{index}]")
        if decision.get("actor") != "human" or not decision.get("provenance"):
            raise EvidenceError(f"human_decisions[{index}] lacks verified provenance")
        # Rulings recorded before citations were required have no article and
        # stay readable: a run created since then has a "rulings" list, and a
        # legacy run records where citations start when it gains one.
        if (
            decision.get("kind") == "ruling"
            and "rulings" in manifest
            and index >= citations_start
        ):
            validate_ruling_article(decision, f"human_decisions[{index}]")
    for index, usage_value in enumerate(
        require_list(manifest.get("usage", []), "usage")
    ):
        validate_usage(require_mapping(usage_value, f"usage[{index}]"), index)
    for index, ruling_value in enumerate(
        require_list(manifest.get("rulings", []), "rulings")
    ):
        ruling = require_mapping(ruling_value, f"rulings[{index}]")
        validate_ruling_article(ruling, f"rulings[{index}]")
    require_list(manifest["failures_and_interventions"], "failures_and_interventions")

    for index, artifact_value in enumerate(
        require_list(manifest["artifacts"], "artifacts")
    ):
        artifact = require_mapping(artifact_value, f"artifacts[{index}]")
        if artifact.get("type") not in {
            "file",
            "reference",
            "derived",
            "repository",
        }:
            raise EvidenceError(f"artifacts[{index}].type is invalid")
        artifact_type = artifact["type"]
        valid_categories = (
            DERIVED_CATEGORIES if artifact_type == "derived" else RAW_CATEGORIES
        )
        if artifact.get("category") not in valid_categories:
            raise EvidenceError(f"artifacts[{index}].category is invalid")
        if artifact_type in {"file", "derived", "repository"} and not SHA256.fullmatch(
            str(artifact.get("sha256", ""))
        ):
            raise EvidenceError(f"artifacts[{index}].sha256 is invalid")
        if artifact_type == "derived":
            require_list(
                artifact.get("supporting_evidence"),
                f"artifacts[{index}].supporting_evidence",
            )
        if artifact_type == "repository":
            repository_path = artifact.get("repository_path")
            if not isinstance(repository_path, str) or not repository_path:
                raise EvidenceError(f"artifacts[{index}].repository_path is invalid")
            commit = artifact.get("commit")
            if not isinstance(commit, str) or not commit:
                raise EvidenceError(f"artifacts[{index}].commit is invalid")


USAGE_NAME = re.compile(r"^[a-z][a-z0-9-]{0,31}$")


def validate_usage(record: dict[str, Any], index: int) -> None:
    window = record.get("window_used")
    turns = record.get("turns")
    if (
        not isinstance(record.get("role"), str)
        or not USAGE_NAME.fullmatch(record["role"])
        or not isinstance(record.get("provider"), str)
        or not USAGE_NAME.fullmatch(record["provider"])
        or isinstance(window, bool)
        or not isinstance(window, int | float)
        or not 0 <= window <= 1
        or isinstance(turns, bool)
        or not isinstance(turns, int)
        or turns < 0
    ):
        raise EvidenceError(f"usage[{index}] is malformed")


def usage_pause_at(project_root: Path, base_branch: str) -> float:
    try:
        refs = trusted_base_refs(project_root, base_branch)
        return effective_cost_controls(project_root, refs).usage_pause_at
    except (TrustedBaseError, WorkflowConfigError, RiskError) as error:
        raise EvidenceError(f"the usage threshold cannot be read: {error}") from error


def latest_usage(manifest: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """The most recent usage record of each provider."""
    latest: dict[str, dict[str, Any]] = {}
    for record in manifest.get("usage", []):
        latest[record["provider"]] = record
    return latest


def exhausted_providers(manifest: dict[str, Any], project_root: Path) -> list[str]:
    pause_at = usage_pause_at(project_root, manifest["git"]["base_branch"])
    return sorted(
        provider
        for provider, record in latest_usage(manifest).items()
        if record["window_used"] >= pause_at
    )


def usage_record(
    root: Path,
    project_root: Path,
    run_id: str,
    role: str,
    provider: str,
    window_used: float,
    turns: int,
) -> dict[str, Any]:
    """Record usage; at or over the threshold the run enters waiting-usage."""
    base_branch = load_run(root, run_id)["git"]["base_branch"]
    pause_at = usage_pause_at(project_root, base_branch)

    def record(manifest: dict[str, Any]) -> None:
        state = require_open_run(manifest)
        entry = {
            "role": role,
            "provider": provider,
            "window_used": window_used,
            "turns": turns,
            "state": state.current_state,
            "recorded_at": utc_now(),
        }
        validate_usage(entry, len(manifest.setdefault("usage", [])))
        manifest["usage"].append(entry)

    manifest = update_manifest(root, run_id, record, event_type="usage.recorded")
    state = manifest_lifecycle(manifest)
    paused = window_used >= pause_at and state.current_state != WAITING_USAGE
    if paused:
        transition_run(
            root,
            project_root,
            run_id,
            WAITING_USAGE,
            f"{provider} usage at {window_used:.0%} reached the {pause_at:.0%} "
            "pause threshold (§15.4); no new agent turns",
        )
    return {
        "pause_at": pause_at,
        "paused": paused or state.current_state == WAITING_USAGE,
    }


def usage_status(root: Path, project_root: Path, run_id: str) -> dict[str, Any]:
    """Whether new agent turns may start, and usage totals per role."""
    manifest = load_run(root, run_id)
    state = manifest_lifecycle(manifest)
    exhausted = exhausted_providers(manifest, project_root)
    totals: dict[str, int] = {}
    for record in manifest.get("usage", []):
        key = f"{record['role']}@{record['provider']}"
        totals[key] = totals.get(key, 0) + record["turns"]
    return {
        "state": state.current_state,
        "turns_allowed": state.open
        and state.current_state != WAITING_USAGE
        and not exhausted,
        "exhausted_providers": exhausted,
        "latest": latest_usage(manifest),
        "turns_by_role": totals,
    }


def validate_ruling_article(ruling: dict[str, Any], label: str) -> None:
    article = ruling.get("article")
    if not isinstance(article, str) or not ARTICLE_ID.fullmatch(article):
        raise EvidenceError(f"{label} cites no constitution article")


def cited_article(
    root: Path, project_root: Path, base_branch: str, article: str | None
) -> tuple[str, str]:
    """Resolve a citation against the approved constitution only.

    Returns the article ID and the SHA-256 of the cited text, so the ledger
    records exactly which rule the ruling relied on.
    """
    try:
        refs = trusted_base_refs(project_root, base_branch)
    except TrustedBaseError as error:
        raise EvidenceError(f"the constitution cannot be checked: {error}") from error
    findings = constitution_weakening(project_root, refs, root)
    if findings:
        raise EvidenceError(
            "rulings must cite the approved constitution, but it is weakened: "
            + "; ".join(findings)
        )
    # Citation authority is what has landed: origin's verified base (a local
    # base may hold unpublished amendments) plus the core's inherited articles.
    # Without a verified origin only inherited articles can be cited. The
    # weakening check above still uses every ref.
    published = [ref for ref in refs if ref.startswith("refs/remotes/")]
    try:
        return require_article(
            project_root, article, approved_digests(project_root, published, root)
        )
    except ConstitutionError as error:
        raise EvidenceError(str(error)) from error


def article_heading(project_root: Path, article: str) -> str:
    """The cited article's heading line, shown to the human who confirms it."""
    try:
        text = load_constitution(project_root).articles[article]
    except (ConstitutionError, KeyError) as error:
        raise EvidenceError(f"cannot show article {article}") from error
    return text.split("\n", 1)[0].removeprefix("## ")


def load_manifest(root: Path, run_id: str) -> dict[str, Any]:
    manifest = load_json(manifest_path(root, run_id))
    validate_manifest(manifest, run_id)
    return manifest


def pending_manifest_path(root: Path, run_id: str) -> Path:
    return run_directory(root, run_id) / "manifest.pending.json"


def recover_interrupted_update(root: Path, run_id: str) -> None:
    """Finish or discard an update interrupted between its writes.

    An update writes the pending manifest, then its event, then replaces the
    manifest. If the event exists and matches the pending manifest, the update
    is rolled forward; otherwise the pending manifest is discarded. Must be
    called with the manifest lock held.
    """
    pending = pending_manifest_path(root, run_id)
    if not pending.is_file():
        return
    current = load_json(manifest_path(root, run_id))
    try:
        proposed = load_json(pending)
    except EvidenceError:
        pending.unlink()
        return
    revision = current.get("revision")
    if not isinstance(revision, int):
        pending.unlink()
        return
    following = event_path(root, run_id, revision + 1)
    if (
        following.is_file()
        and proposed.get("revision") == revision + 1
        and load_json(following).get("manifest_sha256") == json_sha256(proposed)
    ):
        os.replace(pending, manifest_path(root, run_id))
    else:
        pending.unlink()


def load_run(root: Path, run_id: str) -> dict[str, Any]:
    """Load and verify a run, completing any interrupted update first.

    The manifest and its ledger are read and verified under one lock, so a
    concurrent writer cannot make an intact ledger look inconsistent.
    """
    with manifest_lock(root, run_id):
        recover_interrupted_update(root, run_id)
        manifest = load_manifest(root, run_id)
        verify_ledger(root, run_id, manifest)
        return manifest


def validate_artifacts(root: Path, run_id: str, manifest: dict[str, Any]) -> None:
    directory = run_directory(root, run_id)
    for artifact in manifest["artifacts"]:
        if artifact["type"] in {"reference", "repository"}:
            continue
        path = directory / artifact["path"]
        if not path.is_file():
            raise EvidenceError(f"missing evidence: {artifact['path']}")
        if sha256_file(path) != artifact["sha256"]:
            raise EvidenceError(f"evidence hash mismatch: {artifact['path']}")


def validate_events(root: Path, run_id: str, manifest: dict[str, Any]) -> None:
    previous_hash: str | None = None
    for sequence in range(1, manifest["revision"] + 1):
        path = event_path(root, run_id, sequence)
        event = load_json(path)
        if event.get("schema_version") != EVENT_SCHEMA_VERSION:
            raise EvidenceError(f"unsupported event schema: {path.name}")
        if event.get("run_id") != run_id or event.get("sequence") != sequence:
            raise EvidenceError(f"event identity mismatch: {path.name}")
        if event.get("previous_event_sha256") != previous_hash:
            raise EvidenceError(f"event chain mismatch: {path.name}")
        require_list(event.get("changes"), f"{path.name}.changes")
        previous_hash = sha256_file(path)
    expected = {
        event_path(root, run_id, sequence).name
        for sequence in range(1, manifest["revision"] + 1)
    }
    present = {path.name for path in (run_directory(root, run_id) / "events").glob("*")}
    if present != expected:
        raise EvidenceError("event journal extends beyond manifest revision")
    final_event = load_json(event_path(root, run_id, manifest["revision"]))
    if final_event.get("manifest_sha256") != json_sha256(manifest):
        raise EvidenceError("current manifest does not match the final event")


def verify_ledger(root: Path, run_id: str, manifest: dict[str, Any]) -> None:
    """Refuse to trust or extend a run whose ledger or evidence was altered."""
    validate_artifacts(root, run_id, manifest)
    validate_events(root, run_id, manifest)


def update_manifest(
    root: Path,
    run_id: str,
    update: Callable[[dict[str, Any]], bool | None],
    *,
    event_type: str = "manifest.updated",
) -> dict[str, Any]:
    path = manifest_path(root, run_id)
    with manifest_lock(root, run_id):
        recover_interrupted_update(root, run_id)
        manifest = load_manifest(root, run_id)
        verify_ledger(root, run_id, manifest)
        before = copy.deepcopy(manifest)
        revision = manifest["revision"]
        changed = update(manifest)
        if changed is False:
            return manifest
        manifest["revision"] = revision + 1
        manifest["updated_at"] = utc_now()
        validate_manifest(manifest, run_id)
        pending = pending_manifest_path(root, run_id)
        atomic_write_json(pending, manifest)
        append_event(root, run_id, event_type, before, manifest)
        os.replace(pending, path)
        return manifest


def skill_records(project_root: Path) -> list[dict[str, Any]]:
    skills_root = project_root / ".codex" / "skills"
    records: list[dict[str, Any]] = []
    if not skills_root.is_dir():
        return records
    for skill_file in sorted(skills_root.glob("*/SKILL.md")):
        records.append(
            {
                "name": skill_file.parent.name,
                "version": None,
                "sha256": sha256_file(skill_file),
            }
        )
    return records


def new_run_id() -> str:
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    return f"{timestamp}-{secrets.token_hex(4)}"


def quality_gate_blockers(root: Path, project_root: Path, base_branch: str) -> None:
    """Weakened quality gates are a hard failure (AGENTS.md, spec section 10)."""
    blockers = [
        item
        for item in preflight_quality_gate_issues(project_root, root, base_branch)
        if item["code"] in QUALITY_GATE_ISSUE_CODES and item["severity"] == "error"
    ]
    if blockers:
        details = "; ".join(item["message"] for item in blockers)
        raise EvidenceError(
            f"quality gates are weakened or unverifiable ({details}); "
            "weakening requires explicit human approval on the base branch"
        )


def public_base_published(project_root: Path, base_branch: str) -> bool:
    try:
        return base_published_on_origin(project_root, base_branch)
    except RiskError as error:
        raise EvidenceError(str(error)) from error


def create_run(args: argparse.Namespace) -> None:
    root = Path(args.root).resolve()
    project_root = Path.cwd().resolve()
    adlc_version = canonical_adlc_version(root)
    if adlc_version != EXPECTED_ADLC_VERSION:
        raise EvidenceError(
            f"core version {adlc_version!r} does not match {EXPECTED_ADLC_VERSION!r}"
        )
    run_id = args.run_id or new_run_id()
    validate_identifier(run_id, "run ID")
    for label in ("project", "harness", "model"):
        reject_sensitive_text(getattr(args, label), label)
    if not args.request_file:
        raise EvidenceError("runs require a non-empty initiating request artifact")
    request_content = safe_attachment(
        Path(args.request_file).resolve(), "original-request.txt"
    )
    if not request_content.strip():
        raise EvidenceError("initiating request artifact must be non-empty")
    directory = run_directory(root, run_id)
    if directory.exists():
        raise EvidenceError(f"run already exists: {run_id}")
    try:
        config = load_config(root)
        origin = run_command("git", "remote", "get-url", "origin", cwd=project_root)
        if (
            config.repository_visibility == "public" or origin is not None
        ) and not public_base_published(project_root, config.base_branch):
            raise EvidenceError(
                "first publication of the base branch is high risk and is not done "
                "by `asf run new` (a public repository, or an existing origin whose "
                "visibility cannot be verified); publish the base branch explicitly"
            )
        # The inherited articles are checked before bootstrap can commit or
        # publish anything, so a weakened constitution never reaches the base.
        inherited = inherited_weakening(project_root, root)
        if inherited:
            raise EvidenceError(
                f"the constitution is weakened ({'; '.join(inherited)}); "
                "nothing was committed or published"
            )

        def constitution_before_publish() -> None:
            # The staged and committed constitution (after Git attributes and
            # filters) must keep the inherited articles before anything is pushed.
            # The base branch is what gets pushed, and it may differ from HEAD.
            findings = constitution_weakening(project_root, [], root) + ref_weakening(
                project_root, f"refs/heads/{config.base_branch}", root
            )
            if findings:
                raise EvidenceError(
                    f"the constitution is weakened ({'; '.join(findings)}); "
                    "nothing was published"
                )

        bootstrap_project(
            project_root, config, before_publish=constitution_before_publish
        )
    except (ConfigError, GitOpsError) as error:
        raise EvidenceError(str(error)) from error

    base_branch = config.base_branch
    preflight = run_preflight(project_root, root, base_branch)
    quality_gate_blockers(root, project_root, base_branch)

    # Build the run in a staging directory and publish it with one rename, so
    # an interrupted creation never leaves a half-written run behind.
    final_directory = directory
    directory = directory.parent / f".staging-{run_id}-{secrets.token_hex(4)}"
    for category in RAW_CATEGORIES:
        (directory / "raw" / category).mkdir(parents=True, exist_ok=False)
    (directory / "events").mkdir()
    for category in DERIVED_CATEGORIES:
        (directory / "derived" / category).mkdir(parents=True, exist_ok=False)

    preflight_path = directory / "raw" / "observations" / "preflight.json"
    write_json_new(preflight_path, preflight, readonly=True)
    preflight_artifact = {
        "type": "file",
        "category": "observations",
        "path": "raw/observations/preflight.json",
        "sha256": sha256_file(preflight_path),
        "size": preflight_path.stat().st_size,
        "created_at": utc_now(),
    }
    request_path = directory / "raw" / "inputs" / "original-request.txt"
    request_path.write_bytes(request_content)
    request_path.chmod(0o444)
    original_request = "raw/inputs/original-request.txt"
    artifacts: list[dict[str, Any]] = [
        preflight_artifact,
        {
            "type": "file",
            "category": "inputs",
            "path": original_request,
            "sha256": sha256_bytes(request_content),
            "size": len(request_content),
            "created_at": utc_now(),
        },
    ]

    git_commit = run_command("git", "rev-parse", "HEAD", cwd=project_root)
    origin = sanitized_repository_url(
        run_command("git", "config", "--get", "remote.origin.url", cwd=project_root)
    )
    agents_path = project_root / "AGENTS.md"
    manifest: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "run_id": run_id,
        "revision": 1,
        "started_at": utc_now(),
        "ended_at": None,
        "project": {"name": args.project or project_root.name, "repository": origin},
        "adlc": {
            "version": adlc_version,
            "agents_md_sha256": (
                sha256_file(agents_path) if agents_path.is_file() else None
            ),
            "skills": skill_records(project_root),
        },
        "context": {
            "original_request": original_request,
            "specification": None,
            "harness": args.harness,
            "model": args.model,
            "runtime_versions": {
                "python": platform.python_version(),
                "git": run_command("git", "--version", cwd=project_root),
                "uv": run_command("uv", "--version", cwd=project_root),
            },
        },
        "git": {
            "branch": run_command("git", "branch", "--show-current", cwd=project_root),
            "base_branch": base_branch,
            "commits": [git_commit] if git_commit else [],
            "origin": origin,
        },
        "lifecycle": new_lifecycle(run_id).as_dict(),
        "transitions": [],
        "governance": {
            "controls": copy.deepcopy(GOVERNANCE_CONTROLS),
            "preflight_evidence": preflight_artifact["path"],
        },
        "retrospective": {"status": "not_due", "required_action": None},
        "verification": {"quality_gates": [], "unverified_acceptance_criteria": []},
        "risk_assessments": [],
        "human_decisions": [],
        "rulings": [],
        "usage": [],
        "failures_and_interventions": [],
        "artifacts": artifacts,
    }
    validate_manifest(manifest, run_id)
    write_json_new(directory / "manifest.json", manifest)
    append_event(root, run_id, "run.created", None, manifest, directory=directory)
    if final_directory.exists():
        raise EvidenceError(f"run already exists: {run_id}")
    os.rename(directory, final_directory)
    print(run_id)


def safe_attachment(source: Path, name: str) -> bytes:
    if Path(name).name != name or name in {".", ".."}:
        raise EvidenceError("attachment name must be a plain file name")
    if SENSITIVE_NAMES.search(source.name) or SENSITIVE_NAMES.search(name):
        raise EvidenceError("attachment name may contain sensitive material")
    try:
        size = source.stat().st_size
    except FileNotFoundError as error:
        raise EvidenceError(f"attachment does not exist: {source}") from error
    if not source.is_file():
        raise EvidenceError(f"attachment is not a regular file: {source}")
    if size > MAX_ATTACHMENT_BYTES:
        raise EvidenceError("attachment is too large; store an external reference")
    content = source.read_bytes()
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError as error:
        raise EvidenceError("binary evidence must be stored as a reference") from error
    if "\x00" in text:
        raise EvidenceError("binary evidence must be stored as a reference")
    reject_sensitive_text(text, "attachment")
    return content


def attach_file(
    root: Path, run_id: str, category: str, source: Path, name: str | None
) -> dict[str, Any]:
    target_name = name or source.name
    content = safe_attachment(source, target_name)
    digest = sha256_bytes(content)
    result: dict[str, Any] = {}

    def add_artifact(manifest: dict[str, Any]) -> bool:
        nonlocal result
        for existing in manifest["artifacts"]:
            if (
                existing["type"] == "file"
                and existing["category"] == category
                and existing.get("sha256") == digest
            ):
                result = existing
                return False
        destination = run_directory(root, run_id) / "raw" / category / target_name
        try:
            with destination.open("xb") as target:
                target.write(content)
        except FileExistsError as error:
            raise EvidenceError(
                f"refusing to overwrite existing evidence: {destination}"
            ) from error
        destination.chmod(0o444)
        relative = destination.relative_to(run_directory(root, run_id)).as_posix()
        result = {
            "type": "file",
            "category": category,
            "path": relative,
            "sha256": digest,
            "size": len(content),
            "created_at": utc_now(),
        }
        manifest["artifacts"].append(result)
        return True

    update_manifest(root, run_id, add_artifact, event_type="artifact.attached")
    if not result:
        raise EvidenceError("attachment was not registered")
    return result


def attach_command(args: argparse.Namespace) -> None:
    artifact = attach_file(
        Path(args.root).resolve(),
        args.run_id,
        args.category,
        Path(args.file).resolve(),
        args.name,
    )
    print(artifact["path"])


def derived_command(args: argparse.Namespace) -> None:
    root = Path(args.root).resolve()
    manifest = load_run(root, args.run_id)
    ensure_evidence_refs(manifest, args.support)
    if not args.support:
        raise EvidenceError("derived evidence requires raw supporting evidence")
    raw_paths = {
        artifact.get("path")
        for artifact in manifest["artifacts"]
        if artifact["type"] == "file"
    }
    if any(reference not in raw_paths for reference in args.support):
        raise EvidenceError("derived evidence must reference registered raw files")

    source = Path(args.file).resolve()
    target_name = args.name or source.name
    content = safe_attachment(source, target_name)
    digest = sha256_bytes(content)
    for existing in manifest["artifacts"]:
        if (
            existing["type"] == "derived"
            and existing["category"] == args.category
            and existing.get("sha256") == digest
            and existing.get("supporting_evidence") == args.support
        ):
            print(existing["path"])
            return
    destination = (
        run_directory(root, args.run_id) / "derived" / args.category / target_name
    )
    try:
        with destination.open("xb") as target:
            target.write(content)
    except FileExistsError as error:
        raise EvidenceError(
            f"refusing to overwrite existing evidence: {destination}"
        ) from error
    destination.chmod(0o444)
    relative = destination.relative_to(run_directory(root, args.run_id)).as_posix()
    artifact = {
        "type": "derived",
        "category": args.category,
        "path": relative,
        "sha256": digest,
        "size": len(content),
        "supporting_evidence": args.support,
        "created_at": utc_now(),
    }

    def add_derived(current: dict[str, Any]) -> None:
        current["artifacts"].append(artifact)

    update_manifest(root, args.run_id, add_derived, event_type="artifact.derived")
    print(relative)


def validate_reference_uri(uri: str) -> None:
    parsed = urlsplit(uri)
    if parsed.query or parsed.fragment or parsed.username or parsed.password:
        raise EvidenceError(
            "references must not contain credentials, queries, or fragments"
        )
    if parsed.scheme not in {"https", "s3", "file", "ci"}:
        raise EvidenceError("reference scheme must be https, s3, file, or ci")


def reference_command(args: argparse.Namespace) -> None:
    root = Path(args.root).resolve()
    existing_manifest = load_run(root, args.run_id)
    validate_reference_uri(args.uri)
    reject_sensitive_text(args.description, "reference description")
    for existing in existing_manifest["artifacts"]:
        if (
            existing["type"] == "reference"
            and existing["category"] == args.category
            and existing.get("uri") == args.uri
        ):
            print(args.uri)
            return
    artifact = {
        "type": "reference",
        "category": args.category,
        "uri": args.uri,
        "description": args.description,
        "created_at": utc_now(),
    }

    def add_reference(manifest: dict[str, Any]) -> None:
        manifest["artifacts"].append(artifact)

    update_manifest(root, args.run_id, add_reference, event_type="artifact.referenced")
    print(args.uri)


def repository_identity(artifact: dict[str, Any]) -> str:
    return f"repo:{artifact['repository_path']}@{artifact['commit']}"


def identify_command(args: argparse.Namespace) -> None:
    root = Path(args.root).resolve()
    project_root = Path.cwd().resolve()
    source = Path(args.file).resolve()
    try:
        relative = source.relative_to(project_root).as_posix()
    except ValueError as error:
        raise EvidenceError("repository evidence must be inside the project") from error
    if (
        run_command("git", "ls-files", "--error-unmatch", relative, cwd=project_root)
        is None
    ):
        raise EvidenceError("repository evidence must be tracked by Git")
    if not command_succeeds(
        "git", "diff", "--quiet", "HEAD", "--", relative, cwd=project_root
    ):
        raise EvidenceError("repository evidence must match the recorded commit")
    commit = run_command("git", "rev-parse", "HEAD", cwd=project_root)
    if commit is None:
        raise EvidenceError("unable to identify the current Git commit")
    artifact = {
        "type": "repository",
        "category": args.category,
        "repository_path": relative,
        "commit": commit,
        "sha256": sha256_file(source),
        "created_at": utc_now(),
    }
    identity = repository_identity(artifact)
    manifest = load_run(root, args.run_id)
    for existing in manifest["artifacts"]:
        if (
            existing["type"] == "repository"
            and repository_identity(existing) == identity
        ):
            if existing["sha256"] != artifact["sha256"]:
                raise EvidenceError(
                    "repository evidence hash conflicts with its identity"
                )
            print(identity)
            return

    def add_identity(current: dict[str, Any]) -> None:
        current["artifacts"].append(artifact)

    update_manifest(
        root, args.run_id, add_identity, event_type="artifact.repository-identified"
    )
    print(identity)


def ensure_evidence_refs(manifest: dict[str, Any], references: list[str]) -> None:
    known = {
        repository_identity(artifact)
        if artifact["type"] == "repository"
        else artifact.get("path", artifact.get("uri"))
        for artifact in manifest["artifacts"]
    }
    unknown = sorted(set(references) - known)
    if unknown:
        raise EvidenceError(f"unknown evidence reference: {', '.join(unknown)}")


def ensure_evidence_local(project_root: Path) -> None:
    if not command_succeeds(
        "git", "check-ignore", ".adlc/evidence/example.json", cwd=project_root
    ):
        raise EvidenceError(".adlc/evidence/ must be ignored by Git")
    tracked = run_command("git", "ls-files", ".adlc/evidence", cwd=project_root)
    if tracked:
        raise EvidenceError(".adlc/evidence/ contains tracked files")


def require_open_run(manifest: dict[str, Any]) -> LifecycleState:
    state = manifest_lifecycle(manifest)
    if not state.open:
        raise EvidenceError(f"run is {state.current_state}; it accepts no new results")
    return state


def gate_matches(record: dict[str, Any], gate: dict[str, Any]) -> bool:
    return bool(
        record.get("source") == GATE_SOURCE
        and record.get("name") == gate["name"]
        and record.get("command") == gate["command"]
        and record.get("execution_mode") == gate["execution_mode"]
    )


def gate_is_fresh(record: dict[str, Any], state: dict[str, Any]) -> bool:
    return bool(
        state["head"] is not None
        and record.get("head") == state["head"]
        and record.get("working_tree_fingerprint") == state["working_tree_fingerprint"]
    )


def verify_gate_execution(
    root: Path, manifest: dict[str, Any], record: dict[str, Any]
) -> None:
    """Require the immutable execution record behind a gate result to agree."""
    name = record.get("name")
    evidence = record.get("evidence")
    if not isinstance(evidence, list) or len(evidence) != 1:
        raise EvidenceError(f"quality gate {name} lacks its execution record")
    registered = [
        artifact
        for artifact in manifest["artifacts"]
        if artifact["type"] == "file"
        and artifact["category"] == "tests"
        and artifact.get("path") == evidence[0]
    ]
    if len(registered) != 1:
        raise EvidenceError(f"quality gate {name} execution record is not registered")
    path = run_directory(root, manifest["run_id"]) / registered[0]["path"]
    if not path.is_file() or sha256_file(path) != registered[0]["sha256"]:
        raise EvidenceError(f"quality gate {name} execution record was altered")
    executed = load_json(path)
    for field in ("name", "command", "execution_mode", "exit_code", "head"):
        if executed.get(field) != record.get(field):
            raise EvidenceError(f"quality gate {name} result disagrees with execution")
    if executed.get("working_tree_fingerprint") != record.get(
        "working_tree_fingerprint"
    ):
        raise EvidenceError(f"quality gate {name} result disagrees with execution")
    if executed.get("post_execution_head") != executed.get("head") or executed.get(
        "post_execution_working_tree_fingerprint"
    ) != executed.get("working_tree_fingerprint"):
        raise EvidenceError(f"quality gate {name} changed the repository it checked")


def size_report(
    project_root: Path, base_branch: str, base_ref: str | None = None
) -> dict[str, Any]:
    """The change's size against the §15.4 budget (strictest effective config)."""
    try:
        refs = trusted_base_refs(project_root, base_branch)
        if not refs:
            raise EvidenceError(f"base branch {base_branch!r} has no commit to compare")
        controls = effective_cost_controls(project_root, refs)
        measured_from = base_ref or next(
            (ref for ref in refs if ref.startswith("refs/remotes/")), refs[0]
        )
        return change_size(project_root, measured_from, controls)
    except (TrustedBaseError, WorkflowConfigError, RiskError) as error:
        raise EvidenceError(f"the change size cannot be measured: {error}") from error


def ensure_within_size_budget(project_root: Path, base_branch: str) -> None:
    report = size_report(project_root, base_branch)
    if not report["within_budget"]:
        raise EvidenceError(
            f"the change is {report['changed_lines']} changed lines, over the "
            f"{report['budget']}-line budget (§15.4); split it into stacked pull "
            "requests before review"
        )


def ensure_required_gates_current(
    manifest: dict[str, Any], root: Path, project_root: Path
) -> None:
    """Every required gate must have been executed by asf, passed, and be fresh.

    ``manifest`` must come from ``load_run`` or ``update_manifest``, which verify
    the ledger under the manifest lock.
    """
    quality_gate_blockers(root, project_root, manifest["git"]["base_branch"])
    state = repository_state(project_root)
    for gate in quality_gate_definitions(root):
        matching = [
            item
            for item in manifest["verification"]["quality_gates"]
            if gate_matches(item, gate)
        ]
        if not matching:
            raise EvidenceError(f"required quality gate has not run: {gate['name']}")
        record = matching[-1]
        if record.get("status") != "pass" or record.get("exit_code") != 0:
            raise EvidenceError(f"required quality gate did not pass: {gate['name']}")
        if not gate_is_fresh(record, state):
            raise EvidenceError(f"required quality gate is stale: {gate['name']}")
        verify_gate_execution(root, manifest, record)


def record_gate_artifact(
    root: Path, run_id: str, gate_name: str, record: dict[str, Any]
) -> dict[str, Any]:
    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "-", gate_name).strip("-") or "gate"
    destination = (
        run_directory(root, run_id)
        / "raw"
        / "tests"
        / f"quality-gate-{safe_name}-{secrets.token_hex(4)}.json"
    )
    write_json_new(destination, record, readonly=True)
    return {
        "type": "file",
        "category": "tests",
        "path": destination.relative_to(run_directory(root, run_id)).as_posix(),
        "sha256": sha256_file(destination),
        "size": destination.stat().st_size,
        "created_at": utc_now(),
    }


def select_gates(root: Path, names: Sequence[str]) -> list[dict[str, Any]]:
    gates = quality_gate_definitions(root)
    if not names:
        return gates
    selected: list[dict[str, Any]] = []
    for name in names:
        matching = [
            gate for gate in gates if gate["name"] == name or gate["command"] == name
        ]
        if not matching:
            raise EvidenceError(f"unknown required deterministic gate: {name}")
        selected.append(matching[0])
    return selected


def execute_gate(
    root: Path, project_root: Path, run_id: str, gate: dict[str, Any]
) -> str:
    before_state = repository_state(project_root)
    started_at = utc_now()
    environment = gate_environment()
    if gate["execution_mode"] == "shell":
        result = command_result(
            ["/bin/sh", "-c", gate["command"]], project_root, env=environment
        )
    else:
        result = command_result(
            shlex.split(gate["command"]), project_root, env=environment
        )
    ended_at = utc_now()
    after_state = repository_state(project_root)
    stable = (
        after_state["head"] == before_state["head"]
        and after_state["working_tree_fingerprint"]
        == before_state["working_tree_fingerprint"]
    )
    status = "pass" if result.returncode == 0 and stable else "fail"
    execution_record = {
        "schema_version": SCHEMA_VERSION,
        "name": gate["name"],
        "command": gate["command"],
        "execution_mode": gate["execution_mode"],
        "started_at": started_at,
        "ended_at": ended_at,
        "exit_code": result.returncode,
        "status": status,
        "repository_stable": stable,
        "environment": sorted(environment),
        "stdout": result.stdout,
        "stderr": result.stderr,
        "head": before_state["head"],
        "branch": before_state["branch"],
        "working_tree_status": before_state["working_tree_status"],
        "working_tree_fingerprint": before_state["working_tree_fingerprint"],
        "post_execution_head": after_state["head"],
        "post_execution_working_tree_fingerprint": after_state[
            "working_tree_fingerprint"
        ],
    }
    artifact = record_gate_artifact(root, run_id, gate["name"], execution_record)

    def record(manifest: dict[str, Any]) -> None:
        require_open_run(manifest)
        manifest["artifacts"].append(artifact)
        manifest["verification"]["quality_gates"].append(
            {
                "name": gate["name"],
                "command": gate["command"],
                "execution_mode": gate["execution_mode"],
                "source": GATE_SOURCE,
                "status": status,
                "exit_code": result.returncode,
                "repository_stable": stable,
                "head": before_state["head"],
                "branch": before_state["branch"],
                "working_tree_status": before_state["working_tree_status"],
                "working_tree_fingerprint": before_state["working_tree_fingerprint"],
                "evidence": [artifact["path"]],
                "recorded_at": ended_at,
            }
        )

    update_manifest(root, run_id, record, event_type="quality-gate.executed")
    return status


def gate_run(root: Path, project_root: Path, run_id: str, names: Sequence[str]) -> bool:
    """Execute required gates; return True only if every selected gate passed."""
    manifest = load_run(root, run_id)  # verified under the manifest lock
    require_open_run(manifest)
    quality_gate_blockers(root, project_root, manifest["git"]["base_branch"])
    if git_head(project_root) is None:
        raise EvidenceError("gates require a commit at HEAD")
    all_passed = True
    for gate in select_gates(root, names):
        status = execute_gate(root, project_root, run_id, gate)
        print(json.dumps({"name": gate["name"], "status": status}, sort_keys=True))
        all_passed = all_passed and status == "pass"
    return all_passed


def gate_check(root: Path, project_root: Path, run_id: str) -> None:
    manifest = load_run(root, run_id)
    ensure_required_gates_current(manifest, root, project_root)


def current_branch(project_root: Path) -> str | None:
    return run_command("git", "branch", "--show-current", cwd=project_root)


def specification_matches(
    project_root: Path, manifest: dict[str, Any]
) -> dict[str, Any]:
    specification = manifest["context"].get("specification")
    if not specification:
        raise EvidenceError("no specification has been recorded for this run")
    path = project_root / specification["path"]
    if not path.is_file() or sha256_file(path) != specification["sha256"]:
        raise EvidenceError(
            "the specification changed after it was frozen; return to intake"
        )
    return dict(specification)


def current_controls(project_root: Path, base_branch: str) -> CostControls:
    try:
        refs = trusted_base_refs(project_root, base_branch)
        return effective_cost_controls(project_root, refs)
    except (TrustedBaseError, WorkflowConfigError, RiskError) as error:
        raise EvidenceError(f"the cost controls cannot be read: {error}") from error


def current_tier(root: Path, project_root: Path, base_branch: str) -> str:
    try:
        visibility = load_config(root).repository_visibility
        assessment, _ = compute_tier(project_root, base_branch, visibility)
    except (ConfigError, RiskError) as error:
        raise EvidenceError(f"the risk tier cannot be computed: {error}") from error
    return assessment.tier


def active_hours(manifest: dict[str, Any]) -> float:
    """Wall-clock hours since the run started, excluding waiting-usage time."""

    def moment(value: str) -> datetime:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))

    now = datetime.now(UTC)
    total = (now - moment(manifest["started_at"])).total_seconds()
    paused_since: datetime | None = None
    for item in manifest["transitions"]:
        if item["to"] == WAITING_USAGE:
            paused_since = moment(item["recorded_at"])
        elif paused_since is not None:
            total -= (moment(item["recorded_at"]) - paused_since).total_seconds()
            paused_since = None
    if paused_since is not None:
        total -= (now - paused_since).total_seconds()
    return total / 3600


def remediation_loops(manifest: dict[str, Any]) -> int:
    return sum(
        1
        for item in manifest["transitions"]
        if (item["from"], item["to"]) in FAILURE_EDGES and item["to"] == "building"
    )


def ensure_within_bounds(manifest: dict[str, Any], target: str) -> None:
    if target == "building" and remediation_loops(manifest) >= REMEDIATION_LOOPS:
        raise EvidenceError(
            f"the bound of {REMEDIATION_LOOPS} remediation loops is reached (A6); "
            "move the run to escalated"
        )
    if active_hours(manifest) > BUILD_HOURS:
        raise EvidenceError(
            f"the {BUILD_HOURS:g}-hour wall-clock bound is reached (A6); move the "
            "run to escalated"
        )


def ensure_clean_review(manifest: dict[str, Any], project_root: Path) -> None:
    """The latest review round is clean, by the strong reviewer, for this tree."""
    reviews = manifest.get("reviews", [])
    if not reviews or reviews[-1].get("verdict") != "clean":
        raise EvidenceError(
            "a clean review round by the strong reviewer is required; record it "
            "with `asf review record`"
        )
    state = repository_state(project_root)
    if (reviews[-1]["head"], reviews[-1]["working_tree_fingerprint"]) != (
        state["head"],
        state["working_tree_fingerprint"],
    ):
        raise EvidenceError("the clean review was for a different tree; review again")
    if reviews[-1].get("tier") == "high" and not any(
        item.get("kind") == "security"
        and item.get("verdict") == "clean"
        and item["head"] == state["head"]
        and item["working_tree_fingerprint"] == state["working_tree_fingerprint"]
        for item in reviews
    ):
        raise EvidenceError(
            "a high-tier change also needs a clean security review round (§7) for "
            "this tree: `asf review record ... --kind security`"
        )


def ensure_hardened(manifest: dict[str, Any], root: Path, project_root: Path) -> None:
    """The README test passed for this tree; high tier also gates mutations."""
    tests = manifest.get("readme_tests") or []
    state = repository_state(project_root)
    if (
        not tests
        or not tests[-1]["passed"]
        or (
            tests[-1]["head"],
            tests[-1]["working_tree_fingerprint"],
        )
        != (state["head"], state["working_tree_fingerprint"])
    ):
        raise EvidenceError(
            "a fresh agent must follow the README to a running product for this "
            "tree (A12): `asf readme record RUN ...`"
        )
    tier = current_tier(root, project_root, manifest["git"]["base_branch"])
    names = [gate["name"] for gate in quality_gate_definitions(root)]
    if tier == "high" and not any(name.startswith("mutation") for name in names):
        raise EvidenceError(
            "a high-tier change needs a mutation-testing gate: "
            '`asf gates add mutation "COMMAND"`'
        )


def ensure_holdouts_passed(manifest: dict[str, Any], project_root: Path) -> None:
    """When holdouts were sealed, the latest evaluation passed for this tree."""
    if not manifest.get("holdouts"):
        return
    evaluations = manifest.get("evaluations") or []
    state = repository_state(project_root)
    if not evaluations or not evaluations[-1]["passed"]:
        raise EvidenceError(
            "the holdout evaluation has not passed; run `asf holdout eval`"
        )
    if (evaluations[-1]["head"], evaluations[-1]["working_tree_fingerprint"]) != (
        state["head"],
        state["working_tree_fingerprint"],
    ):
        raise EvidenceError("the holdout evaluation was for a different tree")


def ensure_unsealed_tier_allows_landing(
    manifest: dict[str, Any], root: Path, project_root: Path
) -> None:
    """§6.2: an unsealed run lands only at the low tier."""
    if manifest.get("holdout") == "sealed":
        return
    tier = current_tier(root, project_root, manifest["git"]["base_branch"])
    if tier != "low":
        raise EvidenceError(
            f"this {tier}-tier change has unsealed holdouts; it needs sealed holdout "
            "evaluation on the Linux box, which is not implemented (step 3)"
        )


def review_record(
    root: Path,
    project_root: Path,
    run_id: str,
    reviewer: dict[str, str],
    findings_path: Path,
    implementer: str | None = None,
    kind: str = "general",
) -> dict[str, Any]:
    """Record one review round (§6.1 stage 4, §15.4) and take the edge it implies.

    A blocking round sends the run back to building; a round that reaches the
    cap without a clean verdict escalates. Only a round by the strong reviewer
    can declare the change clean.
    """
    try:
        findings = read_findings(findings_path)
    except ReviewError as error:
        raise EvidenceError(str(error)) from error
    for item in findings:
        reject_sensitive_text(item["title"], "finding title")
    base_branch = load_run(root, run_id)["git"]["base_branch"]
    controls = current_controls(project_root, base_branch)
    tier = current_tier(root, project_root, base_branch)
    strong = vars(controls.reviewers["strong"])
    snapshot = repository_state(project_root)
    entry: dict[str, Any] = {}

    def record(manifest: dict[str, Any]) -> None:
        state = require_open_run(manifest)
        if state.current_state != "reviewing":
            raise EvidenceError("a review can only be recorded while reviewing")
        # §15.4: review never starts on missing, stale or red gates.
        ensure_required_gates_current(manifest, root, project_root)
        builder = manifest.get("implementer") or manifest["context"].get("harness")
        builder = builder or implementer
        if not builder:
            raise EvidenceError("the implementer is unknown; pass --implementer")
        if implementer and family(implementer) != family(builder):
            raise EvidenceError(f"this run's implementer is {builder}")
        if family(reviewer["provider"]) == family(builder):
            raise EvidenceError(
                "builder is not judge (A2): the reviewer must come from a different "
                f"model family than the implementer ({builder})"
            )
        reviews = manifest.setdefault("reviews", [])
        cap = controls.rounds[tier]
        if len(reviews) >= cap:
            raise EvidenceError(f"the {tier}-tier cap of {cap} rounds is used up")
        outcome = verdict(findings, controls.blocking_severities, reviewer, strong)
        blocking = [
            i for i in findings if i["severity"] in controls.blocking_severities
        ]
        manifest["implementer"] = builder
        entry.update(
            {
                "round": len(reviews) + 1,
                "kind": kind,
                "tier": tier,
                "cap": cap,
                "reviewer": dict(reviewer),
                "verdict": outcome,
                "findings": blocking,
                "follow_ups": [i for i in findings if i not in blocking],
                "head": snapshot["head"],
                "working_tree_fingerprint": snapshot["working_tree_fingerprint"],
                "recorded_at": utc_now(),
            }
        )
        reviews.append(entry)

    if repository_state(project_root) != snapshot:
        raise EvidenceError("the repository changed while the review was checked")
    update_manifest(root, run_id, record, event_type="review.recorded")
    if entry["verdict"] != "clean" and entry["round"] >= entry["cap"]:
        transition_run(
            root,
            project_root,
            run_id,
            ESCALATED,
            f"review round cap {entry['cap']} reached without a clean strong round "
            "(A6)",
        )
    elif entry["verdict"] == "blocking" and (
        remediation_loops(load_run(root, run_id)) >= REMEDIATION_LOOPS
    ):
        transition_run(
            root,
            project_root,
            run_id,
            ESCALATED,
            f"remediation-loop bound {REMEDIATION_LOOPS} reached (A6)",
        )
    elif entry["verdict"] == "blocking":
        transition_run(
            root,
            project_root,
            run_id,
            "building",
            f"review round {entry['round']} found P0/P1 findings",
        )
    return entry


def checked_plan(project_root: Path, manifest: dict[str, Any]) -> dict[str, Any]:
    """The plan beside the frozen spec, which must pass `asf plan check`."""
    specification = specification_matches(project_root, manifest)
    spec_path = project_root / specification["path"]
    problems, summary = plan_issues(
        spec_path.read_text(encoding="utf-8"), spec_path.parent
    )
    if problems:
        raise EvidenceError(
            "the plan does not pass `asf plan check`: " + "; ".join(problems)
        )
    directory = spec_path.parent
    return {
        **summary,
        "plan_sha256": sha256_file(directory / PLAN_FILE),
        "tasks_sha256": sha256_file(directory / TASKS_FILE),
        "recorded_at": utc_now(),
    }


def human_decision_for_visit(
    manifest: dict[str, Any], kind: str, state: LifecycleState
) -> dict[str, Any] | None:
    for decision in reversed(manifest["human_decisions"]):
        if (
            decision.get("kind") == kind
            and decision.get("state") == state.current_state
            and decision.get("visit") == state.visit
        ):
            return dict(decision)
    return None


def enforce_transition(
    manifest: dict[str, Any],
    state: LifecycleState,
    target: str,
    reason: str | None,
    root: Path,
    project_root: Path,
) -> None:
    """Check the executed facts an edge requires. Raises when any is missing."""
    current = state.current_state
    resuming = current in SUSPENDED_STATES and target == state.resume_target
    if resuming:
        if current == WAITING_USAGE:
            exhausted = exhausted_providers(manifest, project_root)
            if exhausted:
                raise EvidenceError(
                    "usage is still at or over the pause threshold for "
                    f"{', '.join(exhausted)}; record usage after the window resets "
                    "with `asf usage record`"
                )
        if current == ESCALATED:
            ruling = human_decision_for_visit(manifest, "ruling", state)
            if ruling is None or ruling.get("decision") != "resume":
                raise EvidenceError(
                    "leaving escalated requires a human ruling; use `asf run resume`"
                )
    else:
        if target in (WAITING_USAGE, ESCALATED, ABANDONED) or (
            (current, target) in FAILURE_EDGES
        ):
            if not reason:
                raise EvidenceError(f"moving to {target} requires --reason")
        if target in PIPELINE_STATES and current not in ("intake", "awaiting-go"):
            ensure_within_bounds(manifest, target)
        blocked = NOT_IMPLEMENTED_EXITS.get((current, target))
        if blocked:
            raise EvidenceError(f"cannot leave {current} for {target}: {blocked}")
        if current == "intake" and target == "awaiting-go":
            specification = specification_matches(project_root, manifest)
            text = (project_root / specification["path"]).read_text(encoding="utf-8")
            problems = spec_issues(text)
            if problems:
                raise EvidenceError(
                    "the specification does not pass `asf spec lint`: "
                    + "; ".join(problems)
                )
        if current == "planning" and target == "sealing":
            manifest["plan"] = checked_plan(project_root, manifest)
        if current == "reviewing" and target == "evaluating":
            ensure_clean_review(manifest, project_root)
        if current == "evaluating" and target == "hardening":
            ensure_holdouts_passed(manifest, project_root)
            ensure_unsealed_tier_allows_landing(manifest, root, project_root)
        if current == "hardening" and target == "landing":
            # Harden scans are required gates (gitleaks, Semgrep, osv-scanner and,
            # at the high tier, mutation testing); the README test is recorded.
            ensure_unsealed_tier_allows_landing(manifest, root, project_root)
            ensure_hardened(manifest, root, project_root)
            ensure_required_gates_current(manifest, root, project_root)
            ensure_clean_review(manifest, project_root)
        if current == "landing" and target == "landed":
            attested = manifest.get("attestation") or {}
            if attested.get("head") != git_head(project_root):
                raise EvidenceError("a run lands only through `asf land`")
        if current == "learning" and target == "closed" and "lessons" not in manifest:
            raise EvidenceError(
                "record the retrospective first: `asf retro record RUN --lessons FILE` "
                "or `--none REASON`"
            )
        if current == "sealing" and target == "building":
            # §6.2: interactive runs on the Mac cannot seal holdouts; they are
            # tagged unsealed and land only at the low tier.
            sandboxed = (manifest.get("execution") or {}).get("sandbox") is True
            sealed = bool(manifest.get("holdouts")) and sandboxed
            manifest["holdout"] = "sealed" if sealed else "unsealed"
        if current == "awaiting-go" and target == "planning":
            specification = specification_matches(project_root, manifest)
            go = human_decision_for_visit(manifest, "go", state)
            if go is None or go.get("decision") != "approved":
                raise EvidenceError(
                    "planning requires a human go for this specification; the human "
                    "runs `asf decision go`"
                )
            if go.get("specification_sha256") != specification["sha256"]:
                raise EvidenceError(
                    "the human go was given for a different specification"
                )
        if current == "building" and target == "reviewing":
            branch = current_branch(project_root)
            if (
                not branch
                or branch == manifest["git"].get("base_branch")
                or branch != manifest["git"].get("feature_branch")
            ):
                raise EvidenceError(
                    "reviewing requires the feature branch the run is building on"
                )
            ensure_evidence_local(project_root)
            ensure_required_gates_current(manifest, root, project_root)
            ensure_within_size_budget(project_root, manifest["git"]["base_branch"])
    if target == "building":
        branch = current_branch(project_root)
        if not branch or branch == manifest["git"].get("base_branch"):
            raise EvidenceError("building requires a feature branch")
        recorded = manifest["git"].get("feature_branch")
        if recorded and branch != recorded:
            raise EvidenceError(
                f"this run builds on {recorded!r}; switch back to it to continue"
            )


def apply_transition_record(
    manifest: dict[str, Any],
    state: LifecycleState,
    next_state: LifecycleState,
    reason: str | None,
    evidence: list[str],
    root: Path,
    project_root: Path,
    head: str | None,
) -> None:
    target = next_state.current_state
    now = utc_now()
    manifest["lifecycle"] = next_state.as_dict()
    manifest["transitions"].append(
        {
            "from": state.current_state,
            "to": target,
            "reason": reason,
            "evidence": evidence,
            "head": head,
            "recorded_at": now,
        }
    )
    if target == "building" and not manifest["git"].get("feature_branch"):
        # The first entry into building fixes the run's feature branch.
        manifest["git"]["feature_branch"] = current_branch(project_root)
    if target in TERMINAL_STATES:
        manifest["ended_at"] = now
    if target == "learning":
        manifest["retrospective"] = {
            "status": "pending",
            "required_action": "invoke retrospect-it",
            "recorded_at": now,
        }
    if state.current_state == "learning" and target == "closed":
        lesson_ids = candidate_lessons_for_run(root, manifest["run_id"])
        manifest["retrospective"] = {
            "status": "complete",
            "required_action": None,
            "candidate_lessons_proposed": bool(lesson_ids),
            "candidate_lesson_count": len(lesson_ids),
            "candidate_lessons": lesson_ids,
            "recorded_at": now,
        }


def transition_run(
    root: Path,
    project_root: Path,
    run_id: str,
    target: str,
    reason: str | None = None,
    evidence: Sequence[str] = (),
    decision: dict[str, Any] | None = None,
    expected: tuple[str, int] | None = None,
    resume: bool = False,
) -> dict[str, Any]:
    reject_sensitive_text(reason, "reason")
    references = list(evidence)

    def transition(manifest: dict[str, Any]) -> None:
        ensure_evidence_refs(manifest, references)
        state = manifest_lifecycle(manifest)
        if expected is not None and expected != (state.current_state, state.visit):
            raise EvidenceError("run state changed concurrently; nothing recorded")
        if (target == state.resume_target) != resume:
            raise EvidenceError(
                "use `asf run resume` to return to the prior state"
                if not resume
                else "the run cannot resume to that state"
            )
        # Only edges whose guard inspects the working tree need a full,
        # tree-bound snapshot; operational edges record the HEAD they saw.
        tree_bound = (state.current_state, target) == ("building", "reviewing")
        snapshot = (
            repository_state(project_root)
            if tree_bound
            else {"head": git_head(project_root)}
        )
        try:
            next_state = advance_lifecycle(state, target)
        except LifecycleError as error:
            raise EvidenceError(str(error)) from error
        if decision is not None:
            if (decision["state"], decision["visit"]) != (
                state.current_state,
                state.visit,
            ):
                raise EvidenceError("run state changed while awaiting confirmation")
            if decision.get("kind") == "ruling" and "rulings" not in manifest:
                # A legacy run's first cited ruling starts its citation boundary.
                manifest["rulings"] = []
                manifest["citations_from_decision"] = len(manifest["human_decisions"])
            manifest["human_decisions"].append(decision)
        enforce_transition(manifest, state, target, reason, root, project_root)
        if tree_bound and repository_state(project_root) != snapshot:
            raise EvidenceError(
                "the repository changed while the transition was checked"
            )
        apply_transition_record(
            manifest,
            state,
            next_state,
            reason,
            references,
            root,
            project_root,
            snapshot["head"],
        )

    updated = update_manifest(
        root, run_id, transition, event_type="lifecycle.transitioned"
    )
    return dict(updated["lifecycle"])


def resume_run(
    root: Path,
    project_root: Path,
    run_id: str,
    reason: str | None,
    article: str | None = None,
) -> dict[str, Any]:
    manifest = load_run(root, run_id)
    state = manifest_lifecycle(manifest)
    target = state.resume_target
    if target is None:
        raise EvidenceError(f"run is {state.current_state}; only suspended runs resume")
    decision: dict[str, Any] | None = None
    if state.current_state == ESCALATED:
        reject_sensitive_text(reason, "reason")
        article, article_sha256 = cited_article(
            root, project_root, manifest["git"]["base_branch"], article
        )
        # The transition that started this escalation visit, even if the run
        # has since been suspended for usage and resumed back to escalated.
        escalation = manifest["transitions"][state.visit - 1].get("reason")
        try:
            provenance = confirm_human(
                f"Human ruling for run {run_id}: resume from escalated to {target}.\n"
                f"Escalation reason: {escalation}\n"
                f"Cited article: {article_heading(project_root, article)}"
            )
        except HumanConfirmationError as error:
            raise EvidenceError(str(error)) from error
        decision = {
            "kind": "ruling",
            "decision": "resume",
            "state": state.current_state,
            "visit": state.visit,
            "resume_to": target,
            "reason": reason,
            "article": article,
            "article_sha256": article_sha256,
            "recorded_at": utc_now(),
            **provenance,
        }
    return transition_run(
        root,
        project_root,
        run_id,
        target,
        reason,
        decision=decision,
        expected=(state.current_state, state.visit),
        resume=True,
    )


def ruling_record(
    root: Path,
    project_root: Path,
    run_id: str,
    article: str | None,
    summary: str,
    evidence: Sequence[str] = (),
) -> None:
    """Log an agent ruling (P4). It must cite an existing constitution article."""
    base_branch = load_run(root, run_id)["git"]["base_branch"]
    article, article_sha256 = cited_article(root, project_root, base_branch, article)
    if not summary.strip():
        raise EvidenceError("a ruling requires a summary")
    reject_sensitive_text(summary, "ruling summary")
    references = list(evidence)

    def record(manifest: dict[str, Any]) -> None:
        state = require_open_run(manifest)
        ensure_evidence_refs(manifest, references)
        if "rulings" not in manifest:  # a run created before rulings cited articles
            manifest["rulings"] = []
            manifest["citations_from_decision"] = len(manifest["human_decisions"])
        manifest["rulings"].append(
            {
                "actor": "agent",
                "article": article,
                "article_sha256": article_sha256,
                "summary": summary,
                "state": state.current_state,
                "evidence": references,
                "recorded_at": utc_now(),
            }
        )

    update_manifest(root, run_id, record, event_type="ruling.recorded")


def spec_record(root: Path, project_root: Path, run_id: str, path_value: str) -> str:
    source = Path(path_value)
    source = (source if source.is_absolute() else project_root / source).resolve()
    try:
        relative = source.relative_to(project_root).as_posix()
    except ValueError as error:
        raise EvidenceError("the specification must be inside the project") from error
    if relative.startswith(".adlc/evidence/") or not source.is_file():
        raise EvidenceError("the specification must be a regular project file")
    safe_attachment(source, source.name)
    digest = sha256_file(source)

    def record(manifest: dict[str, Any]) -> None:
        state = manifest_lifecycle(manifest)
        if state.current_state != "intake":
            raise EvidenceError("the specification can only be recorded during intake")
        manifest["context"]["specification"] = {
            "path": relative,
            "sha256": digest,
            "recorded_at": utc_now(),
        }

    update_manifest(root, run_id, record, event_type="specification.recorded")
    return digest


def decision_go(root: Path, project_root: Path, run_id: str) -> None:
    manifest = load_run(root, run_id)
    state = manifest_lifecycle(manifest)
    if state.current_state != "awaiting-go":
        raise EvidenceError("a go decision can only be given in awaiting-go")
    specification = specification_matches(project_root, manifest)
    try:
        provenance = confirm_human(
            f"Human go for run {run_id}.\n"
            f"Specification: {specification['path']}\n"
            f"sha256: {specification['sha256']}"
        )
    except HumanConfirmationError as error:
        raise EvidenceError(str(error)) from error

    def record(current: dict[str, Any]) -> None:
        now_state = manifest_lifecycle(current)
        if (now_state.current_state, now_state.visit) != (
            state.current_state,
            state.visit,
        ) or specification_matches(project_root, current) != specification:
            raise EvidenceError("run state changed while awaiting confirmation")
        current["human_decisions"].append(
            {
                "kind": "go",
                "decision": "approved",
                "state": state.current_state,
                "visit": state.visit,
                "specification_path": specification["path"],
                "specification_sha256": specification["sha256"],
                "recorded_at": utc_now(),
                **provenance,
            }
        )

    update_manifest(root, run_id, record, event_type="human-decision.recorded")


def record_risk_assessment(
    root: Path,
    project_root: Path,
    run_id: str,
    assessment: dict[str, Any],
    state: dict[str, Any],
) -> None:
    """Record a tier computed for ``state``; refuse if the repository moved."""
    if repository_state(project_root) != state:
        raise EvidenceError("the repository changed while the tier was computed")

    def record(manifest: dict[str, Any]) -> None:
        require_open_run(manifest)
        manifest["risk_assessments"].append(
            {
                **assessment,
                "source": "asf-computed",
                "head": state["head"],
                "working_tree_fingerprint": state["working_tree_fingerprint"],
                "recorded_at": utc_now(),
            }
        )

    update_manifest(root, run_id, record, event_type="risk.assessed")


def show_command(args: argparse.Namespace) -> None:
    root = Path(args.root).resolve()
    manifest = load_run(root, args.run_id)  # verified under the manifest lock
    print(json.dumps(manifest["lifecycle"], indent=2, sort_keys=True))


def validate_command(args: argparse.Namespace) -> None:
    root = Path(args.root).resolve()
    load_run(root, args.run_id)  # verified under the manifest lock
    print(f"valid run: {args.run_id}")


def unverified_command(args: argparse.Namespace) -> None:
    root = Path(args.root).resolve()
    reject_sensitive_text(args.criterion, "criterion")
    reject_sensitive_text(args.reason, "reason")

    def record(manifest: dict[str, Any]) -> None:
        manifest["verification"]["unverified_acceptance_criteria"].append(
            {"criterion": args.criterion, "reason": args.reason}
        )

    update_manifest(root, args.run_id, record, event_type="verification.unverified")


def failure_command(args: argparse.Namespace) -> None:
    root = Path(args.root).resolve()
    reject_sensitive_text(args.summary, "failure summary")
    reject_sensitive_text(args.intervention, "intervention")

    def record(manifest: dict[str, Any]) -> None:
        ensure_evidence_refs(manifest, args.evidence)
        manifest["failures_and_interventions"].append(
            {
                "summary": args.summary,
                "intervention": args.intervention,
                "retry": args.retry,
                "deviation": args.deviation,
                "evidence": args.evidence,
                "recorded_at": utc_now(),
            }
        )

    update_manifest(root, args.run_id, record, event_type="failure.recorded")


def candidate_lessons_for_run(root: Path, run_id: str) -> list[str]:
    lessons_root = root / "evidence" / "lessons"
    if not lessons_root.is_dir():
        return []
    lesson_ids: list[str] = []
    for candidate_path in sorted(lessons_root.glob("*/candidate.json")):
        candidate = load_json(candidate_path)
        support = require_list(
            candidate.get("supporting_evidence"), "candidate.supporting_evidence"
        )
        if any(
            isinstance(item, dict) and item.get("run_id") == run_id for item in support
        ):
            lesson_id = candidate.get("lesson_id")
            if isinstance(lesson_id, str):
                lesson_ids.append(lesson_id)
    return lesson_ids


def supporting_evidence(root: Path, references: list[str]) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for reference in references:
        if ":" not in reference:
            raise EvidenceError("support must use RUN_ID:RELATIVE_PATH")
        run_id, relative = reference.split(":", 1)
        manifest = load_run(root, run_id)  # verified under the manifest lock
        matching = [
            artifact
            for artifact in manifest["artifacts"]
            if artifact["type"] == "file" and artifact.get("path") == relative
        ]
        if not matching:
            raise EvidenceError(f"supporting evidence is not registered: {reference}")
        artifact = matching[0]
        results.append(
            {
                "run_id": run_id,
                "path": relative,
                "sha256": artifact["sha256"],
            }
        )
    return results


def lesson_create_command(args: argparse.Namespace) -> None:
    root = Path(args.root).resolve()
    validate_identifier(args.lesson_id, "lesson ID")
    reject_sensitive_text(args.observation, "lesson observation")
    reject_sensitive_text(args.why, "lesson rationale")
    for reference in args.support:
        run_id = reference.split(":", 1)[0]
        state = manifest_lifecycle(load_run(root, run_id))
        if state.current_state not in LESSON_SOURCE_STATES:
            raise EvidenceError(
                "candidate lessons require evidence from runs in learning, closed "
                "or abandoned"
            )
    candidate = {
        "schema_version": SCHEMA_VERSION,
        "lesson_id": args.lesson_id,
        "created_at": utc_now(),
        "observation": args.observation,
        "supporting_evidence": supporting_evidence(root, args.support),
        "why_it_matters": args.why,
        "proposed_target": args.target,
        "status": "proposed",
        "automatically_applied": False,
    }
    destination = root / "evidence" / "lessons" / args.lesson_id / "candidate.json"
    write_json_new(destination, candidate, readonly=True)
    (destination.parent / "status").mkdir()
    print(args.lesson_id)


def lesson_status_command(args: argparse.Namespace) -> None:
    root = Path(args.root).resolve()
    validate_identifier(args.lesson_id, "lesson ID")
    reject_sensitive_text(args.reason, "lesson decision reason")
    candidate_path = root / "evidence" / "lessons" / args.lesson_id / "candidate.json"
    candidate = load_json(candidate_path)
    if candidate.get("status") != "proposed":
        raise EvidenceError("candidate lesson is malformed")
    support = supporting_evidence(root, [args.decision_evidence])[0]
    try:
        provenance = confirm_human(
            f"Human decision: mark lesson {args.lesson_id} as {args.status}.\n"
            f"Reason: {args.reason}"
        )
    except HumanConfirmationError as error:
        raise EvidenceError(str(error)) from error
    status_directory = candidate_path.parent / "status"
    sequence = len(list(status_directory.glob("*.json"))) + 1
    record = {
        "schema_version": SCHEMA_VERSION,
        "lesson_id": args.lesson_id,
        "status": args.status,
        "reason": args.reason,
        "human_decision_evidence": support,
        "recorded_at": utc_now(),
        "automatically_applied": False,
        **provenance,
    }
    write_json_new(
        status_directory / f"{sequence:04d}-{args.status}.json",
        record,
        readonly=True,
    )


def main(argv: Sequence[str] | None = None) -> int:
    del argv
    print(
        "error: evidence.py is a library; run state is written only by `asf` "
        "(see `asf --help`)",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
