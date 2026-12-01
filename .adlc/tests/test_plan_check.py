"""Specification lint and plan checks (§6.1 stages 0 and 1)."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT / ".adlc"))

from plan_check import plan_issues, requirements, spec_issues  # noqa: E402

SPEC = """# Word count

- REQ-1: The CLI shall print the number of words in its input.
- **REQ-2**: When the input file is missing, the CLI shall exit with status 2.
- REQ-3. While reading standard input, the CLI shall not prompt.
"""


def test_a_clean_spec_passes_and_lists_its_requirements() -> None:
    assert spec_issues(SPEC) == []
    assert list(requirements(SPEC)) == ["REQ-1", "REQ-2", "REQ-3"]


def test_spec_problems_are_reported_by_line() -> None:
    text = "- REQ-1: Prints words.\n- REQ-1: The CLI shall ???\nOpen: TBD\n"
    assert spec_issues(text) == [
        "line 1: REQ-1 is not in EARS form (The/When/While/Where/If ... shall ...)",
        "line 2: undecided text (TBD, TODO or ???)",
        "line 2: REQ-1 is defined twice",
        "line 3: undecided text (TBD, TODO or ???)",
    ]
    assert spec_issues("# Nothing\n") == [
        "the specification states no REQ-<n> requirements"
    ]


def plan(tmp_path: Path, tasks: list[dict[str, Any]]) -> list[str]:
    (tmp_path / "plan.md").write_text("# Plan\n", encoding="utf-8")
    (tmp_path / "tasks.json").write_text(json.dumps({"tasks": tasks}), "utf-8")
    return plan_issues(SPEC, tmp_path)[0]


def task(
    identifier: str, reqs: list[str], owned: list[str], *deps: str
) -> dict[str, Any]:
    return {
        "id": identifier,
        "reqs": reqs,
        "owned_files": owned,
        "depends_on": list(deps),
        "done": "tests pass",
    }


def test_a_covering_acyclic_plan_passes(tmp_path: Path) -> None:
    tasks = [
        task("T1", ["REQ-1"], ["src/count.py"]),
        task("T2", ["REQ-2"], ["src/cli.py"]),
        # T3 follows T1, so it may touch T1's file.
        task("T3", ["REQ-3"], ["src/count.py", "tests/"], "T1", "T2"),
    ]
    assert plan(tmp_path, tasks) == []
    assert plan_issues(SPEC, tmp_path)[1]["tasks"] == ["T1", "T2", "T3"]


def test_coverage_cycles_and_parallel_ownership_are_reported(tmp_path: Path) -> None:
    tasks = [
        task("T1", ["REQ-1"], ["src/"], "T2"),
        task("T2", ["REQ-1"], ["docs/"], "T1"),
        task("T3", ["REQ-2"], ["src/cli.py"]),
    ]
    assert plan(tmp_path, tasks) == [
        "the task graph has a cycle through: T1, T2",
        "REQ-3 is not covered by any task",
        "parallel tasks 'T1' and 'T3' both own: src/, src/cli.py",
    ]


def test_malformed_tasks_are_reported_not_raised(tmp_path: Path) -> None:
    assert plan(
        tmp_path, [{"id": "T1", "reqs": ["REQ-9"], "owned_files": ["/etc"]}]
    ) == [
        "task 'T1' names an unknown requirement: REQ-9",
        "task 'T1' owns a path outside the project: /etc",
        "task 'T1' must state its done criteria",
    ]
    (tmp_path / "tasks.json").write_text("{", encoding="utf-8")
    assert plan_issues(SPEC, tmp_path)[0][0].startswith("tasks.json cannot be read")
    (tmp_path / "plan.md").unlink()
    assert (
        plan_issues(SPEC, tmp_path)[0][0]
        == "plan.md is missing beside the specification"
    )
