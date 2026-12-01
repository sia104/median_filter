"""The review loop (§6.1 stage 4, §15.4) and the edges it unlocks."""

from __future__ import annotations

import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT / ".adlc"))

from test_adlc import (  # noqa: E402
    advance_to_planning,
    asf,
    command,
    create_run,
    make_repository,
    manifest,
    state_of,
    write_plan,
)

LIGHT = ("--provider", "codex", "--model", "gpt-6.2-sol", "--effort", "medium")
STRONG = ("--provider", "codex", "--model", "gpt-6.2-sol", "--effort", "xhigh")


def building_run(tmp_path: Path, changed: str = "src/hello.py") -> tuple[Path, str]:
    """A run in reviewing with one committed change and fresh gates."""
    repo = make_repository(tmp_path)
    run_id = create_run(repo, tmp_path)
    advance_to_planning(repo, run_id)
    write_plan(repo)
    asf(repo, "run", "transition", run_id, "sealing")
    command("git", "switch", "-c", "feature/hello", cwd=repo)
    asf(repo, "run", "transition", run_id, "building")
    (repo / changed).parent.mkdir(parents=True, exist_ok=True)
    (repo / changed).write_text("print('hello')\n", encoding="utf-8")
    command("git", "add", ".", cwd=repo)
    command("git", "commit", "-qm", "hello", cwd=repo)
    asf(repo, "gate", "run", run_id)
    asf(repo, "run", "transition", run_id, "reviewing")
    return repo, run_id


def to_landing(repo: Path, run_id: str, tmp_path: Path) -> None:
    """evaluating -> hardening -> (README test) -> landing."""
    asf(repo, "run", "transition", run_id, "evaluating")
    asf(repo, "run", "transition", run_id, "hardening")
    blocked = asf(repo, "run", "transition", run_id, "landing", check=False)
    assert "follow the README" in blocked.stderr
    log = tmp_path / "readme.log"
    log.write_text("followed README: setup, run, verify all worked\n", "utf-8")
    asf(
        repo,
        "readme",
        "record",
        run_id,
        "--provider",
        "codex",
        "--model",
        "m",
        "--result",
        "pass",
        "--log",
        str(log),
    )
    asf(repo, "run", "transition", run_id, "landing")


def findings(tmp_path: Path, *severities: str) -> str:
    path = tmp_path / "findings.json"
    path.write_text(
        json.dumps([{"severity": s, "title": f"{s} issue"} for s in severities]),
        encoding="utf-8",
    )
    return str(path)


def review(repo: Path, run_id: str, reviewer: tuple[str, ...], file: str, *extra: str):
    return asf(
        repo,
        "review",
        "record",
        run_id,
        *reviewer,
        "--findings",
        file,
        *extra,
        check=False,
    )


def test_review_loop_reaches_landing_only_after_a_clean_strong_round(
    tmp_path: Path,
) -> None:
    repo, run_id = building_run(tmp_path)
    unknown = review(repo, run_id, LIGHT, findings(tmp_path))
    assert unknown.returncode == 2
    assert "implementer is unknown" in unknown.stderr
    same = review(
        repo,
        run_id,
        ("--provider", "claude", "--model", "opus", "--effort", "high"),
        findings(tmp_path),
        "--implementer",
        "claude",
    )
    assert same.returncode == 2
    assert "builder is not judge" in same.stderr

    # P1 sends the run back to building.
    blocked = review(
        repo, run_id, LIGHT, findings(tmp_path, "P1", "P3"), "--implementer", "claude"
    )
    assert blocked.returncode == 0, blocked.stderr
    assert state_of(repo, run_id) == "building"
    asf(repo, "run", "transition", run_id, "reviewing")

    # Only P2: clean, but by the light reviewer, so not yet enough.
    light = review(repo, run_id, LIGHT, findings(tmp_path, "P2"))
    assert json.loads(light.stdout)["verdict"] == "clean-light"
    early = asf(repo, "run", "transition", run_id, "evaluating", check=False)
    assert early.returncode == 2
    assert "clean review round by the strong reviewer" in early.stderr

    strong = review(repo, run_id, STRONG, findings(tmp_path, "P3"))
    entry = json.loads(strong.stdout)
    assert (entry["round"], entry["verdict"], entry["cap"]) == (3, "clean", 3)
    assert entry["follow_ups"] == [{"severity": "P3", "title": "P3 issue"}]
    to_landing(repo, run_id, tmp_path)
    reviews = manifest(repo, run_id)["reviews"]
    assert [item["verdict"] for item in reviews] == ["blocking", "clean-light", "clean"]


def test_review_needs_fresh_gates_and_escalates_at_the_cap(tmp_path: Path) -> None:
    repo, run_id = building_run(tmp_path)
    (repo / "src" / "hello.py").write_text("print('changed')\n", encoding="utf-8")
    stale = review(repo, run_id, LIGHT, findings(tmp_path), "--implementer", "claude")
    assert stale.returncode == 2
    assert "stale" in stale.stderr
    command("git", "checkout", "--", "src/hello.py", cwd=repo)
    for _ in range(2):
        review(repo, run_id, LIGHT, findings(tmp_path, "P0"), "--implementer", "claude")
        assert state_of(repo, run_id) == "building"
        asf(repo, "run", "transition", run_id, "reviewing")
    review(repo, run_id, LIGHT, findings(tmp_path, "P0"))
    assert state_of(repo, run_id) == "escalated"


def test_an_unsealed_high_tier_change_cannot_leave_evaluating(tmp_path: Path) -> None:
    repo, run_id = building_run(tmp_path, changed="deploy/run.sh")
    review(repo, run_id, STRONG, findings(tmp_path), "--implementer", "claude")
    general_only = asf(repo, "run", "transition", run_id, "evaluating", check=False)
    assert "clean security review round" in general_only.stderr
    review(repo, run_id, STRONG, findings(tmp_path), "--kind", "security")
    asf(repo, "run", "transition", run_id, "evaluating")
    blocked = asf(repo, "run", "transition", run_id, "hardening", check=False)
    assert blocked.returncode == 2
    assert "high-tier change has unsealed holdouts" in blocked.stderr
