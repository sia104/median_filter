"""Cost controls (specification §15.4): size budget, caps, tiers and usage."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT / ".adlc"))

from test_adlc import (  # noqa: E402
    asf,
    command,
    create_run,
    make_repository,
    manifest,
    seed_building_run,
    state_of,
)

from workflow_config import (  # noqa: E402
    DEFAULTS,
    WorkflowConfigError,
    front_matter,
    parse_cost_controls,
    stricter,
)

DEFAULT_TEXT = (PROJECT_ROOT / ".adlc" / "defaults" / "WORKFLOW.md").read_text()


def controls(text: str) -> object:
    return parse_cost_controls(front_matter(text, "WORKFLOW.md"), "WORKFLOW.md")


def test_bundled_defaults_match_the_specification() -> None:
    assert controls(DEFAULT_TEXT) == DEFAULTS
    assert DEFAULTS.max_changed_lines == 600
    assert DEFAULTS.rounds == {"low": 3, "high": 6}
    assert DEFAULTS.blocking_severities == ("P0", "P1")
    assert DEFAULTS.usage_pause_at == 0.9
    assert DEFAULTS.is_excluded("uv.lock") and DEFAULTS.is_excluded("app/Cargo.lock")
    assert not DEFAULTS.is_excluded("src/app.py")


def test_a_change_cannot_loosen_its_own_controls() -> None:
    loose = controls(
        DEFAULT_TEXT.replace("max_changed_lines = 600", "max_changed_lines = 5000")
        .replace("high = 6", "high = 20")
        .replace("pause_at = 0.9", "pause_at = 1.0")
        .replace('"go.sum", ', '"go.sum", "src/**", ')
    )
    effective = stricter(DEFAULTS, loose)  # type: ignore[arg-type]
    assert effective == DEFAULTS
    tight = controls(
        DEFAULT_TEXT.replace("max_changed_lines = 600", "max_changed_lines = 50")
    )
    assert stricter(DEFAULTS, tight).max_changed_lines == 50  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        (
            'blocking_severities = ["P0", "P1"]',
            'blocking_severities = ["P0"]',
            "P0 and P1",
        ),
        ("pause_at = 0.9", "pause_at = 0", "pause_at"),
        ("low = 3", "low = 0", "positive integer"),
        ('effort = "xhigh"\n', "\n", "incomplete"),
    ],
)
def test_invalid_controls_are_errors(old: str, new: str, message: str) -> None:
    with pytest.raises(WorkflowConfigError, match=message):
        controls(DEFAULT_TEXT.replace(old, new))


def test_size_counts_changes_except_lockfiles(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    command("git", "switch", "-c", "feature/size", cwd=repo)
    (repo / "app.py").write_text("x = 1\n" * 10, encoding="utf-8")
    (repo / "uv.lock").write_text("lock\n" * 1000, encoding="utf-8")
    command("git", "add", ".", cwd=repo)
    command("git", "commit", "-qm", "feature", cwd=repo)
    (repo / "notes.txt").write_text("n\n" * 5, encoding="utf-8")  # untracked
    report = json.loads(asf(repo, "size").stdout)
    assert report["changed_lines"] == 15
    assert report["files"] == {"app.py": 10, "notes.txt": 5}
    assert report["excluded"] == ["uv.lock"]
    assert report["within_budget"] is True


def test_review_never_starts_over_the_size_budget(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    run_id = create_run(repo, tmp_path)
    command("git", "switch", "-c", "feature/review", cwd=repo)
    seed_building_run(repo, run_id)
    workflow = repo / ".asf" / "WORKFLOW.md"
    workflow.parent.mkdir()
    workflow.write_text(
        DEFAULT_TEXT.replace("max_changed_lines = 600", "max_changed_lines = 130"),
        encoding="utf-8",
    )
    # The 108-line WORKFLOW.md counts too: 148 lines in all.
    (repo / "big.py").write_text("x = 1\n" * 40, encoding="utf-8")
    command("git", "add", ".", cwd=repo)
    command("git", "commit", "-qm", "too big", cwd=repo)
    over = asf(repo, "size", check=False)
    assert over.returncode == 1
    asf(repo, "gate", "run", run_id)
    refused = asf(repo, "run", "transition", run_id, "reviewing", check=False)
    assert refused.returncode == 2
    assert "over the 130-line budget" in refused.stderr
    assert "split it into stacked pull requests" in refused.stderr

    (repo / "big.py").write_text("x = 1\n", encoding="utf-8")
    command("git", "commit", "-qam", "split", cwd=repo)
    asf(repo, "gate", "run", run_id)
    asf(repo, "run", "transition", run_id, "reviewing")


def test_fast_scanners_are_required_gates() -> None:
    baseline = json.loads((PROJECT_ROOT / ".adlc" / "quality-gates.json").read_text())
    commands = {gate["name"]: gate["command"] for gate in baseline["required_gates"]}
    assert commands["secrets-history"].startswith("gitleaks git ")
    assert commands["secrets-tree"].startswith("gitleaks dir ")
    assert commands["sast-semgrep"].startswith(
        "semgrep scan --config p/default --error"
    )


def usage(repo: Path, run_id: str, provider: str, used: str, *, check: bool = True):  # type: ignore[no-untyped-def]
    return asf(
        repo,
        "usage",
        "record",
        run_id,
        "--role",
        "implementer",
        "--provider",
        provider,
        "--window-used",
        used,
        "--turns",
        "3",
        check=check,
    )


def test_usage_ledger_pauses_at_the_threshold_and_resumes_after_reset(
    tmp_path: Path,
) -> None:
    repo = make_repository(tmp_path)
    run_id = create_run(repo, tmp_path)
    usage(repo, run_id, "claude", "0.5")
    assert asf(repo, "usage", "check", run_id).returncode == 0
    assert state_of(repo, run_id) == "intake"

    paused = json.loads(usage(repo, run_id, "codex", "0.9").stdout)
    assert paused == {"pause_at": 0.9, "paused": True}
    assert state_of(repo, run_id) == "waiting-usage"
    check = asf(repo, "usage", "check", run_id, check=False)
    assert check.returncode == 1
    status = json.loads(check.stdout)
    assert status["turns_allowed"] is False
    assert status["exhausted_providers"] == ["codex"]
    assert status["turns_by_role"] == {"implementer@claude": 3, "implementer@codex": 3}

    still = asf(repo, "run", "resume", run_id, check=False)
    assert still.returncode == 2
    assert "still at or over the pause threshold for codex" in still.stderr
    usage(repo, run_id, "codex", "0.05")  # the window reset
    asf(repo, "run", "resume", run_id)
    assert state_of(repo, run_id) == "intake"
    assert asf(repo, "usage", "check", run_id).returncode == 0


def test_malformed_usage_is_refused(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    run_id = create_run(repo, tmp_path)
    for provider, used in (("codex", "1.5"), ("codex", "-0.1"), ("Codex!", "0.1")):
        refused = usage(repo, run_id, provider, used, check=False)
        assert refused.returncode == 2
        assert "malformed" in refused.stderr
    assert manifest(repo, run_id)["usage"] == []
