"""Pinned external skills: the offline lock check (specification §15.3)."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT / ".adlc"))

from test_adlc import asf, command, create_run, make_repository  # noqa: E402

from external_skills import LOCK_FILE, lock_issues  # noqa: E402

COMMIT = "0123456789abcdef0123456789abcdef01234567"
VENDORED = {
    "SKILL.md": b"---\nname: demo\ndescription: Demo skill.\n---\n\nBody.\n",
    "reference/a.md": b"A\n",
    "run.sh": b"#!/bin/sh\necho run\n",
    "UPSTREAM-LICENSE": b"Apache License 2.0\n",
    "UPSTREAM-NOTICE": b"Notice.\n",
}


def write_vendored(project: Path) -> Path:
    """A vendored skill and its lock, as `asf skills vendor` writes them."""
    directory = project / "skills" / "external" / "demo"
    for relative, content in VENDORED.items():
        (directory / relative).parent.mkdir(parents=True, exist_ok=True)
        (directory / relative).write_bytes(content)
        (directory / relative).chmod(0o755 if relative == "run.sh" else 0o644)
    lock = {
        "schema_version": "1.0",
        "skills": [
            {
                "name": "demo",
                "repository": "https://example.invalid/upstream.git",
                "commit": COMMIT,
                "source_path": "skills/demo",
                "license": {
                    "spdx": "Apache-2.0",
                    "sources": ["LICENSE", "NOTICE"],
                    "files": ["UPSTREAM-LICENSE", "UPSTREAM-NOTICE"],
                },
                "files": {
                    key: hashlib.sha256(value).hexdigest()
                    for key, value in VENDORED.items()
                },
                "executable": ["run.sh"],
            }
        ],
    }
    (project / LOCK_FILE).write_text(json.dumps(lock), encoding="utf-8")
    return directory


def edit_lock(project: Path, **changes: object) -> None:
    path = project / LOCK_FILE
    lock = json.loads(path.read_text())
    lock["skills"][0].update(changes)
    path.write_text(json.dumps(lock), encoding="utf-8")


def test_a_pinned_licensed_unmodified_skill_verifies(tmp_path: Path) -> None:
    directory = write_vendored(tmp_path)
    assert lock_issues(tmp_path) == []
    for mode in (0o644, 0o645):  # Git needs the owner-execute bit
        (directory / "run.sh").chmod(mode)
        assert lock_issues(tmp_path) == [
            "demo: vendored file mode differs from the lock: run.sh"
        ]
    (directory / "run.sh").chmod(0o000)
    assert lock_issues(tmp_path)[0].startswith("demo: vendored file unreadable: run.sh")
    (directory / "run.sh").chmod(0o755)


@pytest.mark.parametrize("reference", ["main", "HEAD", "v1.0", "89dd7ea", None])
def test_floating_references_are_errors(tmp_path: Path, reference: object) -> None:
    write_vendored(tmp_path)
    edit_lock(tmp_path, commit=reference)
    assert any("floating reference" in item for item in lock_issues(tmp_path))


def test_drift_from_the_lock_is_reported(tmp_path: Path) -> None:
    vendored = write_vendored(tmp_path)
    (vendored / "SKILL.md").write_text("tampered\n", encoding="utf-8")
    (vendored / "extra.md").write_text("unlocked\n", encoding="utf-8")
    (vendored / "reference" / "a.md").unlink()
    (tmp_path / "skills" / "external" / "stray").mkdir()
    issues = lock_issues(tmp_path)
    assert "demo: vendored file differs from the lock: SKILL.md" in issues
    assert "demo: file not in the lock: extra.md" in issues
    assert "demo: vendored file missing: reference/a.md" in issues
    assert "skills/external/stray is not in the lock" in issues


@pytest.mark.parametrize(
    "licence",
    [
        {"spdx": "", "sources": [], "files": []},
        {"sources": [], "files": []},
        {"spdx": None, "sources": ["LICENSE"], "files": [{"not": "a name"}]},
        {"sources": [], "files": ["SKILL.md"]},
    ],
)
def test_licence_must_be_recorded_and_vendored(
    tmp_path: Path, licence: dict[str, object]
) -> None:
    write_vendored(tmp_path)
    edit_lock(tmp_path, license=licence)
    issues = lock_issues(tmp_path)
    assert "demo: licence must record an SPDX identifier" in issues
    assert "demo: the licence files must be vendored and locked" in issues


def test_malformed_or_missing_locks_are_reported_not_raised(tmp_path: Path) -> None:
    (tmp_path / "skills" / "external" / "demo").mkdir(parents=True)
    assert lock_issues(tmp_path) == [f"skills/external/ exists without {LOCK_FILE}"]
    for content in (b"{not json", b"\xff\xfe", b"[]"):
        (tmp_path / LOCK_FILE).write_bytes(content)
        assert lock_issues(tmp_path)
    write_vendored(tmp_path)
    edit_lock(tmp_path, executable=[{"not": "a path"}])
    assert lock_issues(tmp_path) == ["demo: executable must list vendored files"]
    edit_lock(tmp_path, files={"SKILL.md": "not-a-digest"})
    assert lock_issues(tmp_path) == ["demo: files must map vendored paths to SHA-256"]


def test_a_pin_must_keep_its_skill_manifest(tmp_path: Path) -> None:
    directory = write_vendored(tmp_path)
    (directory / "SKILL.md").unlink()
    lock = json.loads((tmp_path / LOCK_FILE).read_text())
    del lock["skills"][0]["files"]["SKILL.md"]
    (tmp_path / LOCK_FILE).write_text(json.dumps(lock), encoding="utf-8")
    assert lock_issues(tmp_path) == ["demo: SKILL.md must be vendored and locked"]


def test_an_unreadable_vendor_root_is_reported(tmp_path: Path) -> None:
    write_vendored(tmp_path)
    root = tmp_path / "skills" / "external"
    root.chmod(0o300)  # traversable but not listable
    try:
        assert lock_issues(tmp_path)[0].startswith("skills/external cannot be read")
    finally:
        root.chmod(0o755)


def test_symlinked_vendored_content_is_rejected(tmp_path: Path) -> None:
    project = tmp_path / "project"
    directory = write_vendored(project)
    outside = tmp_path / "outside-demo"
    directory.rename(outside)
    directory.symlink_to(outside, target_is_directory=True)
    assert lock_issues(project) == ["demo: skills/external/demo must not be a symlink"]
    directory.unlink()
    outside.rename(directory)
    lock = project / LOCK_FILE
    lock.rename(tmp_path / "lock.json")
    lock.symlink_to(tmp_path / "lock.json")
    assert lock_issues(project) == [f"{LOCK_FILE} must not be a symlink"]


def test_unpinned_external_skill_is_a_hard_preflight_error(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    run_id = create_run(repo, tmp_path)
    command("git", "switch", "-c", "feature/skills", cwd=repo)
    write_vendored(repo)
    assert asf(repo, "skills", "verify").returncode == 0
    assert asf(repo, "gate", "run", run_id).returncode == 0

    edit_lock(repo, commit="main")
    verify = asf(repo, "skills", "verify", check=False)
    assert verify.returncode == 1
    assert "floating reference 'main'" in verify.stderr
    blocked = asf(repo, "gate", "run", run_id, check=False)
    assert blocked.returncode == 2
    assert "external skill: demo: floating reference" in blocked.stderr

    # Once a pin is on the base, removing it needs approval on the base.
    edit_lock(repo, commit=COMMIT)
    command("git", "add", "skills", cwd=repo)
    command("git", "commit", "-qm", "pin demo", cwd=repo)
    command("git", "push", "-q", "origin", "HEAD:master", cwd=repo)
    command("git", "fetch", "-q", "origin", cwd=repo)
    command("git", "rm", "-rq", "skills", cwd=repo)
    removed = asf(repo, "gate", "run", run_id, check=False)
    assert removed.returncode == 2
    assert "pin demo of refs/remotes/origin/master was removed" in removed.stderr
    standalone = asf(repo, "skills", "verify", check=False)
    assert standalone.returncode == 1
    assert "pin demo of refs/remotes/origin/master was removed" in standalone.stderr
    command("git", "reset", "-q", "--hard", "HEAD", cwd=repo)

    # A floating pin staged for the next commit is caught even when the
    # working-tree lock is valid.
    edit_lock(repo, commit="main")
    command("git", "add", LOCK_FILE, cwd=repo)
    edit_lock(repo, commit=COMMIT)
    staged = asf(repo, "skills", "verify", check=False)
    assert staged.returncode == 1
    assert "staged lock: demo: floating reference 'main'" in staged.stderr
