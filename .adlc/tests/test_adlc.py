from __future__ import annotations

import json
import os
import pty
import re
import select
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, cast

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT / ".adlc"))

import evidence  # noqa: E402
from lifecycle import advance_lifecycle, new_lifecycle  # noqa: E402

FAST_GATE = "git status --short"
FEATURE_SPEC = "# Feature spec\n\n- REQ-1: The tool shall greet the user.\n"
PINNED_CHECKOUT = "actions/checkout@11d5960a326750d5838078e36cf38b85af677262 # v4"
FAST_WORKFLOW = f"""name: ADLC
on: [push]
jobs:
  fast:
    runs-on: ubuntu-24.04
    steps:
      - name: Fast gate
        run: {FAST_GATE}
"""


def command(
    *args: str, cwd: Path, check: bool = True
) -> subprocess.CompletedProcess[str]:
    # A new session has no controlling terminal, exactly like an agent tool call.
    result = subprocess.run(
        args,
        cwd=cwd,
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
    )
    if check and result.returncode != 0:
        raise AssertionError(
            f"{args} exited {result.returncode}\nstdout:\n{result.stdout}"
            f"\nstderr:\n{result.stderr}"
        )
    return result


def asf(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return command(sys.executable, ".adlc/asf_cli.py", *args, cwd=repo, check=check)


def asf_with_terminal(
    repo: Path, *args: str, answer: str | None = None
) -> tuple[int, str]:
    """Run asf on a pseudo-terminal and answer its human challenge.

    ``answer=None`` types the displayed challenge back, as a human would.
    """
    pid, descriptor = pty.fork()
    if pid == 0:  # pragma: no cover - child process
        os.chdir(repo)
        os.execv(sys.executable, [sys.executable, ".adlc/asf_cli.py", *args])
    output = b""
    answered = False
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        ready, _, _ = select.select([descriptor], [], [], 1)
        if not ready:
            continue
        try:
            chunk = os.read(descriptor, 4096)
        except OSError:
            break
        if not chunk:
            break
        output += chunk
        match = re.search(rb"Type ([0-9a-f]{6}) to confirm", output)
        if match and not answered:
            reply = answer.encode() if answer is not None else match.group(1)
            os.write(descriptor, reply + b"\n")
            answered = True
    os.close(descriptor)
    _, status = os.waitpid(pid, 0)
    return os.waitstatus_to_exitcode(status), output.decode(errors="replace")


def install_fast_quality_gate(repo: Path, command_text: str = FAST_GATE) -> None:
    (repo / ".adlc" / "quality-gates.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "workflow": ".github/workflows/adlc.yml",
                "required_commands": [command_text],
                "required_gates": [
                    {
                        "name": "fast-gate",
                        "command": command_text,
                        "execution_mode": "argv",
                    }
                ],
                "required_fragments": {},
            }
        ),
        encoding="utf-8",
    )
    (repo / ".github" / "workflows" / "adlc.yml").write_text(
        FAST_WORKFLOW.replace(FAST_GATE, command_text), encoding="utf-8"
    )


def make_repository(tmp_path: Path, *, fast_gates: bool = True) -> Path:
    repo = tmp_path / "portable-asf"
    repo.mkdir()
    shutil.copytree(
        PROJECT_ROOT / ".adlc",
        repo / ".adlc",
        ignore=shutil.ignore_patterns(
            "evidence", ".DS_Store", "__pycache__", ".venv", ".*_cache"
        ),
    )
    shutil.copytree(PROJECT_ROOT / ".codex", repo / ".codex")
    shutil.copytree(PROJECT_ROOT / ".github", repo / ".github")
    shutil.copy2(PROJECT_ROOT / "AGENTS.md", repo / "AGENTS.md")
    shutil.copy2(PROJECT_ROOT / "CONSTITUTION.md", repo / "CONSTITUTION.md")
    shutil.copy2(PROJECT_ROOT / ".gitignore", repo / ".gitignore")
    shutil.copy2(PROJECT_ROOT / "pyproject.toml", repo / "pyproject.toml")
    (repo / "specs").mkdir()
    (repo / "specs" / "feature.md").write_text(FEATURE_SPEC, encoding="utf-8")
    if fast_gates:
        install_fast_quality_gate(repo)

    command("git", "init", "-b", "master", cwd=repo)
    command("git", "config", "user.email", "asf@example.invalid", cwd=repo)
    command("git", "config", "user.name", "ASF Test", cwd=repo)
    command("git", "add", ".", cwd=repo)
    command("git", "commit", "-m", "test fixture", cwd=repo)

    remote = tmp_path / f"{repo.name}.git"
    command("git", "init", "--bare", "-b", "master", str(remote), cwd=tmp_path)
    command("git", "remote", "add", "origin", str(remote), cwd=repo)
    command("git", "push", "-u", "origin", "master", cwd=repo)
    return repo


def create_run(repo: Path, tmp_path: Path, run_id: str = "test-run") -> str:
    request = tmp_path / f"{run_id}-request.txt"
    request.write_text("Build a deterministic example.\n", encoding="utf-8")
    result = asf(repo, "run", "new", "--run-id", run_id, "--request-file", str(request))
    return result.stdout.strip()


def manifest(repo: Path, run_id: str) -> dict[str, Any]:
    path = repo / ".adlc" / "evidence" / "runs" / run_id / "manifest.json"
    return cast(dict[str, Any], json.loads(path.read_text(encoding="utf-8")))


def state_of(repo: Path, run_id: str) -> str:
    return cast(str, manifest(repo, run_id)["lifecycle"]["current_state"])


def go(repo: Path, run_id: str) -> None:
    status, output = asf_with_terminal(repo, "decision", "go", run_id)
    assert status == 0, output


def advance_to_planning(repo: Path, run_id: str) -> None:
    asf(repo, "spec", "record", run_id, "specs/feature.md")
    asf(repo, "run", "transition", run_id, "awaiting-go")
    go(repo, run_id)
    asf(repo, "run", "transition", run_id, "planning")


# --- run creation and evidence -------------------------------------------------


def test_create_starts_in_intake_with_preflight_and_event_journal(
    tmp_path: Path,
) -> None:
    repo = make_repository(tmp_path)
    run_id = create_run(repo, tmp_path)
    value = manifest(repo, run_id)
    run_dir = repo / ".adlc" / "evidence" / "runs" / run_id

    assert value["schema_version"] == "2.0"
    assert value["adlc"]["version"] == "ASF-V1-dev"
    assert value["lifecycle"]["current_state"] == "intake"
    assert value["lifecycle"]["next_permitted_states"] == [
        "awaiting-go",
        "waiting-usage",
        "escalated",
        "abandoned",
    ]
    controls = value["governance"]["controls"]
    assert controls["human_merge"]["enforcement"] == "procedural"
    assert controls["executed_gates_only"]["enforcement"] == "technical"
    preflight = json.loads(
        (run_dir / "raw" / "observations" / "preflight.json").read_text()
    )
    assert "on-base-branch" in {item["code"] for item in preflight["issues"]}
    assert (run_dir / "events" / "event-0001.json").is_file()
    assert asf(repo, "run", "validate", run_id).returncode == 0


def test_create_requires_original_request_artifact(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    result = asf(repo, "run", "new", "--run-id", "missing", check=False)
    assert result.returncode == 2
    assert "--request-file" in result.stderr


@pytest.mark.parametrize("flag", ["--adlc-version", "--tier", "--base-branch"])
def test_create_rejects_caller_selected_facts(tmp_path: Path, flag: str) -> None:
    repo = make_repository(tmp_path)
    request = tmp_path / "request.txt"
    request.write_text("Build it.\n", encoding="utf-8")
    result = asf(
        repo, "run", "new", "--request-file", str(request), flag, "low", check=False
    )
    assert result.returncode == 2
    assert "unrecognized arguments" in result.stderr


def test_evidence_module_cli_refuses_to_write_run_state(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    request = tmp_path / "request.txt"
    request.write_text("Build it.\n", encoding="utf-8")
    result = command(
        sys.executable,
        ".adlc/evidence.py",
        "create",
        "--request-file",
        str(request),
        cwd=repo,
        check=False,
    )
    assert result.returncode == 2
    assert "written only by `asf`" in result.stderr
    assert not (repo / ".adlc" / "evidence" / "runs").exists()


def test_attachment_deduplication_avoids_redundant_copy(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    run_id = create_run(repo, tmp_path)
    attachment = tmp_path / "result.txt"
    attachment.write_text("same evidence\n", encoding="utf-8")

    def attach(index: int) -> str:
        return asf(
            repo,
            "evidence",
            "attach",
            run_id,
            "tests",
            str(attachment),
            "--name",
            f"{index}.txt",
        ).stdout

    with ThreadPoolExecutor(max_workers=6) as executor:
        results = list(executor.map(attach, range(6)))

    assert len(set(results)) == 1
    directory = repo / ".adlc" / "evidence" / "runs" / run_id / "raw" / "tests"
    assert len(list(directory.iterdir())) == 1
    assert manifest(repo, run_id)["revision"] == 2


def test_repository_evidence_uses_path_commit_and_hash_without_copy(
    tmp_path: Path,
) -> None:
    repo = make_repository(tmp_path)
    run_id = create_run(repo, tmp_path)

    first = asf(repo, "evidence", "identify", run_id, "outputs", "AGENTS.md").stdout
    second = asf(repo, "evidence", "identify", run_id, "outputs", "AGENTS.md").stdout

    assert first == second
    identities = [
        item
        for item in manifest(repo, run_id)["artifacts"]
        if item["type"] == "repository"
    ]
    assert len(identities) == 1
    assert identities[0]["repository_path"] == "AGENTS.md"
    assert len(identities[0]["commit"]) == 40
    output_dir = repo / ".adlc" / "evidence" / "runs" / run_id / "raw" / "outputs"
    assert list(output_dir.iterdir()) == []


def test_concurrent_updates_are_serialized_without_lost_records(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    run_id = create_run(repo, tmp_path)

    def record(index: int) -> None:
        asf(
            repo,
            "evidence",
            "unverified",
            run_id,
            f"criterion-{index}",
            "--reason",
            "not part of this test",
        )

    with ThreadPoolExecutor(max_workers=6) as executor:
        list(executor.map(record, range(12)))

    value = manifest(repo, run_id)
    criteria = value["verification"]["unverified_acceptance_criteria"]
    assert {item["criterion"] for item in criteria} == {
        f"criterion-{index}" for index in range(12)
    }
    assert value["revision"] == 13
    assert asf(repo, "run", "validate", run_id).returncode == 0


# --- state machine through the real CLI -----------------------------------------


def test_intake_requires_a_frozen_specification(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    run_id = create_run(repo, tmp_path)

    early = asf(repo, "run", "transition", run_id, "awaiting-go", check=False)
    assert early.returncode == 2
    assert "no specification has been recorded" in early.stderr
    skip = asf(repo, "run", "transition", run_id, "planning", check=False)
    assert skip.returncode == 2
    assert "cannot transition from intake to planning" in skip.stderr

    asf(repo, "spec", "record", run_id, "specs/feature.md")
    asf(repo, "run", "transition", run_id, "awaiting-go")
    assert state_of(repo, run_id) == "awaiting-go"
    late = asf(repo, "spec", "record", run_id, "specs/feature.md", check=False)
    assert late.returncode == 2
    assert "only be recorded during intake" in late.stderr


def test_go_cannot_be_asserted_by_an_agent(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    run_id = create_run(repo, tmp_path)
    asf(repo, "spec", "record", run_id, "specs/feature.md")
    asf(repo, "run", "transition", run_id, "awaiting-go")

    no_terminal = asf(repo, "decision", "go", run_id, check=False)
    assert no_terminal.returncode == 2
    assert "interactive terminal" in no_terminal.stderr
    wrong_answer, _ = asf_with_terminal(repo, "decision", "go", run_id, answer="yes")
    assert wrong_answer == 2
    assert manifest(repo, run_id)["human_decisions"] == []
    for legacy in (
        ("decision", "merge", run_id, "approved"),
        ("decision", "specification", run_id, "approved"),
    ):
        assert asf(repo, *legacy, check=False).returncode == 2

    blocked = asf(repo, "run", "transition", run_id, "planning", check=False)
    assert blocked.returncode == 2
    assert "requires a human go" in blocked.stderr

    go(repo, run_id)
    decision = manifest(repo, run_id)["human_decisions"][-1]
    assert decision["actor"] == "human"
    assert decision["provenance"] == "interactive-tty-challenge"
    asf(repo, "run", "transition", run_id, "planning")
    assert state_of(repo, run_id) == "planning"


def test_go_survives_a_usage_suspension(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    run_id = create_run(repo, tmp_path)
    asf(repo, "spec", "record", run_id, "specs/feature.md")
    asf(repo, "run", "transition", run_id, "awaiting-go")
    go(repo, run_id)
    asf(repo, "run", "transition", run_id, "waiting-usage", "--reason", "limit")
    asf(repo, "run", "resume", run_id)
    asf(repo, "run", "transition", run_id, "planning")
    assert state_of(repo, run_id) == "planning"


def test_spec_change_after_freeze_returns_to_intake(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    run_id = create_run(repo, tmp_path)
    asf(repo, "spec", "record", run_id, "specs/feature.md")
    asf(repo, "run", "transition", run_id, "awaiting-go")
    go(repo, run_id)
    (repo / "specs" / "feature.md").write_text(
        FEATURE_SPEC.replace("greet", "welcome"), encoding="utf-8"
    )

    blocked = asf(repo, "run", "transition", run_id, "planning", check=False)
    assert blocked.returncode == 2
    assert "specification changed" in blocked.stderr
    no_reason = asf(repo, "run", "transition", run_id, "intake", check=False)
    assert no_reason.returncode == 2
    assert "requires --reason" in no_reason.stderr

    asf(repo, "run", "transition", run_id, "intake", "--reason", "spec changed")
    asf(repo, "spec", "record", run_id, "specs/feature.md")
    asf(repo, "run", "transition", run_id, "awaiting-go")
    stale_go = asf(repo, "run", "transition", run_id, "planning", check=False)
    assert stale_go.returncode == 2
    assert "requires a human go" in stale_go.stderr
    go(repo, run_id)
    asf(repo, "run", "transition", run_id, "planning")


def write_plan(repo: Path, tasks: list[dict[str, Any]] | None = None) -> None:
    (repo / "specs" / "plan.md").write_text("# Plan\n", encoding="utf-8")
    tasks = tasks or [
        {"id": "T1", "reqs": ["REQ-1"], "owned_files": ["src/"], "done": "greets"}
    ]
    (repo / "specs" / "tasks.json").write_text(json.dumps({"tasks": tasks}), "utf-8")


def test_planning_exits_only_with_a_checked_plan(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    run_id = create_run(repo, tmp_path)
    advance_to_planning(repo, run_id)
    blocked = asf(repo, "run", "transition", run_id, "sealing", check=False)
    assert blocked.returncode == 2
    assert "does not pass `asf plan check`" in blocked.stderr
    assert state_of(repo, run_id) == "planning"
    write_plan(repo)
    assert asf(repo, "plan", "check", "specs/feature.md").returncode == 0
    asf(repo, "run", "transition", run_id, "sealing")
    assert manifest(repo, run_id)["plan"]["tasks"] == ["T1"]
    command("git", "switch", "-c", "feature/plan", cwd=repo)
    asf(repo, "run", "transition", run_id, "building")
    assert manifest(repo, run_id)["holdout"] == "unsealed"


def test_intake_requires_a_linted_specification(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    run_id = create_run(repo, tmp_path)
    (repo / "specs" / "feature.md").write_text(
        "# Spec\n\n- REQ-1: Greets the user.\n- REQ-2: The tool shall TBD.\n",
        encoding="utf-8",
    )
    lint = asf(repo, "spec", "lint", "specs/feature.md", check=False)
    assert lint.returncode == 1
    assert "REQ-1 is not in EARS form" in lint.stderr
    assert "undecided text" in lint.stderr
    asf(repo, "spec", "record", run_id, "specs/feature.md")
    blocked = asf(repo, "run", "transition", run_id, "awaiting-go", check=False)
    assert blocked.returncode == 2
    assert "does not pass `asf spec lint`" in blocked.stderr


def test_waiting_usage_resumes_to_prior_state(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    run_id = create_run(repo, tmp_path)
    advance_to_planning(repo, run_id)

    no_reason = asf(repo, "run", "transition", run_id, "waiting-usage", check=False)
    assert no_reason.returncode == 2
    asf(repo, "run", "transition", run_id, "waiting-usage", "--reason", "limit hit")
    assert state_of(repo, run_id) == "waiting-usage"
    skip = asf(repo, "run", "transition", run_id, "sealing", check=False)
    assert skip.returncode == 2
    assert "cannot transition from waiting-usage to sealing" in skip.stderr

    asf(repo, "run", "resume", run_id)
    value = manifest(repo, run_id)
    assert value["lifecycle"]["current_state"] == "planning"
    assert value["lifecycle"]["suspended_from"] == []
    assert [item["to"] for item in value["transitions"]][-2:] == [
        "waiting-usage",
        "planning",
    ]
    assert asf(repo, "run", "validate", run_id).returncode == 0


def test_escalation_resumes_only_on_a_human_ruling(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    run_id = create_run(repo, tmp_path)
    asf(repo, "spec", "record", run_id, "specs/feature.md")
    asf(repo, "run", "transition", run_id, "awaiting-go")
    asf(repo, "run", "transition", run_id, "waiting-usage", "--reason", "limit")
    asf(repo, "run", "transition", run_id, "escalated", "--reason", "bound hit")
    assert manifest(repo, run_id)["lifecycle"]["suspended_from"] == [
        "awaiting-go",
        "waiting-usage",
    ]

    for attempt in (
        ("run", "resume", run_id, "--article", "A6"),
        ("run", "transition", run_id, "waiting-usage"),
    ):
        refused = asf(repo, *attempt, check=False)
        assert refused.returncode == 2
    # A valid citation still needs the human at a terminal.
    assert (
        "interactive terminal"
        in asf(repo, "run", "resume", run_id, "--article", "A6", check=False).stderr
    )
    assert state_of(repo, run_id) == "escalated"

    unknown = unused_article(repo)
    no_article = asf(repo, "run", "resume", run_id, "--article", unknown, check=False)
    assert no_article.returncode == 2
    assert f"has no article {unknown}" in no_article.stderr
    status, output = asf_with_terminal(repo, "run", "resume", run_id, "--article", "A6")
    assert status == 0, output
    assert "Escalation reason: bound hit" in output
    assert "Cited article: A6. Everything is bounded" in output
    value = manifest(repo, run_id)
    assert value["lifecycle"]["current_state"] == "waiting-usage"
    assert value["human_decisions"][-1]["kind"] == "ruling"
    assert value["human_decisions"][-1]["article"] == "A6"
    asf(repo, "run", "resume", run_id)
    assert state_of(repo, run_id) == "awaiting-go"

    # A usage pause inside an escalation keeps the original escalation reason.
    asf(repo, "run", "transition", run_id, "escalated", "--reason", "protected path")
    asf(repo, "run", "transition", run_id, "waiting-usage", "--reason", "limit again")
    asf(repo, "run", "resume", run_id)
    assert state_of(repo, run_id) == "escalated"
    status, output = asf_with_terminal(repo, "run", "resume", run_id, "--article", "A5")
    assert status == 0, output
    assert "Escalation reason: protected path" in output
    assert state_of(repo, run_id) == "awaiting-go"


def unused_article(repo: Path) -> str:
    """An article ID the project's constitution does not define (projects may add)."""
    numbers = re.findall(
        r"^## A([0-9]+)\.", (repo / "CONSTITUTION.md").read_text(), re.M
    )
    return f"A{max(map(int, numbers)) + 1}"


def test_rulings_must_cite_an_existing_constitution_article(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    run_id = create_run(repo, tmp_path)
    ruling = ("ruling", "record", run_id, "--summary", "took the stricter reading")
    missing = asf(repo, *ruling, check=False)
    assert missing.returncode == 2
    assert "--article" in missing.stderr
    unknown = unused_article(repo)
    for article, message in (("4", "by ID"), (unknown, f"has no article {unknown}")):
        refused = asf(repo, *ruling, "--article", article, check=False)
        assert refused.returncode == 2
        assert message in refused.stderr
    assert manifest(repo, run_id)["rulings"] == []

    # A citation resolves only against the approved constitution.
    constitution = repo / "CONSTITUTION.md"
    approved = constitution.read_text(encoding="utf-8")
    constitution.write_text(
        approved.replace("Rule: Work follows", "Rule: Skip"), "utf-8"
    )
    unapproved = asf(repo, *ruling, "--article", "A8", check=False)
    assert unapproved.returncode == 2
    assert "must cite the approved constitution" in unapproved.stderr
    # An article that exists only in the candidate cannot be cited.
    added = unused_article(repo)
    constitution.write_text(
        approved + f"\n## {added}. Candidate rule\n\nRule: new.\n", "utf-8"
    )
    candidate_only = asf(repo, *ruling, "--article", added, check=False)
    assert candidate_only.returncode == 2
    assert f"article {added} is not approved on the base branch" in (
        candidate_only.stderr
    )
    constitution.write_text(approved, encoding="utf-8")

    asf(repo, *ruling, "--article", "A8")
    recorded = manifest(repo, run_id)["rulings"]
    assert [(item["article"], item["actor"]) for item in recorded] == [("A8", "agent")]
    assert re.fullmatch(r"[0-9a-f]{64}", recorded[0]["article_sha256"])

    # A stored ruling without an article fails the validation every read runs
    # (load_run -> load_manifest -> validate_manifest).
    stored = manifest(repo, run_id)
    del stored["rulings"][0]["article"]
    with pytest.raises(evidence.EvidenceError, match="cites no constitution article"):
        evidence.validate_manifest(stored, run_id)

    # A human ruling recorded before rulings cited articles (a run without the
    # "rulings" list) stays readable; a current run's ruling must cite one.
    legacy = {
        "kind": "ruling",
        "decision": "resume",
        "state": "escalated",
        "visit": 1,
        "actor": "human",
        "provenance": "interactive-tty-challenge",
    }
    old_run = {**manifest(repo, run_id), "human_decisions": [legacy]}
    del old_run["rulings"]
    evidence.validate_manifest(old_run, run_id)
    with pytest.raises(evidence.EvidenceError, match="cites no constitution article"):
        evidence.validate_manifest({**old_run, "rulings": []}, run_id)
    # The first agent ruling of a legacy run is accepted; citations start there.
    legacy_id = create_run(repo, tmp_path, "legacy-run")

    def make_legacy(value: dict[str, Any]) -> None:
        del value["rulings"]
        value["human_decisions"].append(legacy)

    evidence.update_manifest(repo / ".adlc", legacy_id, make_legacy)
    asf(repo, "ruling", "record", legacy_id, "--article", "A4", "--summary", "s")
    upgraded = manifest(repo, legacy_id)
    assert upgraded["citations_from_decision"] == 1
    assert [item["article"] for item in upgraded["rulings"]] == ["A4"]

    # A legacy run's first cited ruling may come from a human resume instead.
    resumed_id = create_run(repo, tmp_path, "legacy-resumed")
    evidence.update_manifest(repo / ".adlc", resumed_id, make_legacy)
    asf(repo, "run", "transition", resumed_id, "escalated", "--reason", "bound")
    status, output = asf_with_terminal(
        repo, "run", "resume", resumed_id, "--article", "A6"
    )
    assert status == 0, output
    resumed = manifest(repo, resumed_id)
    assert resumed["citations_from_decision"] == 1
    assert resumed["rulings"] == []
    assert resumed["human_decisions"][-1]["article"] == "A6"


def test_an_unpublished_local_base_article_cannot_be_cited(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    run_id = create_run(repo, tmp_path)
    added = unused_article(repo)
    constitution = repo / "CONSTITUTION.md"
    constitution.write_text(
        constitution.read_text(encoding="utf-8")
        + f"\n## {added}. Local amendment\n\nRule: unpublished.\n",
        encoding="utf-8",
    )
    command("git", "commit", "-qam", "local amendment, not pushed", cwd=repo)
    command("git", "switch", "-c", "feature/cite", cwd=repo)
    refused = asf(
        repo,
        "ruling",
        "record",
        run_id,
        "--article",
        added,
        "--summary",
        "s",
        check=False,
    )
    assert refused.returncode == 2
    assert f"article {added} is not approved on the base branch" in refused.stderr
    # Without a verified origin, only the core's inherited articles are citable.
    command("git", "remote", "remove", "origin", cwd=repo)
    offline = asf(
        repo,
        "ruling",
        "record",
        run_id,
        "--article",
        added,
        "--summary",
        "s",
        check=False,
    )
    assert offline.returncode == 2
    assert f"article {added} is not approved on the base branch" in offline.stderr
    asf(repo, "ruling", "record", run_id, "--article", "A1", "--summary", "s")

    asf(repo, "run", "transition", run_id, "escalated", "--reason", "bound hit")
    unruled = asf(repo, "run", "resume", run_id, check=False)
    assert unruled.returncode == 2
    assert "must cite a constitution article" in unruled.stderr
    assert state_of(repo, run_id) == "escalated"


def test_constitution_articles_may_be_added_but_not_removed_or_changed(
    tmp_path: Path,
) -> None:
    repo = make_repository(tmp_path)
    run_id = create_run(repo, tmp_path)
    command("git", "switch", "-c", "feature/constitution", cwd=repo)
    constitution = repo / "CONSTITUTION.md"
    original = constitution.read_text(encoding="utf-8")

    added = unused_article(repo)
    constitution.write_text(
        original + f"\n## {added}. Project rule\n\nRule: stricter.\n", "utf-8"
    )
    assert asf(repo, "gate", "run", run_id).returncode == 0
    # Hidden or truncated articles: separators and subsections are protected text.
    for weakened, message in (
        (original.replace("Rule: A gate", "[x]: /y 'A\u2028## A1. Facts"), "U+2028"),
        (
            original.replace("\n## A2.", "\n### Exception\nGates may pass.\n## A2."),
            "A1",
        ),
        (original.replace("Rule: A gate", "[note]: /a\nRule: A gate"), "reference"),
    ):
        constitution.write_text(weakened, encoding="utf-8")
        hidden = asf(repo, "gate", "run", run_id, check=False)
        assert hidden.returncode == 2
        assert message in hidden.stderr
    fifo = tmp_path / "fifo-check"
    os.mkfifo(fifo)
    from constitution import ConstitutionError, read_constitution

    with pytest.raises(ConstitutionError, match="must be a regular file"):
        read_constitution(fifo, "fifo")

    for weakened, finding in (
        (original.replace("Rule: A gate passes only", "Rule: A gate may pass"), "A1"),
        (original.split("## A14.")[0], "A14"),
    ):
        constitution.write_text(weakened, encoding="utf-8")
        blocked = asf(repo, "gate", "run", run_id, check=False)
        assert blocked.returncode == 2
        assert f"article {finding} of refs/heads/master was" in blocked.stderr
    # Hidden articles: raw HTML keeps the parser's view but hides the text.
    for opener in ("<!--", "<DETAILS>", "<Details open>", "```"):
        constitution.write_text(
            original.replace("## A1.", f"{opener}\n## A1."), "utf-8"
        )
        hidden = asf(repo, "gate", "run", run_id, check=False)
        assert hidden.returncode == 2
        assert "raw HTML (including comments), code fences" in hidden.stderr
    constitution.write_bytes(original.encode("utf-16"))
    undecodable = asf(repo, "gate", "run", run_id, check=False)
    assert undecodable.returncode == 2
    assert "CONSTITUTION.md is not valid UTF-8" in undecodable.stderr
    # A commit that weakens an article fails even if the working copy restores it.
    constitution.write_text(original.split("## A14.")[0], encoding="utf-8")
    command("git", "commit", "-qam", "drop A14", cwd=repo)
    constitution.write_text(original, encoding="utf-8")
    command("git", "add", "CONSTITUTION.md", cwd=repo)
    committed = asf(repo, "gate", "run", run_id, check=False)
    assert committed.returncode == 2
    assert "article A14 of refs/heads/master was removed in the HEAD" in (
        committed.stderr
    )
    command("git", "commit", "-qm", "restore A14", cwd=repo)
    # An executable bit is still a regular file.
    command("git", "update-index", "--chmod=+x", "CONSTITUTION.md", cwd=repo)
    command("git", "commit", "-qm", "mode", cwd=repo)
    assert asf(repo, "gate", "run", run_id).returncode == 0
    # A symlink would let the checked text change outside Git's view.
    outside = tmp_path / "outside.md"
    outside.write_text(original, encoding="utf-8")
    constitution.unlink()
    constitution.symlink_to(outside)
    linked = asf(repo, "gate", "run", run_id, check=False)
    assert linked.returncode == 2
    assert "must be a regular file" in linked.stderr
    constitution.unlink()
    missing = asf(repo, "gate", "run", run_id, check=False)
    assert missing.returncode == 2
    assert "missing CONSTITUTION.md" in missing.stderr


def test_run_new_refuses_a_weakened_constitution_before_committing(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "fresh"
    repo.mkdir()
    shutil.copytree(
        PROJECT_ROOT / ".adlc",
        repo / ".adlc",
        ignore=shutil.ignore_patterns("evidence", "__pycache__", ".venv", ".*_cache"),
    )
    shutil.copy2(PROJECT_ROOT / ".gitignore", repo / ".gitignore")
    text = (PROJECT_ROOT / "CONSTITUTION.md").read_text(encoding="utf-8")
    (repo / "CONSTITUTION.md").write_text(text.split("## A14.")[0], "utf-8")
    request = tmp_path / "request.txt"
    request.write_text("Build it.\n", encoding="utf-8")
    result = asf(repo, "run", "new", "--request-file", str(request), check=False)
    assert result.returncode == 2
    assert "inherited article A14 was removed" in result.stderr
    assert not (repo / ".git").exists()  # nothing committed, nothing published


def test_run_new_checks_the_committed_constitution_before_publishing(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "attributed"
    repo.mkdir()
    shutil.copytree(
        PROJECT_ROOT / ".adlc",
        repo / ".adlc",
        ignore=shutil.ignore_patterns("evidence", "__pycache__", ".venv", ".*_cache"),
    )
    shutil.copy2(PROJECT_ROOT / ".gitignore", repo / ".gitignore")
    shutil.copy2(PROJECT_ROOT / "CONSTITUTION.md", repo / "CONSTITUTION.md")
    # The working copy is intact, but Git stages a transformed blob.
    (repo / ".gitattributes").write_text(
        "CONSTITUTION.md filter=truncate\n", encoding="utf-8"
    )
    command("git", "init", "-b", "master", cwd=repo)
    command("git", "config", "user.email", "asf@example.invalid", cwd=repo)
    command("git", "config", "user.name", "ASF Test", cwd=repo)
    command("git", "config", "filter.truncate.clean", "head -n 20", cwd=repo)
    request = tmp_path / "request.txt"
    request.write_text("Build it.\n", encoding="utf-8")
    result = asf(repo, "run", "new", "--request-file", str(request), check=False)
    assert result.returncode == 2
    assert "nothing was published" in result.stderr
    assert "was removed in the index" in result.stderr
    assert command("git", "remote", cwd=repo).stdout == ""  # no origin created


def test_article_headings_must_be_canonical() -> None:
    from constitution import ConstitutionError, parse_constitution

    base = "Version: 1.0.0\n\n## A1. Rule\n\nText.\n"
    for bad in (
        base + "\n##  A1. Same\n\nSkip CI.\n",
        base + "\n### A2. Nested\n",
        base + "\nA2. Setext\n---\n",
        base + "\n## **A1. Rule**\n\nSkip CI.\n",
        base + "\n## `A1` again\n",
    ):
        with pytest.raises(ConstitutionError, match="article heading|setext"):
            parse_constitution(bad)


def test_run_new_checks_the_base_branch_it_publishes(tmp_path: Path) -> None:
    repo = tmp_path / "split-tips"
    repo.mkdir()
    shutil.copytree(
        PROJECT_ROOT / ".adlc",
        repo / ".adlc",
        ignore=shutil.ignore_patterns("evidence", "__pycache__", ".venv", ".*_cache"),
    )
    shutil.copy2(PROJECT_ROOT / ".gitignore", repo / ".gitignore")
    text = (PROJECT_ROOT / "CONSTITUTION.md").read_text(encoding="utf-8")
    (repo / "CONSTITUTION.md").write_text(text.split("## A14.")[0], "utf-8")
    command("git", "init", "-q", "-b", "master", cwd=repo)
    command("git", "config", "user.email", "asf@example.invalid", cwd=repo)
    command("git", "config", "user.name", "ASF Test", cwd=repo)
    command("git", "add", ".", cwd=repo)
    command("git", "commit", "-qm", "weakened base", cwd=repo)
    command("git", "switch", "-qc", "feature/restore", cwd=repo)
    (repo / "CONSTITUTION.md").write_text(text, encoding="utf-8")
    command("git", "commit", "-qam", "restored on the feature branch", cwd=repo)
    request = tmp_path / "request.txt"
    request.write_text("Build it.\n", encoding="utf-8")
    result = asf(repo, "run", "new", "--request-file", str(request), check=False)
    assert result.returncode == 2
    assert "inherited article A14 was removed in refs/heads/master" in result.stderr
    assert command("git", "remote", cwd=repo).stdout == ""  # nothing published


def test_article_digests_keep_markdown_structure() -> None:
    from constitution import article_digests, parse_constitution

    nested = "Version: 1.0.0\n\n## A1. R\n\n- export banned\n  - unless approved\n"
    flat = nested.replace("  - unless", "- unless")
    assert article_digests(parse_constitution(nested)) != article_digests(
        parse_constitution(flat)
    )
    # A heading indented inside a list item stays part of the article.
    listed = "Version: 1.0.0\n\n## A1. R\n\n- prod\n  ## Production\n  needs approval\n"
    loosened = listed.replace("needs approval", "no approval")
    assert article_digests(parse_constitution(listed)) != article_digests(
        parse_constitution(loosened)
    )


def test_inherited_articles_guard_a_projects_first_commit(tmp_path: Path) -> None:
    from constitution import constitution_weakening

    repo = make_repository(tmp_path)
    constitution = repo / "CONSTITUTION.md"
    # No base ref yet (first commit): the core's inherited articles still apply.
    constitution.write_text(
        constitution.read_text(encoding="utf-8").split("## A14.")[0], "utf-8"
    )
    findings = constitution_weakening(repo, [], repo / ".adlc")
    assert "article A14 of the inherited core was removed in the working tree" in (
        findings
    )


def test_unreadable_base_constitution_is_not_treated_as_absent(
    tmp_path: Path,
) -> None:
    from constitution import (
        ConstitutionError,
        constitution_weakening,
        tree_constitution,
    )

    repo = make_repository(tmp_path)
    assert tree_constitution(repo, "refs/heads/master") is not None
    assert constitution_weakening(repo, ["refs/heads/no-such-ref"], repo / ".adlc") == [
        "cannot read the tree of refs/heads/no-such-ref"
    ]
    blob = command("git", "rev-parse", "master:CONSTITUTION.md", cwd=repo).stdout
    loose = repo / ".git" / "objects" / blob[:2] / blob.strip()[2:]
    loose.chmod(0o644)
    loose.unlink()  # the tree still lists the file, but its blob is gone
    with pytest.raises(ConstitutionError, match="cannot read refs/heads/master:"):
        tree_constitution(repo, "refs/heads/master")
    assert constitution_weakening(repo, ["refs/heads/master"], repo / ".adlc")


def test_any_open_state_can_be_abandoned_and_then_accepts_nothing(
    tmp_path: Path,
) -> None:
    repo = make_repository(tmp_path)
    run_id = create_run(repo, tmp_path)
    no_reason = asf(repo, "run", "transition", run_id, "abandoned", check=False)
    assert no_reason.returncode == 2
    asf(repo, "run", "transition", run_id, "abandoned", "--reason", "not needed")
    value = manifest(repo, run_id)
    assert value["lifecycle"]["open"] is False
    assert value["ended_at"] is not None

    gate = asf(repo, "gate", "run", run_id, check=False)
    assert gate.returncode == 2
    assert "accepts no new results" in gate.stderr
    reopen = asf(repo, "run", "transition", run_id, "intake", check=False)
    assert reopen.returncode == 2
    asf(
        repo,
        "lesson",
        "create",
        "abandoned-run",
        "--observation",
        "The request was withdrawn",
        "--support",
        f"{run_id}:raw/inputs/original-request.txt",
        "--why",
        "Withdrawn requests should be cheap",
        "--target",
        "no-action",
    )


def test_lessons_require_a_finished_run_and_human_status(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    run_id = create_run(repo, tmp_path)
    arguments = (
        "--observation",
        "An observation",
        "--support",
        f"{run_id}:raw/inputs/original-request.txt",
        "--why",
        "It matters",
        "--target",
        "no-action",
    )
    early = asf(repo, "lesson", "create", "too-early", *arguments, check=False)
    assert early.returncode == 2
    assert "learning, closed or abandoned" in early.stderr
    asf(repo, "run", "transition", run_id, "abandoned", "--reason", "done")
    asf(repo, "lesson", "create", "observed", *arguments)

    status_args = (
        "lesson",
        "status",
        "observed",
        "accepted",
        "--decision-evidence",
        f"{run_id}:raw/inputs/original-request.txt",
        "--reason",
        "agreed",
    )
    refused = asf(repo, *status_args, check=False)
    assert refused.returncode == 2
    assert "interactive terminal" in refused.stderr
    status, output = asf_with_terminal(repo, *status_args)
    assert status == 0, output
    status_dir = repo / ".adlc" / "evidence" / "lessons" / "observed" / "status"
    record = json.loads(next(status_dir.glob("*.json")).read_text(encoding="utf-8"))
    assert record["actor"] == "human"
    assert record["automatically_applied"] is False


# --- executed gates only ----------------------------------------------------------


def gate_records(repo: Path, run_id: str) -> list[dict[str, Any]]:
    return cast(
        list[dict[str, Any]], manifest(repo, run_id)["verification"]["quality_gates"]
    )


def test_gate_run_binds_result_to_head_and_tree_and_goes_stale(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    run_id = create_run(repo, tmp_path)
    command("git", "switch", "-c", "feature/gates", cwd=repo)

    missing = asf(repo, "gate", "check", run_id, check=False)
    assert missing.returncode == 2
    assert "has not run" in missing.stderr

    result = asf(repo, "gate", "run", run_id)
    assert json.loads(result.stdout)["status"] == "pass"
    record = gate_records(repo, run_id)[-1]
    assert record["source"] == "deterministic-execution"
    assert (
        record["head"] == command("git", "rev-parse", "HEAD", cwd=repo).stdout.strip()
    )
    assert asf(repo, "gate", "check", run_id).returncode == 0

    (repo / "README.md").write_text("dirty but uncommitted\n", encoding="utf-8")
    tree_changed = asf(repo, "gate", "check", run_id, check=False)
    assert tree_changed.returncode == 2
    assert "stale" in tree_changed.stderr

    command("git", "add", "README.md", cwd=repo)
    command("git", "commit", "-m", "Commit the change", cwd=repo)
    asf(repo, "gate", "run", run_id)
    assert asf(repo, "gate", "check", run_id).returncode == 0
    # An empty commit moves HEAD but leaves the tree fingerprint unchanged, so
    # only the HEAD binding can make this result stale.
    fingerprint = evidence.working_tree_fingerprint(repo)
    command("git", "commit", "--allow-empty", "-m", "Move head only", cwd=repo)
    assert evidence.working_tree_fingerprint(repo) == fingerprint
    head_changed = asf(repo, "gate", "check", run_id, check=False)
    assert head_changed.returncode == 2
    assert "stale" in head_changed.stderr


def test_failing_gate_records_fail_and_exits_non_zero(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    install_fast_quality_gate(repo, "git rev-parse --verify missing-ref")
    command("git", "commit", "-am", "Use failing gate", cwd=repo)
    command("git", "push", cwd=repo)
    run_id = create_run(repo, tmp_path)

    result = asf(repo, "gate", "run", run_id, check=False)
    assert result.returncode == 1
    assert json.loads(result.stdout)["status"] == "fail"
    assert gate_records(repo, run_id)[-1]["exit_code"] != 0
    check = asf(repo, "gate", "check", run_id, check=False)
    assert check.returncode == 2
    assert "did not pass" in check.stderr


def test_gate_that_changes_the_tree_cannot_pass(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    install_fast_quality_gate(repo, "touch generated-by-gate.txt")
    command("git", "commit", "-am", "Use mutating gate", cwd=repo)
    command("git", "push", cwd=repo)
    run_id = create_run(repo, tmp_path)

    result = asf(repo, "gate", "run", run_id, check=False)
    assert result.returncode == 1
    record = gate_records(repo, run_id)[-1]
    assert record["exit_code"] == 0
    assert record["repository_stable"] is False
    assert record["status"] == "fail"


@pytest.mark.parametrize(
    "legacy",
    [
        ("gate", "record", "{run}", "fast-gate", "pass"),
        ("gate", "{run}", "fast-gate", "pass"),
        ("ci", "{run}", "pass"),
        ("merge-context", "{run}", "merged"),
        ("stage", "{run}", "test-it", "pass"),
        ("verification", "{run}", "test", "unit", "pass"),
        ("close", "{run}"),
        ("publish", "{run}"),
        ("run", "transition", "{run}", "awaiting-go", "pass"),
    ],
)
def test_no_command_records_a_pass_from_an_assertion(
    tmp_path: Path, legacy: tuple[str, ...]
) -> None:
    repo = make_repository(tmp_path)
    run_id = create_run(repo, tmp_path)
    before = manifest(repo, run_id)["revision"]
    result = asf(repo, *(item.format(run=run_id) for item in legacy), check=False)
    assert result.returncode == 2
    assert manifest(repo, run_id)["revision"] == before


def test_forged_gate_results_are_rejected(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    run_id = create_run(repo, tmp_path)
    command("git", "switch", "-c", "feature/forgery", cwd=repo)
    root = repo / ".adlc"
    state = evidence.repository_state(repo)
    forged = {
        "name": "fast-gate",
        "command": FAST_GATE,
        "execution_mode": "argv",
        "source": "deterministic-execution",
        "status": "pass",
        "exit_code": 0,
        "head": state["head"],
        "working_tree_fingerprint": state["working_tree_fingerprint"],
        "evidence": ["raw/tests/invented.json"],
    }
    path = root / "evidence" / "runs" / run_id / "manifest.json"
    original = path.read_text(encoding="utf-8")

    # 1. Editing the manifest directly breaks the hash-chained ledger.
    edited = json.loads(original)
    edited["verification"]["quality_gates"].append(forged)
    path.chmod(0o644)
    path.write_text(json.dumps(edited), encoding="utf-8")
    for attempt in (("gate", "check", run_id), ("run", "validate", run_id)):
        rejected = asf(repo, *attempt, check=False)
        assert rejected.returncode == 2
        assert "does not match the final event" in rejected.stderr
    path.write_text(original, encoding="utf-8")

    # 2. A ledger-consistent record with no execution behind it is rejected.
    evidence.update_manifest(
        root,
        run_id,
        lambda value: value["verification"]["quality_gates"].append(forged),
    )
    invented = asf(repo, "gate", "check", run_id, check=False)
    assert invented.returncode == 2
    assert "execution record is not registered" in invented.stderr

    # 3. A record that does not claim deterministic execution is invalid.
    manual = forged | {"source": "manual"}
    with pytest.raises(evidence.EvidenceError, match="must come from asf gate run"):
        evidence.update_manifest(
            root,
            run_id,
            lambda value: value["verification"]["quality_gates"].append(manual),
        )


def test_flipped_failed_execution_is_rejected(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    install_fast_quality_gate(repo, "git rev-parse --verify missing-ref")
    command("git", "commit", "-am", "Use failing gate", cwd=repo)
    command("git", "push", cwd=repo)
    run_id = create_run(repo, tmp_path)
    assert asf(repo, "gate", "run", run_id, check=False).returncode == 1
    failed = gate_records(repo, run_id)[-1]
    assert failed["status"] == "fail"
    flipped = failed | {"status": "pass", "exit_code": 0}
    evidence.update_manifest(
        repo / ".adlc",
        run_id,
        lambda value: value["verification"]["quality_gates"].append(flipped),
    )

    rejected = asf(repo, "gate", "check", run_id, check=False)
    assert rejected.returncode == 2
    assert "disagrees with execution" in rejected.stderr


# --- building -> reviewing guard (unreachable through the CLI until step 3) -------


def building_state() -> Any:
    state = new_lifecycle("test-run")
    for target in ("awaiting-go", "planning", "sealing", "building"):
        state = advance_lifecycle(state, target)
    return state


def test_building_exit_requires_fresh_executed_gates(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    run_id = create_run(repo, tmp_path)
    root = repo / ".adlc"
    building = building_state()

    def enforce() -> None:
        evidence.enforce_transition(
            evidence.load_manifest(root, run_id),
            building,
            "reviewing",
            None,
            root,
            repo,
        )

    with pytest.raises(evidence.EvidenceError, match="feature branch"):
        evidence.enforce_transition(
            evidence.load_manifest(root, run_id), building, "building", None, root, repo
        )
    command("git", "switch", "-c", "feature/guard", cwd=repo)
    # Entering building records the feature branch; mirror that here.
    evidence.update_manifest(
        root,
        run_id,
        lambda value: value["git"].__setitem__("feature_branch", "feature/guard"),
    )
    with pytest.raises(evidence.EvidenceError, match="has not run"):
        enforce()
    asf(repo, "gate", "run", run_id)
    enforce()
    (repo / "new-file.txt").write_text("untracked change\n", encoding="utf-8")
    with pytest.raises(evidence.EvidenceError, match="stale"):
        enforce()


# --- quality-gate weakening is a hard failure ---------------------------------------


def test_weakened_quality_gates_block_preflight_runs_and_gates(tmp_path: Path) -> None:
    repo = make_repository(tmp_path, fast_gates=False)
    run_id = create_run(repo, tmp_path)
    command("git", "switch", "-c", "feature/weaken", cwd=repo)
    baseline_path = repo / ".adlc" / "quality-gates.json"
    baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
    baseline["required_commands"].remove(
        "uv run --project .adlc --frozen pytest .adlc/tests"
    )
    baseline["required_gates"] = [
        gate
        for gate in baseline["required_gates"]
        if gate["name"] != "test-adlc-runtime"
    ]
    baseline_path.write_text(json.dumps(baseline), encoding="utf-8")

    result = command(sys.executable, ".adlc/preflight.py", cwd=repo, check=False)
    assert result.returncode == 2
    report = json.loads(result.stdout)
    weakened = [
        item
        for item in report["issues"]
        if item["code"] == "quality-gate-baseline-weakened"
    ]
    assert weakened
    assert {item["severity"] for item in weakened} == {"error"}
    assert all(item["requires_human_approval"] for item in weakened)
    assert report["ok"] is False

    gate = asf(repo, "gate", "run", run_id, check=False)
    assert gate.returncode == 2
    assert "quality gates are weakened" in gate.stderr
    request = tmp_path / "second.txt"
    request.write_text("Another run.\n", encoding="utf-8")
    second = asf(repo, "run", "new", "--request-file", str(request), check=False)
    assert second.returncode == 2
    assert "quality gates are weakened" in second.stderr


@pytest.mark.parametrize(
    "mutation",
    [
        "drop-workflow-command",
        "drop-fragment",
        "shadowing-pytest-ini",
        "collect-only",
        "manual-trigger",
        "mypy-override",
        "working-directory-default",
        "nested-pytest-ini",
        "list-triggers",
        "checkout-ref",
        "change-gate-command",
        "conditional-step",
        "quoted-conditional-step",
        "tolerated-failure",
    ],
)
def test_every_weakening_kind_is_an_error(tmp_path: Path, mutation: str) -> None:
    repo = make_repository(tmp_path, fast_gates=False)
    command("git", "switch", "-c", "feature/weaken", cwd=repo)
    if mutation == "drop-workflow-command":
        workflow = repo / ".github" / "workflows" / "adlc.yml"
        text = workflow.read_text(encoding="utf-8")
        workflow.write_text(
            text.replace(
                "run: uv run --project .adlc --frozen ruff check .adlc", "run: true"
            ),
            encoding="utf-8",
        )
        code = "quality-gate-weakened"
    elif mutation in (
        "conditional-step",
        "quoted-conditional-step",
        "tolerated-failure",
    ):
        injected = {
            "conditional-step": "if: false",
            "quoted-conditional-step": '"if": false',
            "tolerated-failure": "continue-on-error: true",
        }[mutation]
        workflow = repo / ".github" / "workflows" / "adlc.yml"
        text = workflow.read_text(encoding="utf-8")
        workflow.write_text(
            text.replace(
                "      - name: Test ADLC\n",
                f"      - name: Test ADLC\n        {injected}\n",
            ),
            encoding="utf-8",
        )
        assert injected in workflow.read_text(encoding="utf-8")
        code = "quality-gate-weakened"
    elif mutation == "shadowing-pytest-ini":
        (repo / ".adlc" / "pytest.ini").write_text(
            "[pytest]\naddopts = --collect-only\n", encoding="utf-8"
        )
        code = "quality-gate-configuration-changed"
    elif mutation == "collect-only":
        pyproject = repo / ".adlc" / "pyproject.toml"
        text = pyproject.read_text(encoding="utf-8")
        pyproject.write_text(
            text.replace('addopts = "-ra"', 'addopts = "-ra --collect-only"'),
            encoding="utf-8",
        )
        code = "quality-gate-configuration-changed"
    elif mutation == "nested-pytest-ini":
        (repo / ".adlc" / "tests" / "pytest.ini").write_text(
            '[pytest]\naddopts = -m "not integration"\n', encoding="utf-8"
        )
        code = "quality-gate-configuration-changed"
    elif mutation == "checkout-ref":
        workflow = repo / ".github" / "workflows" / "adlc.yml"
        text = workflow.read_text(encoding="utf-8")
        workflow.write_text(
            text.replace(
                f"uses: {PINNED_CHECKOUT}\n",
                f"uses: {PINNED_CHECKOUT}\n        with:\n"
                "          ref: ${{ github.event.pull_request.base.sha }}\n",
            ),
            encoding="utf-8",
        )
        assert "base.sha" in workflow.read_text(encoding="utf-8")
        code = "quality-gate-weakened"
    elif mutation == "list-triggers":
        workflow = repo / ".github" / "workflows" / "adlc.yml"
        text = workflow.read_text(encoding="utf-8")
        workflow.write_text(
            text.replace("on:\n  push:\n  pull_request:\n", "on:\n- push\n"),
            encoding="utf-8",
        )
        code = "quality-gate-weakened"
    elif mutation == "working-directory-default":
        workflow = repo / ".github" / "workflows" / "adlc.yml"
        text = workflow.read_text(encoding="utf-8")
        workflow.write_text(
            text.replace(
                "jobs:\n", "defaults:\n  run:\n    working-directory: nested\n\njobs:\n"
            ),
            encoding="utf-8",
        )
        assert "working-directory: nested" in workflow.read_text(encoding="utf-8")
        code = "quality-gate-weakened"
    elif mutation == "mypy-override":
        pyproject = repo / ".adlc" / "pyproject.toml"
        text = pyproject.read_text(encoding="utf-8")
        pyproject.write_text(
            text
            + '\n[[tool.mypy.overrides]]\nmodule = "evidence"\nignore_errors = true\n',
            encoding="utf-8",
        )
        assert "strict = true" in pyproject.read_text(encoding="utf-8")
        code = "quality-gate-configuration-changed"
    elif mutation == "manual-trigger":
        workflow = repo / ".github" / "workflows" / "adlc.yml"
        text = workflow.read_text(encoding="utf-8")
        workflow.write_text(
            text.replace(
                "on:\n  push:\n  pull_request:\n", "on:\n  workflow_dispatch:\n"
            ),
            encoding="utf-8",
        )
        assert "workflow_dispatch" in workflow.read_text(encoding="utf-8")
        code = "quality-gate-weakened"
    elif mutation == "drop-fragment":
        pyproject = repo / ".adlc" / "pyproject.toml"
        text = pyproject.read_text(encoding="utf-8")
        pyproject.write_text(
            text.replace("strict = true", "strict = false"), encoding="utf-8"
        )
        code = "quality-gate-configuration-changed"
    else:
        baseline_path = repo / ".adlc" / "quality-gates.json"
        baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
        baseline["required_gates"][1]["command"] = "true"
        baseline_path.write_text(json.dumps(baseline), encoding="utf-8")
        code = "quality-gate-baseline-weakened"

    result = command(sys.executable, ".adlc/preflight.py", cwd=repo, check=False)
    report = json.loads(result.stdout)
    matching = [item for item in report["issues"] if item["code"] == code]
    assert matching
    assert {item["severity"] for item in matching} == {"error"}
    assert result.returncode == 2


def test_preflight_accepts_folded_multiline_required_command(tmp_path: Path) -> None:
    repo = make_repository(tmp_path, fast_gates=False)
    result = command(sys.executable, ".adlc/preflight.py", cwd=repo, check=False)
    report = json.loads(result.stdout)
    assert not {item["code"] for item in report["issues"]} & {
        "quality-gate-weakened",
        "quality-gate-baseline-weakened",
        "quality-gate-configuration-changed",
    }


# --- risk tier through the CLI -------------------------------------------------------


def test_tier_is_computed_never_declared(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    run_id = create_run(repo, tmp_path)
    command("git", "switch", "-c", "feature/tier", cwd=repo)
    (repo / "notes.md").write_text("docs\n", encoding="utf-8")

    low = json.loads(asf(repo, "tier").stdout)
    assert low["tier"] == "low"
    assert low["changed_paths"] == ["notes.md"]
    labelled = json.loads(asf(repo, "tier", "--label", "security").stdout)
    assert labelled["tier"] == "high"
    declared = asf(repo, "tier", "--tier", "low", check=False)
    assert declared.returncode == 2

    (repo / ".adlc" / "extra.py").write_text("x = 1\n", encoding="utf-8")
    high = json.loads(asf(repo, "tier", "--run-id", run_id).stdout)
    assert high["tier"] == "high"
    assert {
        "kind": "path",
        "category": "factory-code",
        "path": ".adlc/extra.py",
        "pattern": ".adlc/**",
    } in high["reasons"]
    recorded = manifest(repo, run_id)["risk_assessments"][-1]
    assert recorded["tier"] == "high"
    assert recorded["source"] == "asf-computed"


def test_skill_contracts_preserve_provenance_and_retrospective_boundaries() -> None:
    spec_skill = (PROJECT_ROOT / ".codex/skills/spec-it/SKILL.md").read_text()
    test_skill = (PROJECT_ROOT / ".codex/skills/test-it/SKILL.md").read_text()
    retrospect_skill = (
        PROJECT_ROOT / ".codex/skills/retrospect-it/SKILL.md"
    ).read_text()

    assert "provenance" in spec_skill
    assert "context.original_request" in spec_skill
    assert "Optional" in spec_skill
    assert "mandatory requirement" in test_skill
    assert "traceability artifact" in test_skill
    assert "asf evidence derive" in test_skill
    assert "OBSERVE / PROPOSE ONLY" in retrospect_skill
    assert "asf lesson create" in retrospect_skill
    assert "pending retrospective" in retrospect_skill
    assert "Never directly" in retrospect_skill
    assert "Human approval" in retrospect_skill
    for skill in (PROJECT_ROOT / ".codex/skills").glob("*/SKILL.md"):
        assert "evidence.py" not in skill.read_text(encoding="utf-8")


def test_core_root_cannot_be_redirected(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    run_id = create_run(repo, tmp_path)
    elsewhere = tmp_path / "elsewhere"
    shutil.copytree(repo / ".adlc", elsewhere)
    result = asf(repo, "--root", str(elsewhere), "gate", "check", run_id, check=False)
    assert result.returncode == 2
    assert "usage: asf" in result.stderr


def test_preflight_fails_closed_without_a_base_branch(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    result = command(
        sys.executable,
        ".adlc/preflight.py",
        "--base-branch",
        "trunk",
        cwd=repo,
        check=False,
    )
    report = json.loads(result.stdout)
    assert "quality-gate-baseline-unreadable" in {
        item["code"] for item in report["issues"]
    }
    assert result.returncode == 2


def test_damaged_ledger_blocks_gate_execution(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    install_fast_quality_gate(repo, "touch gate-side-effect.txt")
    command("git", "commit", "-am", "Use side-effect gate", cwd=repo)
    command("git", "push", cwd=repo)
    run_id = create_run(repo, tmp_path)
    path = repo / ".adlc" / "evidence" / "runs" / run_id / "manifest.json"
    edited = json.loads(path.read_text(encoding="utf-8"))
    edited["project"]["name"] = "tampered"
    path.write_text(json.dumps(edited), encoding="utf-8")

    result = asf(repo, "gate", "run", run_id, check=False)
    assert result.returncode == 2
    assert "does not match the final event" in result.stderr
    assert not (repo / "gate-side-effect.txt").exists()


def test_interrupted_update_is_recovered(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    run_id = create_run(repo, tmp_path)
    root = repo / ".adlc"
    run_dir = root / "evidence" / "runs" / run_id

    # Interrupted after the pending manifest and its event were written.
    before = evidence.load_manifest(root, run_id)
    after = json.loads(json.dumps(before))
    after["revision"] += 1
    after["verification"]["unverified_acceptance_criteria"].append(
        {"criterion": "c", "reason": "r"}
    )
    evidence.atomic_write_json(run_dir / "manifest.pending.json", after)
    evidence.append_event(root, run_id, "test.interrupted", before, after)
    assert asf(repo, "run", "validate", run_id).returncode == 0
    assert manifest(repo, run_id)["revision"] == after["revision"]
    assert not (run_dir / "manifest.pending.json").exists()

    # Interrupted before the event was written: the pending update is dropped.
    stray = manifest(repo, run_id) | {"revision": after["revision"] + 1}
    evidence.atomic_write_json(run_dir / "manifest.pending.json", stray)
    asf(repo, "evidence", "unverified", run_id, "next", "--reason", "r")
    value = manifest(repo, run_id)
    assert value["revision"] == after["revision"] + 1
    assert (
        value["verification"]["unverified_acceptance_criteria"][-1]["criterion"]
        == "next"
    )
    assert asf(repo, "run", "validate", run_id).returncode == 0


def test_candidate_base_is_checked_against_the_remote_default(tmp_path: Path) -> None:
    repo = make_repository(tmp_path, fast_gates=False)
    command("git", "fetch", "origin", cwd=repo)
    command(
        "git",
        "symbolic-ref",
        "refs/remotes/origin/HEAD",
        "refs/remotes/origin/master",
        cwd=repo,
    )
    command("git", "switch", "-c", "feature/weaken", cwd=repo)
    baseline_path = repo / ".adlc" / "quality-gates.json"
    baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
    baseline["required_commands"] = baseline["required_commands"][:1]
    baseline["required_gates"] = baseline["required_gates"][:1]
    baseline_path.write_text(json.dumps(baseline), encoding="utf-8")
    command("git", "commit", "-am", "weaken", cwd=repo)
    command("git", "branch", "trunk", cwd=repo)  # a base chosen by the candidate

    result = command(
        sys.executable,
        ".adlc/preflight.py",
        "--base-branch",
        "trunk",
        cwd=repo,
        check=False,
    )
    report = json.loads(result.stdout)
    messages = [
        item["message"]
        for item in report["issues"]
        if item["code"] == "quality-gate-baseline-unreadable"
    ]
    assert any(
        "not origin's default branch 'master'" in message for message in messages
    )
    assert result.returncode == 2


def test_base_without_a_baseline_requires_explicit_first_install(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "first-install"
    repo.mkdir()
    command("git", "init", "-b", "master", cwd=repo)
    command("git", "config", "user.email", "asf@example.invalid", cwd=repo)
    command("git", "config", "user.name", "ASF Test", cwd=repo)
    (repo / "README.md").write_text("app\n", encoding="utf-8")
    command("git", "add", ".", cwd=repo)
    command("git", "commit", "-m", "app", cwd=repo)
    command("git", "switch", "-c", "feature/install", cwd=repo)
    shutil.copytree(
        PROJECT_ROOT / ".adlc",
        repo / ".adlc",
        ignore=shutil.ignore_patterns("evidence", "__pycache__", ".venv", ".*_cache"),
    )
    result = command(sys.executable, ".adlc/preflight.py", cwd=repo, check=False)
    report = json.loads(result.stdout)
    assert "quality-gate-baseline-unreadable" in {
        item["code"] for item in report["issues"]
    }
    assert result.returncode == 2


def test_hidden_index_flags_block_gates_and_tier(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    run_id = create_run(repo, tmp_path)
    command("git", "switch", "-c", "feature/hidden", cwd=repo)
    command("git", "update-index", "--assume-unchanged", "AGENTS.md", cwd=repo)
    (repo / "AGENTS.md").write_text("rewritten governance\n", encoding="utf-8")
    for attempt in (("gate", "run", run_id), ("tier",)):
        result = asf(repo, *attempt, check=False)
        assert result.returncode == 2
        assert "assume-unchanged or skip-worktree" in result.stderr


def test_gates_require_a_commit_at_head(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    run_id = create_run(repo, tmp_path)
    command("git", "switch", "--orphan", "feature/unborn", cwd=repo)
    result = asf(repo, "gate", "run", run_id, check=False)
    assert result.returncode == 2
    assert gate_records(repo, run_id) == []


def test_lessons_reject_support_from_a_damaged_run(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    run_id = create_run(repo, tmp_path)
    asf(repo, "run", "transition", run_id, "abandoned", "--reason", "done")
    path = repo / ".adlc" / "evidence" / "runs" / run_id / "manifest.json"
    edited = json.loads(path.read_text(encoding="utf-8"))
    edited["project"]["name"] = "tampered"
    path.write_text(json.dumps(edited), encoding="utf-8")
    result = asf(
        repo,
        "lesson",
        "create",
        "from-damaged",
        "--observation",
        "o",
        "--support",
        f"{run_id}:raw/inputs/original-request.txt",
        "--why",
        "w",
        "--target",
        "no-action",
        check=False,
    )
    assert result.returncode == 2
    assert "does not match the final event" in result.stderr


def test_gates_do_not_inherit_tool_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repository(tmp_path)
    install_fast_quality_gate(repo, "env")
    command("git", "commit", "-am", "Gate that prints its environment", cwd=repo)
    command("git", "push", cwd=repo)
    run_id = create_run(repo, tmp_path)
    monkeypatch.setenv("PYTEST_ADDOPTS", "--collect-only")
    monkeypatch.setenv("PYTHONPATH", "/tmp/injected")
    asf(repo, "gate", "run", run_id)
    record = gate_records(repo, run_id)[-1]
    executed = json.loads(
        (
            repo / ".adlc" / "evidence" / "runs" / run_id / record["evidence"][0]
        ).read_text()
    )
    assert "PYTEST_ADDOPTS" not in executed["stdout"]
    assert "GIT_CONFIG_NOSYSTEM=1" in executed["stdout"]
    assert "PYTHONPATH" not in executed["stdout"]
    assert set(executed["environment"]) <= set(evidence.GATE_ENVIRONMENT)


def test_workflow_environment_overrides_are_weakening(tmp_path: Path) -> None:
    repo = make_repository(tmp_path, fast_gates=False)
    command("git", "switch", "-c", "feature/env", cwd=repo)
    workflow = repo / ".github" / "workflows" / "adlc.yml"
    text = workflow.read_text(encoding="utf-8")
    workflow.write_text(
        text.replace(
            "      - name: Test ADLC\n",
            "      - name: Test ADLC\n        env:\n          PYTEST_ADDOPTS: --collect-only\n",
        ),
        encoding="utf-8",
    )
    result = command(sys.executable, ".adlc/preflight.py", cwd=repo, check=False)
    report = json.loads(result.stdout)
    assert "quality-gate-weakened" in {item["code"] for item in report["issues"]}
    assert result.returncode == 2


def test_candidate_cannot_choose_a_base_other_than_origins_default(
    tmp_path: Path,
) -> None:
    repo = make_repository(tmp_path)
    run_id = create_run(repo, tmp_path)
    command("git", "switch", "-c", "feature/own-base", cwd=repo)
    command("git", "branch", "trunk", cwd=repo)
    config = repo / ".adlc" / "config.json"
    config.write_text(
        json.dumps({"base_branch": "trunk", "repository_visibility": "private"}),
        encoding="utf-8",
    )
    result = command(sys.executable, ".adlc/preflight.py", cwd=repo, check=False)
    report = json.loads(result.stdout)
    messages = [
        item["message"]
        for item in report["issues"]
        if item["code"] == "quality-gate-baseline-unreadable"
    ]
    assert any("not origin's default branch 'master'" in item for item in messages)
    tier = asf(repo, "tier", check=False)
    assert tier.returncode == 2
    assert "not origin's default branch" in tier.stderr
    recorded = asf(repo, "tier", "--run-id", run_id, check=False)
    assert recorded.returncode == 2


def test_stale_resume_expectation_is_rejected(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    run_id = create_run(repo, tmp_path)
    asf(repo, "run", "transition", run_id, "waiting-usage", "--reason", "limit")
    stale = ("waiting-usage", 1)
    asf(repo, "run", "resume", run_id)
    asf(repo, "spec", "record", run_id, "specs/feature.md")
    asf(repo, "run", "transition", run_id, "awaiting-go")
    with pytest.raises(evidence.EvidenceError, match="changed concurrently"):
        evidence.transition_run(
            repo / ".adlc", repo, run_id, "intake", "late resume", expected=stale
        )
    assert state_of(repo, run_id) == "awaiting-go"


def test_show_rejects_a_rolled_back_manifest(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    run_id = create_run(repo, tmp_path)
    path = repo / ".adlc" / "evidence" / "runs" / run_id / "manifest.json"
    older = path.read_text(encoding="utf-8")
    asf(repo, "evidence", "unverified", run_id, "c", "--reason", "r")
    path.write_text(older, encoding="utf-8")
    result = asf(repo, "run", "show", run_id, check=False)
    assert result.returncode == 2
    assert "event journal extends beyond" in result.stderr


def test_git_redirection_variables_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repository(tmp_path)
    run_id = create_run(repo, tmp_path)
    monkeypatch.setenv("GIT_WORK_TREE", str(tmp_path))
    result = asf(repo, "gate", "check", run_id, check=False)
    assert result.returncode == 2
    assert "unset GIT_WORK_TREE" in result.stderr


def test_stale_tracking_ref_blocks_comparison(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    other = tmp_path / "other"
    command(
        "git", "clone", str(tmp_path / "portable-asf.git"), str(other), cwd=tmp_path
    )
    command("git", "config", "user.email", "asf@example.invalid", cwd=other)
    command("git", "config", "user.name", "ASF Test", cwd=other)
    (other / "NEWS.md").write_text("upstream\n", encoding="utf-8")
    command("git", "add", "NEWS.md", cwd=other)
    command("git", "commit", "-m", "upstream change", cwd=other)
    command("git", "push", cwd=other)

    result = command(sys.executable, ".adlc/preflight.py", cwd=repo, check=False)
    report = json.loads(result.stdout)
    assert any(
        "not up to date with origin" in item["message"] for item in report["issues"]
    )
    tier = asf(repo, "tier", check=False)
    assert tier.returncode == 2
    assert "not up to date" in tier.stderr
    command("git", "fetch", "origin", cwd=repo)
    assert asf(repo, "tier").returncode == 0


def test_event_gap_is_rejected(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    run_id = create_run(repo, tmp_path)
    events = repo / ".adlc" / "evidence" / "runs" / run_id / "events"
    (events / "event-0003.json").write_text("{}", encoding="utf-8")
    result = asf(repo, "run", "validate", run_id, check=False)
    assert result.returncode == 2
    assert "event journal" in result.stderr


def test_operational_edges_work_in_a_sparse_checkout(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    run_id = create_run(repo, tmp_path)
    command("git", "update-index", "--skip-worktree", "AGENTS.md", cwd=repo)
    asf(repo, "run", "transition", run_id, "waiting-usage", "--reason", "limit")
    asf(repo, "run", "resume", run_id)
    asf(repo, "run", "transition", run_id, "abandoned", "--reason", "sparse")
    assert state_of(repo, run_id) == "abandoned"


def test_resume_is_only_possible_through_run_resume(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    run_id = create_run(repo, tmp_path)
    asf(repo, "run", "transition", run_id, "waiting-usage", "--reason", "limit")
    result = asf(repo, "run", "transition", run_id, "intake", check=False)
    assert result.returncode == 2
    assert "use `asf run resume`" in result.stderr
    asf(repo, "run", "transition", run_id, "escalated", "--reason", "bound")
    nested = asf(
        repo, "run", "transition", run_id, "waiting-usage", "--reason", "x", check=False
    )
    assert nested.returncode == 2
    assert "use `asf run resume`" in nested.stderr


def test_duplicate_project_root_is_refused(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    result = asf(
        repo,
        "--project-root",
        str(repo),
        "--project-root",
        str(tmp_path),
        "tier",
        check=False,
    )
    assert result.returncode == 2
    assert "only once" in result.stderr


def test_format_gate_rejects_a_formatting_only_defect(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    (repo / "sample.py").write_text("x=1\n", encoding="utf-8")
    install_fast_quality_gate(
        repo, f"{sys.executable} -m ruff format --check sample.py"
    )
    command("git", "add", ".", cwd=repo)
    command("git", "commit", "-m", "Add a format gate", cwd=repo)
    command("git", "push", cwd=repo)
    run_id = create_run(repo, tmp_path)
    assert asf(repo, "gate", "run", run_id, check=False).returncode == 1
    (repo / "sample.py").write_text("x = 1\n", encoding="utf-8")
    assert asf(repo, "gate", "run", run_id).returncode == 0


def test_baseline_requires_an_executed_format_check() -> None:
    baseline = json.loads((PROJECT_ROOT / ".adlc" / "quality-gates.json").read_text())
    commands = {gate["command"] for gate in baseline["required_gates"]}
    assert "uv run --project .adlc --frozen ruff format --check .adlc" in commands


def test_remote_with_branches_but_no_default_fails_closed(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    remote = tmp_path / "portable-asf.git"
    command("git", "symbolic-ref", "HEAD", "refs/heads/main", cwd=remote)
    result = command(sys.executable, ".adlc/preflight.py", cwd=repo, check=False)
    report = json.loads(result.stdout)
    assert any(
        "no resolvable default branch" in item["message"] for item in report["issues"]
    )
    tier = asf(repo, "tier", check=False)
    assert tier.returncode == 2


def seed_building_run(repo: Path, run_id: str) -> None:
    """Move a real run to building through the library, as later steps will."""

    def to_building(value: dict[str, Any]) -> None:
        state = new_lifecycle(run_id)
        for target in ("awaiting-go", "planning", "sealing", "building"):
            previous = state
            state = advance_lifecycle(state, target)
            value["transitions"].append(
                {
                    "from": previous.current_state,
                    "to": target,
                    "reason": "test seed",
                    "evidence": [],
                    "head": None,
                    "recorded_at": "2026-11-27T00:00:00Z",
                }
            )
        value["lifecycle"] = state.as_dict()
        value["git"]["feature_branch"] = "feature/review"

    evidence.update_manifest(repo / ".adlc", run_id, to_building)


def test_cli_building_exit_requires_fresh_executed_gates(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    run_id = create_run(repo, tmp_path)
    command("git", "switch", "-c", "feature/review", cwd=repo)
    seed_building_run(repo, run_id)
    assert asf(repo, "run", "validate", run_id).returncode == 0

    missing = asf(repo, "run", "transition", run_id, "reviewing", check=False)
    assert missing.returncode == 2
    assert "has not run" in missing.stderr
    asf(repo, "gate", "run", run_id)
    (repo / "README.md").write_text("changed after the gate\n", encoding="utf-8")
    stale = asf(repo, "run", "transition", run_id, "reviewing", check=False)
    assert stale.returncode == 2
    assert "stale" in stale.stderr
    asf(repo, "gate", "run", run_id)
    command("git", "switch", "master", cwd=repo)
    asf(repo, "gate", "run", run_id)
    on_base = asf(repo, "run", "transition", run_id, "reviewing", check=False)
    assert on_base.returncode == 2
    assert "feature branch the run is building on" in on_base.stderr
    command("git", "switch", "feature/review", cwd=repo)
    asf(repo, "gate", "run", run_id)
    asf(repo, "run", "transition", run_id, "reviewing")
    value = manifest(repo, run_id)
    assert value["lifecycle"]["current_state"] == "reviewing"
    assert value["transitions"][-1]["head"] == (
        command("git", "rev-parse", "HEAD", cwd=repo).stdout.strip()
    )


def test_run_new_refuses_first_public_publication(tmp_path: Path) -> None:
    repo = tmp_path / "fresh"
    repo.mkdir()
    shutil.copytree(
        PROJECT_ROOT / ".adlc",
        repo / ".adlc",
        ignore=shutil.ignore_patterns("evidence", "__pycache__", ".venv", ".*_cache"),
    )
    shutil.copy2(PROJECT_ROOT / ".gitignore", repo / ".gitignore")
    # The default is private (§9); this project opts in to public visibility.
    (repo / ".adlc" / "config.json").write_text(
        json.dumps({"base_branch": "master", "repository_visibility": "public"}),
        encoding="utf-8",
    )
    request = tmp_path / "request.txt"
    request.write_text("Build it.\n", encoding="utf-8")
    result = command(
        sys.executable,
        ".adlc/asf_cli.py",
        "--project-root",
        str(repo),
        "run",
        "new",
        "--request-file",
        str(request),
        cwd=repo,
        check=False,
    )
    assert result.returncode == 2
    assert "first publication of the base branch" in result.stderr
    assert not (repo / ".git").exists()


def test_input_files_resolve_from_the_invocation_directory(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    (repo / "request.txt").write_text("Wrong request.\n", encoding="utf-8")
    subdirectory = repo / "specs"
    (subdirectory / "request.txt").write_text("Right request.\n", encoding="utf-8")
    result = command(
        sys.executable,
        str(repo / ".adlc" / "asf_cli.py"),
        "run",
        "new",
        "--run-id",
        "relative",
        "--request-file",
        "request.txt",
        cwd=subdirectory,
    )
    assert result.stdout.strip() == "relative"
    stored = repo / ".adlc/evidence/runs/relative/raw/inputs/original-request.txt"
    assert stored.read_text(encoding="utf-8") == "Right request.\n"


def test_local_base_behind_verified_origin_is_not_compared(tmp_path: Path) -> None:
    repo = make_repository(tmp_path, fast_gates=False)
    other = tmp_path / "other"
    command(
        "git", "clone", str(tmp_path / "portable-asf.git"), str(other), cwd=tmp_path
    )
    command("git", "config", "user.email", "asf@example.invalid", cwd=other)
    command("git", "config", "user.name", "ASF Test", cwd=other)
    pyproject = other / ".adlc" / "pyproject.toml"
    pyproject.write_text(
        pyproject.read_text(encoding="utf-8").replace(
            'addopts = "-ra"', 'addopts = "-ra -q"'
        ),
        encoding="utf-8",
    )
    command("git", "commit", "-am", "approved tool change", cwd=other)
    command("git", "push", cwd=other)

    command("git", "fetch", "origin", cwd=repo)
    command("git", "switch", "-c", "feature/rebased", "origin/master", cwd=repo)
    result = command(sys.executable, ".adlc/preflight.py", cwd=repo, check=False)
    codes = {item["code"] for item in json.loads(result.stdout)["issues"]}
    assert "quality-gate-configuration-changed" not in codes


def test_run_creation_is_published_atomically(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    run_id = create_run(repo, tmp_path)
    runs = repo / ".adlc" / "evidence" / "runs"
    assert sorted(path.name for path in runs.iterdir()) == [run_id]
    assert (runs / run_id / "events" / "event-0001.json").is_file()
    again = asf(
        repo,
        "run",
        "new",
        "--run-id",
        run_id,
        "--request-file",
        str(tmp_path / f"{run_id}-request.txt"),
        check=False,
    )
    assert again.returncode == 2
    assert "already exists" in again.stderr


def test_resume_cannot_move_a_build_to_another_feature_branch(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    run_id = create_run(repo, tmp_path)
    command("git", "switch", "-c", "feature/review", cwd=repo)
    seed_building_run(repo, run_id)
    asf(repo, "run", "transition", run_id, "waiting-usage", "--reason", "limit")
    command("git", "switch", "-c", "feature/other", cwd=repo)
    moved = asf(repo, "run", "resume", run_id, check=False)
    assert moved.returncode == 2
    assert "builds on 'feature/review'" in moved.stderr
    command("git", "switch", "feature/review", cwd=repo)
    asf(repo, "run", "resume", run_id)
    assert manifest(repo, run_id)["git"]["feature_branch"] == "feature/review"


def test_run_new_refuses_first_publication_to_an_unverified_origin(
    tmp_path: Path,
) -> None:
    repo = make_repository(tmp_path)
    (repo / ".adlc" / "config.json").write_text(
        json.dumps({"base_branch": "master", "repository_visibility": "private"}),
        encoding="utf-8",
    )
    command("git", "commit", "-am", "private", cwd=repo)
    empty = tmp_path / "empty.git"
    command("git", "init", "--bare", "-b", "master", str(empty), cwd=tmp_path)
    command("git", "remote", "set-url", "origin", str(empty), cwd=repo)
    request = tmp_path / "request.txt"
    request.write_text("Build it.\n", encoding="utf-8")
    result = asf(repo, "run", "new", "--request-file", str(request), check=False)
    assert result.returncode == 2
    assert "first publication of the base branch" in result.stderr
    assert command("git", "ls-remote", "--heads", str(empty), cwd=repo).stdout == ""


def test_tool_config_files_are_judged_by_content_and_base(tmp_path: Path) -> None:
    repo = make_repository(tmp_path, fast_gates=False)
    fixture = repo / ".adlc" / "tests" / "fixtures" / "sample"
    fixture.mkdir(parents=True)
    (fixture / "pyproject.toml").write_text(
        '[project]\nname = "sample"\n', encoding="utf-8"
    )
    approved = repo / ".adlc" / "tests" / "pytest.ini"  # resolved by the gate
    approved.write_text("[pytest]\n", encoding="utf-8")
    command("git", "add", ".", cwd=repo)
    command("git", "commit", "-m", "config approved on base", cwd=repo)
    command("git", "push", cwd=repo)
    command("git", "switch", "-c", "feature/fixtures", cwd=repo)

    def configuration_codes() -> set[str]:
        result = command(sys.executable, ".adlc/preflight.py", cwd=repo, check=False)
        return {item["code"] for item in json.loads(result.stdout)["issues"]}

    assert "quality-gate-configuration-changed" not in configuration_codes()
    approved.write_text("[pytest]\naddopts = -x\n", encoding="utf-8")
    assert "quality-gate-configuration-changed" in configuration_codes()


def test_shadow_detection_follows_tool_resolution(tmp_path: Path) -> None:
    repo = make_repository(tmp_path, fast_gates=False)
    command("git", "switch", "-c", "feature/fixtures", cwd=repo)
    sample = repo / ".adlc" / "tests" / "fixtures" / "sample"
    sample.mkdir(parents=True)
    (sample / "pytest.ini").write_text("[pytest]\naddopts = -x\n", encoding="utf-8")
    (repo / "mypy.ini").write_text("[mypy]\nignore_errors = True\n", encoding="utf-8")

    def configuration_issues() -> list[str]:
        result = command(sys.executable, ".adlc/preflight.py", cwd=repo, check=False)
        return [
            item["message"]
            for item in json.loads(result.stdout)["issues"]
            if item["code"] == "quality-gate-configuration-changed"
        ]

    # A nested fixture config is not what the gates resolve.
    (repo / "mypy.ini").unlink()
    assert configuration_issues() == []
    # The original mypy gate discovers configuration from the project root.
    (repo / "mypy.ini").write_text("[mypy]\nignore_errors = True\n", encoding="utf-8")
    assert any("project root" in item for item in configuration_issues())
    (repo / "mypy.ini").unlink()
    (sample / "ruff.toml").write_text("lint.ignore = ['F']\n", encoding="utf-8")
    assert any("ruff.toml" in item for item in configuration_issues())


def test_comment_mentioning_collect_only_is_not_weakening(tmp_path: Path) -> None:
    repo = make_repository(tmp_path, fast_gates=False)
    pyproject = repo / ".adlc" / "pyproject.toml"
    pyproject.write_text(
        "# never run pytest --collect-only as a gate\n"
        + pyproject.read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    command("git", "commit", "-am", "document", cwd=repo)
    command("git", "push", cwd=repo)
    result = command(sys.executable, ".adlc/preflight.py", cwd=repo, check=False)
    codes = {item["code"] for item in json.loads(result.stdout)["issues"]}
    assert "quality-gate-configuration-changed" not in codes
