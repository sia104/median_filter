"""Holdout scenarios: seal and evaluate (specification §6.1 stages 2 and 5, §15.5).

The test author writes public acceptance tests (committed under ``tests/``) and
holdout scenarios (outside the project). ``seal`` checks that every requirement
has at least one public test and one scenario, that the public tests fail
against the skeleton (the red check), and moves the scenarios into the sealed
store ``~/.asf/store/<project>/<run>/``, which builder sandboxes never mount.
``evaluate`` runs every scenario against the built product through its real
interface, three times, and records the result against the exact tree.

Scenario kinds (JSON):

* ``cli``: ``command`` (argv line; ``{dir}`` is a scratch directory holding
  ``files``), optional ``stdin``, and ``expect`` with ``exit``, ``stdout``,
  ``stdout_contains`` or ``stderr_contains``.
* ``http``: ``start`` (argv line; ``{port}`` is a free port) and ``requests``,
  each ``{method, path, body?, expect: {status, body_contains?, json?}}``.
* ``metric`` (§15.5): ``command`` that prints a score as its last number,
  ``{dataset}`` is the scenario's dataset in the store, and ``threshold``. The
  command runs with ``PYTHONHASHSEED`` and ``ASF_SEED`` fixed to ``seed``.

Without a sandbox (the Mac) a run stays ``holdout: unsealed`` even when its
scenarios are sealed, because the builder could have read them (§6.2).
"""

from __future__ import annotations

import http.client
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

import evidence
from evidence import EvidenceError

KINDS = ("cli", "http", "metric")
RUNS = 3
SATISFACTION = 0.95
TIMEOUT = 60
REQUIREMENT_ID = re.compile(r"\bREQ-\d+\b")
NUMBER = re.compile(r"-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?")


def store_root() -> Path:
    return Path(os.environ.get("ASF_STORE", Path.home() / ".asf" / "store"))


def sealed_path(manifest: dict[str, Any]) -> Path:
    return store_root() / str(manifest["project"]["name"]) / str(manifest["run_id"])


def validate(scenarios: object, requirements: list[str]) -> list[dict[str, Any]]:
    if not isinstance(scenarios, list) or not scenarios:
        raise EvidenceError("holdouts must be a non-empty JSON list of scenarios")
    seen: set[str] = set()
    for index, item in enumerate(scenarios):
        if not isinstance(item, dict) or item.get("kind") not in KINDS:
            raise EvidenceError(f"scenario {index} needs a kind: {', '.join(KINDS)}")
        identifier = item.get("id")
        if not isinstance(identifier, str) or not identifier or identifier in seen:
            raise EvidenceError(f"scenario {index} needs a unique id")
        seen.add(identifier)
        reqs = item.get("reqs")
        if not isinstance(reqs, list) or not set(reqs) <= set(requirements) or not reqs:
            raise EvidenceError(f"scenario {identifier} must name known REQ-IDs")
        needed = {"cli": "command", "http": "start", "metric": "command"}[item["kind"]]
        if not isinstance(item.get(needed), str):
            raise EvidenceError(f"scenario {identifier} needs {needed}")
    covered = {req for item in scenarios for req in item["reqs"]}
    missing = [req for req in requirements if req not in covered]
    if missing:
        raise EvidenceError(f"no holdout scenario covers: {', '.join(missing)}")
    return list(scenarios)


def public_test_coverage(project_root: Path, requirements: list[str]) -> list[str]:
    """REQ-IDs that no file under ``tests/`` mentions."""
    mentioned: set[str] = set()
    tests = project_root / "tests"
    for path in tests.rglob("*") if tests.is_dir() else []:
        if path.is_file() and not path.is_symlink():
            try:
                mentioned |= set(REQUIREMENT_ID.findall(path.read_text("utf-8")))
            except UnicodeDecodeError:
                continue
    return [req for req in requirements if req not in mentioned]


def seal(root: Path, project_root: Path, run_id: str, source: Path) -> int:
    manifest = evidence.load_run(root, run_id)
    if evidence.manifest_lifecycle(manifest).current_state != "sealing":
        raise EvidenceError("holdouts are sealed in the sealing state")
    if source.resolve().is_relative_to(project_root.resolve()):
        raise EvidenceError(
            "keep holdouts outside the project; builders must not see them"
        )
    requirements = (manifest.get("plan") or {}).get("requirements") or []
    try:
        scenarios = validate(json.loads(source.read_text("utf-8")), requirements)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise EvidenceError(f"cannot read the holdouts: {error}") from error
    untested = public_test_coverage(project_root, requirements)
    if untested:
        raise EvidenceError(f"no public test under tests/ names: {', '.join(untested)}")
    baseline = json.loads((root / "quality-gates.json").read_text("utf-8"))
    verify = [
        g
        for g in baseline["required_gates"]
        if g["command"] in baseline.get("required_commands", [])
    ]
    red = [_run(gate["command"], project_root, {}).returncode != 0 for gate in verify]
    if not any(red):
        raise EvidenceError(
            "red check failed: the public tests must fail against the skeleton"
        )
    destination = sealed_path(manifest)
    destination.mkdir(parents=True, exist_ok=True)
    body = json.dumps(scenarios, indent=2, sort_keys=True).encode("utf-8")
    (destination / "holdouts.json").write_bytes(body)
    datasets = source.parent / "datasets"
    if datasets.is_dir():
        shutil.copytree(datasets, destination / "datasets", dirs_exist_ok=True)

    def record(current: dict[str, Any]) -> None:
        current["holdouts"] = {
            "count": len(scenarios),
            "sha256": evidence.sha256_bytes(body),
            "requirements": requirements,
            "red_check": "public tests failed against the skeleton",
            "recorded_at": evidence.utc_now(),
        }

    evidence.update_manifest(root, run_id, record, event_type="holdouts.sealed")
    return len(scenarios)


def _run(
    command: str,
    cwd: Path,
    substitutions: dict[str, str],
    *,
    stdin: str = "",
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    parts = shlex.split(command)
    argv = [part.format(**substitutions) for part in parts] if substitutions else parts
    env = {**evidence.gate_environment(), **(extra_env or {})}
    try:
        return subprocess.run(
            argv,
            cwd=cwd,
            input=stdin,
            capture_output=True,
            text=True,
            timeout=TIMEOUT,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return subprocess.CompletedProcess(argv, 127, "", str(error))


def _cli(item: dict[str, Any], project_root: Path) -> list[str]:
    expect = item.get("expect", {})
    with tempfile.TemporaryDirectory(prefix="asf-holdout-") as scratch:
        for name, content in (item.get("files") or {}).items():
            path = Path(scratch) / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        result = _run(
            item["command"], project_root, {"dir": scratch}, stdin=item.get("stdin", "")
        )
    problems = []
    if "exit" in expect and result.returncode != expect["exit"]:
        problems.append(f"exit {result.returncode}, expected {expect['exit']}")
    if "stdout" in expect and result.stdout != expect["stdout"]:
        problems.append(f"stdout {result.stdout!r}, expected {expect['stdout']!r}")
    for stream in ("stdout", "stderr"):
        wanted = expect.get(f"{stream}_contains")
        if wanted is not None and wanted not in getattr(result, stream):
            problems.append(f"{stream} lacks {wanted!r}")
    return problems


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _http(item: dict[str, Any], project_root: Path) -> list[str]:
    port = _free_port()
    argv = [part.format(port=port) for part in shlex.split(item["start"])]
    server = subprocess.Popen(
        argv,
        cwd=project_root,
        env=evidence.gate_environment(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                break
            except OSError:
                time.sleep(0.2)
        else:
            return [f"the server did not listen on port {port} within 20 s"]
        problems = []
        for step in item.get("requests", []):
            problems += _request(step, port)
        return problems
    finally:
        server.terminate()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()


def _request(step: dict[str, Any], port: int) -> list[str]:
    body = step.get("body")
    data = json.dumps(body).encode() if body is not None else None
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=TIMEOUT)
    try:
        connection.request(
            step.get("method", "GET"),
            step["path"],
            body=data,
            headers={"Content-Type": "application/json"} if data else {},
        )
        response = connection.getresponse()
        status, text = response.status, response.read().decode("utf-8", "replace")
    except OSError as error:
        return [f"{step['path']}: {error}"]
    finally:
        connection.close()
    expect = step.get("expect", {})
    problems = []
    if "status" in expect and status != expect["status"]:
        problems.append(f"{step['path']}: status {status}, expected {expect['status']}")
    if "body_contains" in expect and expect["body_contains"] not in text:
        problems.append(f"{step['path']}: body lacks {expect['body_contains']!r}")
    if "json" in expect:
        try:
            if json.loads(text) != expect["json"]:
                problems.append(f"{step['path']}: JSON differs")
        except json.JSONDecodeError:
            problems.append(f"{step['path']}: body is not JSON")
    return problems


def _metric(item: dict[str, Any], project_root: Path, store: Path) -> list[str]:
    seed = str(item.get("seed", 0))
    dataset = str(store / "datasets" / item.get("dataset", ""))
    result = _run(
        item["command"],
        project_root,
        {"dataset": dataset},
        extra_env={"PYTHONHASHSEED": seed, "ASF_SEED": seed},
    )
    numbers = NUMBER.findall(result.stdout)
    if result.returncode != 0 or not numbers:
        return [f"scoring exited {result.returncode} without a score"]
    score = float(numbers[-1])
    if score < float(item["threshold"]):
        return [f"score {score} below the threshold {item['threshold']}"]
    return []


def evaluate(root: Path, project_root: Path, run_id: str) -> dict[str, Any]:
    manifest = evidence.load_run(root, run_id)
    if evidence.manifest_lifecycle(manifest).current_state != "evaluating":
        raise EvidenceError("holdouts are evaluated in the evaluating state")
    sealed = manifest.get("holdouts")
    store = sealed_path(manifest)
    try:
        body = (store / "holdouts.json").read_bytes()
    except OSError as error:
        raise EvidenceError(f"the sealed holdouts are missing: {error}") from error
    if not sealed or evidence.sha256_bytes(body) != sealed["sha256"]:
        raise EvidenceError("the sealed holdouts were changed or never sealed")
    state = evidence.repository_state(project_root)
    scenarios = json.loads(body)
    results = []
    for item in scenarios:
        failures: list[str] = []
        passed = 0
        for _ in range(RUNS):
            problems = (
                _cli(item, project_root)
                if item["kind"] == "cli"
                else _http(item, project_root)
                if item["kind"] == "http"
                else _metric(item, project_root, store)
            )
            passed += not problems
            failures += problems
        results.append(
            {
                "id": item["id"],
                "reqs": item["reqs"],
                "satisfaction": passed / RUNS,
                "failures": sorted(set(failures)),
            }
        )
    outcome = {
        "passed": all(r["satisfaction"] >= SATISFACTION for r in results),
        "scenarios": results,
        "head": state["head"],
        "working_tree_fingerprint": state["working_tree_fingerprint"],
        "recorded_at": evidence.utc_now(),
    }
    if evidence.repository_state(project_root) != state:
        raise EvidenceError("the repository changed during evaluation")

    def record(current: dict[str, Any]) -> None:
        current.setdefault("evaluations", []).append(outcome)

    evidence.update_manifest(root, run_id, record, event_type="holdouts.evaluated")
    return outcome
