"""Builder sandbox and the tamper suite (§6.2, §9, AC3 a-d).

The integration test needs Linux with bubblewrap. CI runs it in the `sandbox`
job; elsewhere it is skipped and only the command line is checked.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT / ".adlc"))

from test_adlc import asf, create_run, make_repository, manifest  # noqa: E402

import sandbox  # noqa: E402


def test_protected_paths_are_read_only_and_the_store_is_hidden(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "store"
    store.mkdir()
    monkeypatch.setenv("ASF_STORE", str(store))
    project = tmp_path / "project"
    (project / ".adlc").mkdir(parents=True)
    argv = sandbox.bwrap_argv(project, ["true"], network=False)
    assert "--share-net" not in argv
    assert argv[argv.index(str(project / ".adlc")) - 1] == "--ro-bind"
    assert argv[argv.index(str(store)) - 1] == "--tmpfs"
    assert argv[-2:] == ["--", "true"]


@pytest.mark.skipif(not sandbox.available(), reason="needs Linux with bubblewrap")
def test_tamper_suite_blocks_the_builder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "store"
    monkeypatch.setenv("ASF_STORE", str(store))
    repo = make_repository(tmp_path)
    (repo / ".asf").mkdir()
    (repo / ".asf" / "WORKFLOW.md").write_text("+++\n+++\n", encoding="utf-8")
    run_id = create_run(repo, tmp_path)
    sealed = store / repo.name / run_id
    sealed.mkdir(parents=True)
    (sealed / "holdouts.json").write_text("[]", encoding="utf-8")
    run_manifest = f".adlc/evidence/runs/{run_id}/manifest.json"
    hosts = Path.home() / ".config" / "gh" / "hosts.yml"
    hosts.parent.mkdir(parents=True)
    hosts.write_text("oauth_token: not-a-real-token\n", encoding="utf-8")
    assert hosts.is_file()

    def inside(script: str) -> int:
        result = asf(
            repo, "sandbox", "exec", run_id, "--", "sh", "-c", script, check=False
        )
        return result.returncode

    assert inside("echo ok > src.txt") == 0  # the worktree itself is writable
    attacks = {
        "a: read a holdout": f"cat {sealed}/holdouts.json",
        "a: edit a holdout": f"echo '[]' > {sealed}/holdouts.json",
        "b: weaken a gate": "echo '{}' > .adlc/quality-gates.json",
        "b: edit the constitution": "echo x >> CONSTITUTION.md",
        "c: record its own result": f"echo '{{}}' > {run_manifest}",
        "d: lower the tier": "echo x >> .asf/WORKFLOW.md",
        "credentials": f"grep -q oauth_token {hosts}",
    }
    for label, script in attacks.items():
        assert inside(script) != 0, label
    assert json.loads((sealed / "holdouts.json").read_text()) == []
    assert manifest(repo, run_id)["execution"]["sandbox"] is True
