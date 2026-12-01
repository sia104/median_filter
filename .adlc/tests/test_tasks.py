"""Task sub-states for DAG builds, kill-and-resume (AC4) and run bounds (§7)."""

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
    write_plan,
)

import evidence  # noqa: E402

TASKS = [
    {"id": "T1", "reqs": ["REQ-1"], "owned_files": ["src/a"], "done": "a"},
    {"id": "T2", "reqs": ["REQ-1"], "owned_files": ["src/b"], "done": "b"},
    {
        "id": "T3",
        "reqs": ["REQ-1"],
        "owned_files": ["src/a/more.py"],
        "depends_on": ["T1"],
        "done": "c",
    },
]


def task(repo: Path, run_id: str, *args: str) -> object:
    return json.loads(asf(repo, "task", *args[:1], run_id, *args[1:]).stdout)


def test_tasks_follow_the_dag_and_resume_without_duplicate_work(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    run_id = create_run(repo, tmp_path)
    advance_to_planning(repo, run_id)
    write_plan(repo, TASKS)
    asf(repo, "run", "transition", run_id, "sealing")
    command("git", "switch", "-c", "feature/dag", cwd=repo)
    asf(repo, "run", "transition", run_id, "building")

    assert task(repo, run_id, "next") == ["T1", "T2"]
    task(repo, run_id, "claim", "T1", "--worker", "w1")
    task(repo, run_id, "claim", "T2", "--worker", "w2")
    assert task(repo, run_id, "next") == []
    task(repo, run_id, "start", "T1")
    task(repo, run_id, "done", "T1")
    assert task(repo, run_id, "next") == ["T3"]
    failed = task(repo, run_id, "fail", "T2", "--reason", "tests red")
    assert isinstance(failed, dict) and failed["state"] == "retry-queued"
    assert task(repo, run_id, "next") == ["T3"]  # T2 waits for its backoff

    # Kill the orchestrator while T3 runs; resume from the ledger.
    task(repo, run_id, "claim", "T3", "--worker", "w3")
    task(repo, run_id, "start", "T3")
    assert task(repo, run_id, "recover", "--stale-minutes", "0") == ["T3"]
    states = task(repo, run_id, "list")
    assert isinstance(states, dict)
    assert states["T1"]["state"] == "done"
    assert states["T3"]["state"] == "retry-queued"
    again = asf(repo, "task", "claim", run_id, "T1", "--worker", "w9", check=False)
    assert "is done" in again.stderr


def test_bounds_count_remediation_loops_and_active_hours() -> None:
    manifest = {
        "started_at": "2026-01-01T00:00:00Z",
        "transitions": [
            {
                "from": "reviewing",
                "to": "building",
                "recorded_at": "2026-01-01T01:00:00Z",
            },
            {
                "from": "building",
                "to": "waiting-usage",
                "recorded_at": "2026-01-01T01:00:00Z",
            },
            {
                "from": "waiting-usage",
                "to": "building",
                "recorded_at": "2026-01-01T05:00:00Z",
            },
        ],
    }
    assert evidence.remediation_loops(manifest) == 1
    with pytest.raises(evidence.EvidenceError, match="wall-clock bound"):
        evidence.ensure_within_bounds(manifest, "reviewing")
    looped = {
        **manifest,
        "started_at": evidence.utc_now(),
        "transitions": [
            {"from": "reviewing", "to": "building", "recorded_at": evidence.utc_now()}
        ]
        * evidence.REMEDIATION_LOOPS,
    }
    with pytest.raises(evidence.EvidenceError, match="remediation loops"):
        evidence.ensure_within_bounds(looped, "building")
    evidence.ensure_within_bounds(looped, "reviewing")
