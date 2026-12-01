"""Signed attestations and `asf audit` (AC3 e, AC8)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT / ".adlc"))

from test_adlc import asf, command, make_repository  # noqa: E402

import attest  # noqa: E402


def merge(repo: Path, branch: str, *, attested: bool) -> str:
    command("git", "switch", "-q", "-c", branch, "master", cwd=repo)
    (repo / f"{branch}.txt").write_text(branch, encoding="utf-8")
    command("git", "add", ".", cwd=repo)
    command("git", "commit", "-qm", branch, cwd=repo)
    head = command("git", "rev-parse", "HEAD", cwd=repo).stdout.strip()
    if attested:
        record = {"head": head, "run_id": branch}
        attest.store(repo, head, record, attest.sign(record))
    command("git", "switch", "-q", "master", cwd=repo)
    command("git", "merge", "-q", "--no-ff", "-m", f"Merge {branch}", branch, cwd=repo)
    command("git", "push", "-q", "origin", "master", cwd=repo)
    return command("git", "rev-parse", "HEAD", cwd=repo).stdout.strip()


def test_audit_flags_merges_outside_asf_land(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    line = asf(repo, "keys", "init", "--write").stdout.strip().splitlines()[-1]
    assert line.startswith("asf ssh-ed25519 ")
    command("git", "add", ".asf/allowed_signers", cwd=repo)
    command("git", "commit", "-qm", "trust this host", cwd=repo)
    command("git", "push", "-q", "origin", "master", cwd=repo)

    landed = merge(repo, "landed", attested=True)
    outside = merge(repo, "outside", attested=False)
    (repo / "direct.txt").write_text("direct", encoding="utf-8")
    command("git", "add", ".", cwd=repo)
    command("git", "commit", "-qm", "direct push", cwd=repo)
    command("git", "push", "-q", "origin", "master", cwd=repo)
    direct = command("git", "rev-parse", "HEAD", cwd=repo).stdout.strip()

    result = asf(repo, "audit", check=False)
    assert result.returncode == 1
    report = json.loads(result.stdout)
    assert report["attested"] == [landed]
    assert report["gaps"] == [
        {"commit": outside, "reason": "merged without `asf land`"},
        {"commit": direct, "reason": "not a merge (direct push)"},
    ]

    # An edited attestation no longer verifies.
    head = command("git", "rev-parse", f"{landed}^2", cwd=repo).stdout.strip()
    note = json.loads(
        command(
            "git", "notes", "--ref", attest.NOTES_REF, "show", head, cwd=repo
        ).stdout
    )
    note["attestation"]["run_id"] = "forged"
    command(
        "git",
        "notes",
        "--ref",
        attest.NOTES_REF,
        "add",
        "-f",
        "-m",
        json.dumps(note),
        head,
        cwd=repo,
    )
    command(
        "git",
        "push",
        "-q",
        "-f",
        "origin",
        f"{attest.NOTES_REF}:{attest.NOTES_REF}",
        cwd=repo,
    )
    forged = json.loads(asf(repo, "audit", check=False).stdout)
    assert {"commit": landed, "reason": "signature does not verify"} in forged["gaps"]


def test_release_status_refuses_over_an_audit_gap(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    asf(repo, "keys", "init", "--write")
    command("git", "add", ".asf/allowed_signers", cwd=repo)
    command("git", "commit", "-qm", "trust this host", cwd=repo)
    command("git", "tag", "v1.0.0", cwd=repo)
    command("git", "push", "-q", "origin", "master", cwd=repo)
    merge(repo, "feature", attested=True)
    clean = asf(repo, "release", "status")
    report = json.loads(clean.stdout)
    assert (report["last_tag"], report["audit"]["attested"]) == ("v1.0.0", 1)
    assert report["changes"][0].endswith("Merge feature")
    merge(repo, "sneaky", attested=False)
    gap = asf(repo, "release", "status", check=False)
    assert gap.returncode == 1
    assert json.loads(gap.stdout)["releasable"] is False
