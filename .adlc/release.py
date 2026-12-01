"""``asf release status``: the facts a release starts from (specification §6.5).

The last tag, the merges since it, whether each one carries a signed
attestation (``asf audit``), and the runs still open. The release skill drafts
notes from this and refuses to release over an audit gap.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import attest
import evidence


def _git(project_root: Path, *arguments: str) -> str | None:
    result = subprocess.run(
        ("git", *arguments),
        cwd=project_root,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    return result.stdout.strip() if result.returncode == 0 else None


def status(root: Path, project_root: Path, base_ref: str) -> dict[str, Any]:
    tag = _git(project_root, "describe", "--tags", "--abbrev=0", base_ref)
    span = f"{tag}..{base_ref}" if tag else base_ref
    log = _git(project_root, "log", "--first-parent", "--format=%h %s", span) or ""
    try:
        report: dict[str, Any] = attest.audit(project_root, base_ref)
        audit = {"attested": len(report["attested"]), "gaps": report["gaps"]}
    except attest.AttestError as error:
        audit = {"error": str(error)}
    open_runs = []
    for path in sorted((root / "evidence" / "runs").glob("*/manifest.json")):
        try:
            manifest = evidence.load_manifest(root, path.parent.name)
        except evidence.EvidenceError:
            continue
        lifecycle = manifest["lifecycle"]
        if lifecycle["open"]:
            open_runs.append(f"{manifest['run_id']}: {lifecycle['current_state']}")
    return {
        "base": base_ref,
        "last_tag": tag,
        "changes": log.splitlines(),
        "audit": audit,
        "open_runs": open_runs,
        "releasable": not audit.get("gaps") and "error" not in audit,
    }
