"""Signed attestations and ``asf audit`` (specification §6.1 stage 7, §6.4, AC8).

``asf land`` signs each attestation with the host's SSH key
(``~/.asf/keys/attest``, made by ``asf keys init``) and attaches it as a Git note
on the pull request's head commit (``refs/notes/asf-attestations``), pushed to
``origin`` before the merge. The project lists the trusted keys in
``.asf/allowed_signers``, one ``asf <public key>`` line per landing host.

``asf audit`` walks the base branch's first-parent history from the commit that
introduced ``.asf/allowed_signers``. Every merge must carry, on its merged head,
a note whose signature verifies against the allowed signers on the base and
whose attestation names that head. Anything else is a gap: a direct push, a
merge made outside ``asf land`` (AC3 e), or an edited attestation.
"""

from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path
from typing import Any

NOTES_REF = "refs/notes/asf-attestations"
NAMESPACE = "asf-attestation"
PRINCIPAL = "asf"
ALLOWED_SIGNERS = ".asf/allowed_signers"


class AttestError(RuntimeError):
    """An attestation cannot be signed, stored or verified."""


def key_path() -> Path:
    return Path.home() / ".asf" / "keys" / "attest"


def _run(*command: str, cwd: Path | None = None, data: bytes | None = None) -> bytes:
    result = subprocess.run(
        command, cwd=cwd, input=data, capture_output=True, timeout=60, check=False
    )
    if result.returncode != 0:
        raise AttestError(
            f"{' '.join(command[:3])} failed: {result.stderr.decode(errors='replace')}"
        )
    return result.stdout


def init_key() -> str:
    """Create the signing key if needed; return its allowed_signers line."""
    key = key_path()
    if not key.is_file():
        key.parent.mkdir(parents=True, exist_ok=True)
        key.parent.chmod(0o700)
        _run("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "asf", "-f", str(key))
    public = key.with_suffix(".pub").read_text(encoding="utf-8").split()
    return f"{PRINCIPAL} {public[0]} {public[1]}"


def payload(record: dict[str, Any]) -> bytes:
    return json.dumps(record, sort_keys=True, separators=(",", ":")).encode("utf-8")


def sign(record: dict[str, Any]) -> str:
    if not key_path().is_file():
        raise AttestError("no attestation key; run `asf keys init` first")
    with tempfile.TemporaryDirectory(prefix="asf-sign-") as scratch:
        data = Path(scratch) / "attestation.json"
        data.write_bytes(payload(record))
        _run(
            "ssh-keygen",
            "-Y",
            "sign",
            "-q",
            "-f",
            str(key_path()),
            "-n",
            NAMESPACE,
            str(data),
        )
        return (data.with_suffix(".json.sig")).read_text(encoding="utf-8")


def store(
    project_root: Path, commit: str, record: dict[str, Any], signature: str
) -> None:
    note = json.dumps({"attestation": record, "signature": signature}, sort_keys=True)
    _run(
        "git",
        "notes",
        "--ref",
        NOTES_REF,
        "add",
        "-f",
        "-m",
        note,
        commit,
        cwd=project_root,
    )
    _run("git", "push", "-q", "origin", f"{NOTES_REF}:{NOTES_REF}", cwd=project_root)


def verify(record: dict[str, Any], signature: str, allowed_signers: str) -> bool:
    with tempfile.TemporaryDirectory(prefix="asf-verify-") as scratch:
        signers = Path(scratch) / "allowed_signers"
        signers.write_text(allowed_signers, encoding="utf-8")
        sig = Path(scratch) / "attestation.sig"
        sig.write_text(signature, encoding="utf-8")
        result = subprocess.run(
            (
                "ssh-keygen",
                "-Y",
                "verify",
                "-f",
                str(signers),
                "-I",
                PRINCIPAL,
                "-n",
                NAMESPACE,
                "-s",
                str(sig),
            ),
            input=payload(record),
            capture_output=True,
            timeout=60,
            check=False,
        )
        return result.returncode == 0


def _git(project_root: Path, *arguments: str) -> str:
    return _run("git", *arguments, cwd=project_root).decode("utf-8").strip()


def audit(project_root: Path, base_ref: str) -> dict[str, Any]:
    subprocess.run(
        ("git", "fetch", "-q", "origin", f"+{NOTES_REF}:{NOTES_REF}"),
        cwd=project_root,
        capture_output=True,
        timeout=60,
        check=False,
    )
    anchors = _git(
        project_root,
        "log",
        "--first-parent",
        "--diff-filter=A",
        "--format=%H",
        base_ref,
        "--",
        ALLOWED_SIGNERS,
    ).split()
    if not anchors:
        raise AttestError(f"{base_ref} has no {ALLOWED_SIGNERS}; run `asf keys init`")
    anchor = anchors[-1]
    signers = _git(project_root, "show", f"{base_ref}:{ALLOWED_SIGNERS}")
    commits = _git(
        project_root, "rev-list", "--first-parent", "--parents", f"{anchor}..{base_ref}"
    ).splitlines()
    attested: list[str] = []
    gaps: list[dict[str, str]] = []
    for line in reversed(commits):
        commit, *parents = line.split()
        if len(parents) < 2:
            gaps.append({"commit": commit, "reason": "not a merge (direct push)"})
            continue
        head = parents[1]
        shown = subprocess.run(
            ("git", "notes", "--ref", NOTES_REF, "show", head),
            cwd=project_root,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if shown.returncode != 0:
            gaps.append({"commit": commit, "reason": "merged without `asf land`"})
            continue
        try:
            note = json.loads(shown.stdout)
            record, signature = note["attestation"], note["signature"]
        except (json.JSONDecodeError, KeyError, TypeError):
            gaps.append({"commit": commit, "reason": "unreadable attestation"})
            continue
        if record.get("head") != head:
            gaps.append({"commit": commit, "reason": "attestation names another head"})
        elif not verify(record, signature, signers):
            gaps.append({"commit": commit, "reason": "signature does not verify"})
        else:
            attested.append(commit)
    return {"base": base_ref, "since": anchor, "attested": attested, "gaps": gaps}
