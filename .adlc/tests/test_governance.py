"""Workflow jobs for branch protection, and recurring lessons (§15.6)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT / ".adlc"))

import governance  # noqa: E402


def test_protection_requires_every_workflow_job() -> None:
    assert governance.workflow_jobs(PROJECT_ROOT) == [
        "adlc-quality",
        "quality",
        "sandbox",
    ]


def test_a_lesson_recurring_in_three_runs_becomes_a_proposal(tmp_path: Path) -> None:
    root = tmp_path / ".adlc"
    (root / "evidence").mkdir(parents=True)
    lesson = {
        "failure": "empty input crashed",
        "root_cause": "no test for empty input",
        "fix": "added the test",
    }
    lines = [
        {**lesson, "run_id": f"r{n}", "suggestion": {"kind": "test", "text": text}}
        for n, text in enumerate(
            ["Test empty input.", "test EMPTY input", "test empty input!", "other"]
        )
    ]
    lines.append({**lines[0], "run_id": "r0"})  # the same run twice counts once
    (root / "evidence" / "lessons.jsonl").write_text(
        "".join(json.dumps(item) + "\n" for item in lines), encoding="utf-8"
    )
    (group,) = governance.recurring(root)
    assert group["key"] == "test: test empty input"
    assert group["runs"] == ["r0", "r1", "r2"]
    assert governance.recurring(root, minimum=4) == []
    path = governance.propose(tmp_path, group, open_pr=False)
    assert path == tmp_path / ".asf" / "proposals" / "test-test-empty-input.md"
    assert "Recurred in 3 runs" in path.read_text(encoding="utf-8")


def test_eval_regressions_block_and_improvements_count() -> None:
    import factory_eval

    baseline = {"cli/full": True, "cli/review": True, "rest/full": False}
    results = [
        {"benchmark": "cli", "passed": True},
        {"benchmark": "cli", "ablate": "review", "passed": False},
        {"benchmark": "rest", "passed": True},
    ]
    report = factory_eval.compare(baseline, results)
    assert report["regressions"] == ["cli/review"]
    assert report["improvements"] == ["rest/full"]
