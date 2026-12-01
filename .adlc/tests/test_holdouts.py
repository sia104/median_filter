"""Holdout sealing and evaluation (§6.1 stages 2 and 5, §15.5)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT / ".adlc"))

from test_adlc import (  # noqa: E402
    advance_to_planning,
    asf,
    command,
    create_run,
    make_repository,
    manifest,
    write_plan,
)
from test_review import STRONG, findings, review  # noqa: E402

from evidence import EvidenceError  # noqa: E402
from holdouts import validate  # noqa: E402

SCENARIOS = [
    {
        "id": "H1",
        "reqs": ["REQ-1"],
        "kind": "cli",
        "command": "cat hello.txt",
        "expect": {"exit": 0, "stdout": "hello\n"},
    },
    {
        "id": "H2",
        "reqs": ["REQ-1"],
        "kind": "metric",
        "command": "python3 -c print(0.9)",
        "threshold": 0.8,
    },
    {
        "id": "H3",
        "reqs": ["REQ-1"],
        "kind": "http",
        "start": "python3 -m http.server {port} --bind 127.0.0.1",
        "requests": [
            {"path": "/hello.txt", "expect": {"status": 200, "body_contains": "hello"}},
            {"path": "/missing", "expect": {"status": 404}},
        ],
    },
]


def test_scenarios_must_cover_every_requirement() -> None:
    with pytest.raises(EvidenceError, match="no holdout scenario covers: REQ-2"):
        validate(SCENARIOS, ["REQ-1", "REQ-2"])
    with pytest.raises(EvidenceError, match="unique id"):
        validate([SCENARIOS[0], SCENARIOS[0]], ["REQ-1"])


def test_sealed_holdouts_gate_evaluation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ASF_STORE", str(tmp_path / "store"))
    repo = make_repository(tmp_path)
    asf(repo, "gates", "add", "hello-exists", "test -f hello.txt")
    command("git", "commit", "-qam", "verify gate", cwd=repo)
    command("git", "push", "-q", "origin", "master", cwd=repo)
    run_id = create_run(repo, tmp_path)
    advance_to_planning(repo, run_id)
    write_plan(repo)
    asf(repo, "run", "transition", run_id, "sealing")

    holdouts = tmp_path / "holdouts.json"
    holdouts.write_text(json.dumps(SCENARIOS), encoding="utf-8")
    inside = repo / "holdouts.json"
    inside.write_text(json.dumps(SCENARIOS), encoding="utf-8")
    leaked = asf(
        repo, "holdout", "seal", run_id, "--scenarios", str(inside), check=False
    )
    assert "outside the project" in leaked.stderr
    inside.unlink()
    untested = asf(
        repo, "holdout", "seal", run_id, "--scenarios", str(holdouts), check=False
    )
    assert "no public test under tests/ names: REQ-1" in untested.stderr
    (repo / "tests").mkdir()
    (repo / "tests" / "test_hello.py").write_text("# REQ-1: hello.txt\n", "utf-8")
    asf(repo, "holdout", "seal", run_id, "--scenarios", str(holdouts))
    assert manifest(repo, run_id)["holdouts"]["count"] == 3

    command("git", "switch", "-c", "feature/hello", cwd=repo)
    asf(repo, "run", "transition", run_id, "building")
    assert manifest(repo, run_id)["holdout"] == "unsealed"  # no sandbox on this host
    (repo / "hello.txt").write_text("hello\n", encoding="utf-8")
    command("git", "add", ".", cwd=repo)
    command("git", "commit", "-qm", "hello", cwd=repo)
    asf(repo, "gate", "run", run_id)
    asf(repo, "run", "transition", run_id, "reviewing")
    review(repo, run_id, STRONG, findings(tmp_path), "--implementer", "claude")
    asf(repo, "run", "transition", run_id, "evaluating")
    early = asf(repo, "run", "transition", run_id, "hardening", check=False)
    assert "holdout evaluation has not passed" in early.stderr

    outcome = json.loads(asf(repo, "holdout", "eval", run_id).stdout)
    assert outcome["passed"]
    assert [item["satisfaction"] for item in outcome["scenarios"]] == [1.0] * 3
    asf(repo, "run", "transition", run_id, "hardening")
