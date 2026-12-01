"""Harden-stage records, branch protection and the lesson loop (step 4).

* ``readme_record``: a fresh agent from another model family followed only the
  README to a running product (A12). Its result is bound to the exact tree.
* ``protect``: GitHub branch protection on the base, with pull requests and the
  CI jobs required, and force-push and deletion blocked (§9, §10, A20).
* ``recurring`` and ``propose``: a lesson that recurs at least three times
  becomes a proposed (draft) pull request (§15.6). It only ever proposes; a
  human approves any change to gates, the constitution or evals.
"""

from __future__ import annotations

import json
import re
import subprocess
from collections import defaultdict
from pathlib import Path
from typing import Any

import evidence
from evidence import EvidenceError
from review_rules import family

JOB = re.compile(r"^  ([A-Za-z0-9_-]+):\s*$")
PROPOSALS = ".asf/proposals"


def readme_record(
    root: Path,
    project_root: Path,
    run_id: str,
    provider: str,
    model: str,
    passed: bool,
    log: Path,
) -> dict[str, Any]:
    try:
        log_text = log.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise EvidenceError(f"cannot read the README test log: {error}") from error
    evidence.reject_sensitive_text(log_text, "README test log")
    state = evidence.repository_state(project_root)
    entry: dict[str, Any] = {}

    def record(manifest: dict[str, Any]) -> None:
        if evidence.require_open_run(manifest).current_state != "hardening":
            raise EvidenceError("the README test is recorded while hardening")
        builder = manifest.get("implementer") or manifest["context"].get("harness")
        if builder and family(provider) == family(builder):
            raise EvidenceError(
                "the README tester must come from another model family (A2)"
            )
        entry.update(
            {
                "provider": provider,
                "model": model,
                "passed": passed,
                "log_sha256": evidence.sha256_bytes(log_text.encode("utf-8")),
                "head": state["head"],
                "working_tree_fingerprint": state["working_tree_fingerprint"],
                "recorded_at": evidence.utc_now(),
            }
        )
        manifest.setdefault("readme_tests", []).append(entry)

    evidence.update_manifest(root, run_id, record, event_type="readme.tested")
    return entry


def workflow_jobs(project_root: Path) -> list[str]:
    jobs: list[str] = []
    for workflow in sorted((project_root / ".github" / "workflows").glob("*.y*ml")):
        text = workflow.read_text(encoding="utf-8")
        if "pull_request" not in text:
            continue  # a scheduled workflow never reports on a pull request
        inside = False
        for line in text.splitlines():
            if line.startswith("jobs:"):
                inside = True
            elif line and not line.startswith(" "):
                inside = False
            elif inside and (match := JOB.match(line)):
                jobs.append(match.group(1))
    return jobs


def protect(project_root: Path, branch: str, checks: list[str]) -> dict[str, Any]:
    if not checks:
        raise EvidenceError("no CI jobs found; pass --check NAME")
    body = {
        "required_status_checks": {"strict": False, "contexts": checks},
        "enforce_admins": True,
        "required_pull_request_reviews": {"required_approving_review_count": 0},
        "restrictions": None,
        "allow_force_pushes": False,
        "allow_deletions": False,
    }
    result = subprocess.run(
        (
            "gh",
            "api",
            "-X",
            "PUT",
            f"repos/{{owner}}/{{repo}}/branches/{branch}/protection",
            "--input",
            "-",
        ),
        cwd=project_root,
        input=json.dumps(body),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if result.returncode != 0:
        raise EvidenceError(
            "branch protection failed (a private repository needs GitHub Pro or a "
            f"public repository): {result.stderr.strip() or result.stdout.strip()}"
        )
    return {"branch": branch, "required_checks": checks}


def _key(lesson: dict[str, Any]) -> str:
    text = re.sub(r"[^a-z0-9 ]+", " ", lesson["suggestion"]["text"].casefold())
    return f"{lesson['suggestion']['kind']}: {' '.join(text.split())}"


def recurring(root: Path, minimum: int = 3) -> list[dict[str, Any]]:
    """Lessons whose suggestion recurs in at least ``minimum`` distinct runs."""
    ledger = root / "evidence" / "lessons.jsonl"
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for line in ledger.read_text("utf-8").splitlines() if ledger.is_file() else []:
        lesson = json.loads(line)
        groups[_key(lesson)].append(lesson)
    result = []
    for key, lessons in sorted(groups.items()):
        runs = sorted({item["run_id"] for item in lessons})
        if len(runs) >= minimum:
            result.append({"key": key, "runs": runs, "lessons": lessons})
    return result


def proposal_text(group: dict[str, Any]) -> str:
    lines = [
        f"# Proposed {group['key']}",
        "",
        f"Recurred in {len(group['runs'])} runs:",
    ]
    for lesson in group["lessons"]:
        lines += [
            f"- `{lesson['run_id']}`: {lesson['failure']}. Root cause: "
            f"{lesson['root_cause']}. Fix: {lesson['fix']}."
        ]
    lines += [
        "",
        "Turn this into a stricter check (a test, a rule, an eval or a playbook).",
        "It lands only after human review, and only if it makes checks stricter",
        "(A19, §15.6).",
        "",
    ]
    return "\n".join(lines)


def propose(project_root: Path, group: dict[str, Any], open_pr: bool) -> Path:
    slug = re.sub(r"[^a-z0-9]+", "-", group["key"].casefold()).strip("-")[:60]
    path = project_root / PROPOSALS / f"{slug}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(proposal_text(group), encoding="utf-8")
    if open_pr:
        branch = f"asf/lesson-{slug}"
        for command in (
            ("git", "switch", "-c", branch),
            ("git", "add", str(path)),
            ("git", "commit", "-qm", f"Propose: {group['key']}"),
            ("git", "push", "-q", "-u", "origin", branch),
            ("gh", "pr", "create", "--draft", "--fill"),
        ):
            done = subprocess.run(
                command,
                cwd=project_root,
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
            if done.returncode != 0:
                raise EvidenceError(f"{' '.join(command[:3])} failed: {done.stderr}")
    return path
