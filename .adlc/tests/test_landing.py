"""`asf land` and the retrospective record (§6.1 stage 7, §15.6)."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT / ".adlc"))

from test_adlc import asf, asf_with_terminal, command, manifest, state_of  # noqa: E402
from test_review import STRONG, building_run, findings, review, to_landing  # noqa: E402

FAKE_GH = """#!{python}
import os, sys
state = os.environ["FAKE_GH_DIR"]
with open(os.path.join(state, "calls.log"), "a") as log:
    log.write(" ".join(sys.argv[1:]) + "\\n")
if sys.argv[1:3] == ["pr", "view"]:
    print(open(os.path.join(state, "pr.json")).read())
elif sys.argv[1:3] != ["pr", "merge"]:
    sys.exit(1)
"""


@pytest.fixture
def fake_gh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "fake-gh"
    (directory / "bin").mkdir(parents=True)
    gh = directory / "bin" / "gh"
    gh.write_text(FAKE_GH.format(python=sys.executable), encoding="utf-8")
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{directory / 'bin'}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_GH_DIR", str(directory))
    return directory


def pull_request(fake_gh: Path, head: str, conclusion: str) -> None:
    (fake_gh / "pr.json").write_text(
        json.dumps(
            {
                "number": 7,
                "url": "https://github.example/o/r/pull/7",
                "state": "OPEN",
                "headRefOid": head,
                "baseRefName": "master",
                "statusCheckRollup": [{"name": "ci", "conclusion": conclusion}],
            }
        ),
        encoding="utf-8",
    )


def test_land_merges_only_green_attested_work_after_human_confirmation(
    tmp_path: Path, fake_gh: Path
) -> None:
    repo, run_id = building_run(tmp_path)
    review(repo, run_id, STRONG, findings(tmp_path), "--implementer", "claude")
    to_landing(repo, run_id, tmp_path)
    manual = asf(repo, "run", "transition", run_id, "landed", check=False)
    assert "only through `asf land`" in manual.stderr

    head = command("git", "rev-parse", "HEAD", cwd=repo).stdout.strip()
    pull_request(fake_gh, head, "SUCCESS")
    unsigned = asf(repo, "land", run_id, check=False)
    assert "run `asf keys init`" in unsigned.stderr
    asf(repo, "keys", "init")
    pull_request(fake_gh, head, "")
    pending = asf(repo, "land", run_id, check=False)
    assert pending.returncode == 2
    assert "CI check ci is pending" in pending.stderr
    pull_request(fake_gh, head, "SUCCESS")
    no_terminal = asf(repo, "land", run_id, check=False)
    assert "interactive terminal" in no_terminal.stderr
    assert "pr merge" not in (fake_gh / "calls.log").read_text()

    status, output = asf_with_terminal(repo, "land", run_id)
    assert status == 0, output
    assert (
        f"pr merge 7 --merge --match-head-commit {head}"
        in (fake_gh / "calls.log").read_text()
    )
    value = manifest(repo, run_id)
    assert value["lifecycle"]["current_state"] == "landed"
    attested = value["attestation"]
    assert (attested["head"], attested["tier"], attested["ci"]) == (head, "low", ["ci"])
    assert attested["merge"]["actor"] == "human"
    note = command(
        "git", "notes", "--ref", "refs/notes/asf-attestations", "show", head, cwd=repo
    ).stdout
    assert json.loads(note)["attestation"]["head"] == head

    asf(repo, "run", "transition", run_id, "learning")
    early = asf(repo, "run", "transition", run_id, "closed", check=False)
    assert "record the retrospective first" in early.stderr
    lessons = tmp_path / "lessons.json"
    lessons.write_text(
        json.dumps(
            [
                {
                    "failure": "review found a P1",
                    "root_cause": "missing edge-case test",
                    "fix": "added the test",
                    "suggestion": {"kind": "test", "text": "test empty input"},
                }
            ]
        ),
        encoding="utf-8",
    )
    asf(repo, "retro", "record", run_id, "--lessons", str(lessons))
    again = asf(repo, "retro", "record", run_id, "--none", "x", check=False)
    assert "already recorded" in again.stderr
    asf(repo, "run", "transition", run_id, "closed")
    assert state_of(repo, run_id) == "closed"
    ledger = repo / ".adlc" / "evidence" / "lessons.jsonl"
    (line,) = ledger.read_text(encoding="utf-8").splitlines()
    assert json.loads(line)["run_id"] == run_id
