"""``asf land`` and the retrospective record (specification §6.1 stage 7, §15.6).

``land`` re-checks every gate of the run's tier for this exact tree, requires
the pull request's CI to be green on the same head, writes the attestation
into the run's ledger, asks the human to confirm at their terminal (A14:
humans control merge until §10 is approved), merges the pull request through
``gh`` and moves the run to ``landed``.

``retro_record`` appends structured lessons (failure, root cause, fix, a
suggested rule, test or eval) to ``.adlc/evidence/lessons.jsonl``, or records
an explicit no-lessons outcome, which is what ``learning -> closed`` requires.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import attest
import evidence
from attest import AttestError
from evidence import EvidenceError
from human import HumanConfirmationError, confirm_human

GREEN = {"SUCCESS", "NEUTRAL", "SKIPPED"}
LESSON_KINDS = ("rule", "test", "eval", "playbook")
LESSONS_FILE = "lessons.jsonl"


def _gh(project_root: Path, *arguments: str) -> str:
    try:
        result = subprocess.run(
            ("gh", *arguments),
            cwd=project_root,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except OSError as error:
        raise EvidenceError(f"gh is required to land: {error}") from error
    if result.returncode != 0:
        raise EvidenceError(f"gh {arguments[0]} {arguments[1]} failed: {result.stderr}")
    return result.stdout


def pull_request(project_root: Path, branch: str) -> dict[str, Any]:
    fields = "number,url,state,headRefOid,baseRefName,statusCheckRollup"
    return dict(json.loads(_gh(project_root, "pr", "view", branch, "--json", fields)))


def ensure_ci_green(pr: dict[str, Any]) -> list[str]:
    """CI must have run on the head and passed (A14). Returns the check names."""
    checks = pr.get("statusCheckRollup") or []
    if not checks:
        raise EvidenceError("CI has not reported on the pull request head yet")
    names: list[str] = []
    for check in checks:
        outcome = check.get("conclusion") or check.get("state") or ""
        name = str(check.get("name") or check.get("context") or "check")
        if outcome.upper() not in GREEN:
            raise EvidenceError(f"CI check {name} is {outcome or 'pending'}")
        names.append(name)
    return names


def attestation(
    manifest: dict[str, Any], state: dict[str, Any], pr: dict[str, Any], ci: list[str]
) -> dict[str, Any]:
    """REQ -> plan -> gates -> reviews, for this exact tree (signing is step 4)."""
    usage: dict[str, int] = {}
    for record in manifest.get("usage", []):
        key = f"{record['role']}@{record['provider']}"
        usage[key] = usage.get(key, 0) + record["turns"]
    body = {
        "run_id": manifest["run_id"],
        "specification": manifest["context"]["specification"],
        "plan": manifest.get("plan"),
        "holdout": manifest.get("holdout", "unsealed"),
        "head": state["head"],
        "working_tree_fingerprint": state["working_tree_fingerprint"],
        "tier": manifest["reviews"][-1]["tier"],
        "gates": sorted(
            {item["name"] for item in manifest["verification"]["quality_gates"]}
        ),
        "reviews": [
            {
                "round": item["round"],
                "verdict": item["verdict"],
                "reviewer": item["reviewer"],
                "follow_ups": len(item["follow_ups"]),
            }
            for item in manifest["reviews"]
        ],
        "implementer": manifest.get("implementer"),
        "usage_turns": usage,
        "rulings": len(manifest.get("rulings", [])),
        "pull_request": pr["url"],
        "ci": ci,
        "procedural": {
            "evaluation": "A3: holdouts unsealed on the Mac (§6.2)",
            "readme_test": "A12: procedural until step 4",
            "signature": "attestations are signed from step 4",
        },
    }
    return {**body, "sha256": evidence.json_sha256(body)}


def land(root: Path, project_root: Path, run_id: str) -> dict[str, Any]:
    manifest = evidence.load_run(root, run_id)
    lifecycle = evidence.manifest_lifecycle(manifest)
    if lifecycle.current_state != "landing":
        raise EvidenceError(f"run is {lifecycle.current_state}; land runs from landing")
    git = manifest["git"]
    branch = git.get("feature_branch")
    if not branch or evidence.current_branch(project_root) != branch:
        raise EvidenceError("land from the run's feature branch")
    evidence.ensure_unsealed_tier_allows_landing(manifest, root, project_root)
    evidence.ensure_required_gates_current(manifest, root, project_root)
    evidence.ensure_clean_review(manifest, project_root)
    state = evidence.repository_state(project_root)
    if state["working_tree_status"]:
        raise EvidenceError("commit or remove uncommitted changes before landing")
    pr = pull_request(project_root, branch)
    if pr.get("state") != "OPEN" or pr.get("baseRefName") != git["base_branch"]:
        raise EvidenceError(
            f"pull request {pr.get('url')} must be open against {git['base_branch']}"
        )
    if pr.get("headRefOid") != state["head"]:
        raise EvidenceError("push the reviewed head; the pull request head differs")
    ci = ensure_ci_green(pr)
    record = attestation(manifest, state, pr, ci)
    if not attest.key_path().is_file():
        raise EvidenceError("no attestation key on this host; run `asf keys init`")
    try:
        provenance = confirm_human(
            f"Land run {run_id}: merge {pr['url']} into {git['base_branch']}.\n"
            f"Head {state['head']}, tier {record['tier']}, "
            f"{len(record['reviews'])} review rounds, CI green ({', '.join(ci)})."
        )
    except HumanConfirmationError as error:
        raise EvidenceError(str(error)) from error

    def store(current: dict[str, Any]) -> None:
        if evidence.manifest_lifecycle(current).current_state != "landing":
            raise EvidenceError("run state changed while awaiting confirmation")
        current["attestation"] = {**record, "merge": provenance, "signature": signature}

    if evidence.repository_state(project_root) != state:
        raise EvidenceError("the repository changed while awaiting confirmation")
    try:
        signature = attest.sign(record)
        attest.store(project_root, state["head"], record, signature)
    except AttestError as error:
        raise EvidenceError(
            f"the attestation cannot be signed or pushed: {error}"
        ) from error
    evidence.update_manifest(root, run_id, store, event_type="attestation.recorded")
    _gh(
        project_root,
        "pr",
        "merge",
        str(pr["number"]),
        "--merge",
        "--match-head-commit",
        state["head"],
    )
    evidence.transition_run(root, project_root, run_id, "landed", f"merged {pr['url']}")
    return record


def _lesson(item: object, index: int) -> dict[str, Any]:
    fields = ("failure", "root_cause", "fix")
    if not isinstance(item, dict) or not all(
        isinstance(item.get(key), str) and item[key].strip() for key in fields
    ):
        raise EvidenceError(f"lessons[{index}] needs failure, root_cause and fix")
    suggestion = item.get("suggestion")
    if (
        not isinstance(suggestion, dict)
        or suggestion.get("kind") not in LESSON_KINDS
        or not isinstance(suggestion.get("text"), str)
        or not suggestion["text"].strip()
    ):
        raise EvidenceError(
            f"lessons[{index}].suggestion needs a kind ({', '.join(LESSON_KINDS)}) "
            "and text"
        )
    lesson = {key: item[key].strip() for key in fields}
    lesson["suggestion"] = {"kind": suggestion["kind"], "text": suggestion["text"]}
    for value in (*lesson.values(), suggestion["text"]):
        if isinstance(value, str):
            evidence.reject_sensitive_text(value, "lesson")
    return lesson


def retro_record(
    root: Path, run_id: str, lessons_path: Path | None, no_lessons: str | None
) -> int:
    """Append the run's lessons (or an explicit none) and allow learning -> closed."""
    if (lessons_path is None) == (no_lessons is None):
        raise EvidenceError("give --lessons FILE or --none REASON")
    lessons: list[dict[str, Any]] = []
    if lessons_path is not None:
        try:
            data = json.loads(lessons_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
            raise EvidenceError(f"cannot read the lessons: {error}") from error
        if not isinstance(data, list) or not data:
            raise EvidenceError("lessons must be a non-empty JSON list")
        lessons = [_lesson(item, index) for index, item in enumerate(data)]
    else:
        evidence.reject_sensitive_text(no_lessons, "reason")
    ledger = root / "evidence" / LESSONS_FILE

    def record(manifest: dict[str, Any]) -> None:
        state = evidence.manifest_lifecycle(manifest)
        if state.current_state != "learning":
            raise EvidenceError("the retrospective is recorded while learning")
        if "lessons" in manifest:
            raise EvidenceError("this run's retrospective is already recorded")
        now = evidence.utc_now()
        lines = [
            json.dumps({"run_id": run_id, **item, "recorded_at": now}, sort_keys=True)
            for item in lessons
        ]
        manifest["lessons"] = {
            "count": len(lines),
            "none_reason": no_lessons,
            "sha256": [evidence.sha256_bytes(line.encode()) for line in lines],
            "recorded_at": now,
        }
        if lines:
            ledger.parent.mkdir(parents=True, exist_ok=True)
            with ledger.open("a", encoding="utf-8") as handle:
                handle.write("".join(f"{line}\n" for line in lines))

    evidence.update_manifest(root, run_id, record, event_type="lessons.recorded")
    return len(lessons)
