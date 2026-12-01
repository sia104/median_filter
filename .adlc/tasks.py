"""Task sub-states for parallel DAG builds (specification §8, step 4, AC4).

Each task of the checked plan has its own state in the ledger:
``pending -> claimed -> running -> done``, with ``failed``, ``stalled`` and
``retry-queued``. A failed attempt is retried with exponential backoff up to
``MAX_ATTEMPTS``; a claimed or running task whose heartbeat is older than the
stale limit is marked stalled and re-queued by ``recover``. A done task is
never handed out again, so killing the orchestrator and resuming from the
ledger does no duplicate work. ``ready`` hands out only tasks whose
dependencies are done and whose owned files do not overlap a task in flight.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import evidence
from evidence import EvidenceError
from plan_check import TASKS_FILE

MAX_ATTEMPTS = 3
BACKOFF_MINUTES = 2
IN_FLIGHT = ("claimed", "running")
EDGES = {
    "claim": (("pending", "retry-queued"), "claimed"),
    "start": (("claimed",), "running"),
    "done": (("running",), "done"),
    "fail": (("claimed", "running"), "retry-queued"),
}


def _now() -> datetime:
    return datetime.now(UTC)


def _time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def plan_tasks(project_root: Path, manifest: dict[str, Any]) -> dict[str, Any]:
    """The checked plan's tasks, verified against the hash recorded at sealing."""
    plan = manifest.get("plan")
    if not plan:
        raise EvidenceError("the run has no checked plan")
    path = project_root / Path(manifest["context"]["specification"]["path"]).parent
    path = path / TASKS_FILE
    if not path.is_file() or evidence.sha256_file(path) != plan["tasks_sha256"]:
        raise EvidenceError(f"{TASKS_FILE} changed after the plan was checked")
    tasks = json.loads(path.read_text(encoding="utf-8"))["tasks"]
    return {task["id"]: task for task in tasks}


def states(manifest: dict[str, Any], plan: dict[str, Any]) -> dict[str, Any]:
    recorded = manifest.get("tasks") or {}
    return {
        task_id: recorded.get(task_id, {"state": "pending", "attempts": 0})
        for task_id in plan
    }


def _overlaps(left: list[str], right: list[str]) -> bool:
    def owns(owner: str, path: str) -> bool:
        owner = owner.rstrip("/")
        return path == owner or path.startswith(owner + "/")

    return any(owns(a, b) or owns(b, a) for a in left for b in right)


def ready(manifest: dict[str, Any], plan: dict[str, Any]) -> list[str]:
    current = states(manifest, plan)
    now = _now()
    flying = [t for t, s in current.items() if s["state"] in IN_FLIGHT]
    result: list[str] = []
    for task_id, task in plan.items():
        record = current[task_id]
        if record["state"] not in ("pending", "retry-queued"):
            continue
        if record.get("retry_at") and _time(record["retry_at"]) > now:
            continue
        if any(current[dep]["state"] != "done" for dep in task.get("depends_on", [])):
            continue
        busy = [*flying, *result]
        if any(_overlaps(task["owned_files"], plan[o]["owned_files"]) for o in busy):
            continue
        result.append(task_id)
    return result


def move(
    root: Path,
    project_root: Path,
    run_id: str,
    task_id: str,
    action: str,
    *,
    worker: str | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    evidence.reject_sensitive_text(reason, "reason")
    result: dict[str, Any] = {}

    def record(manifest: dict[str, Any]) -> None:
        if evidence.require_open_run(manifest).current_state != "building":
            raise EvidenceError("tasks move only while the run is building")
        plan = plan_tasks(project_root, manifest)
        if task_id not in plan:
            raise EvidenceError(f"unknown task {task_id}")
        current = states(manifest, plan)[task_id]
        now = _now()
        if action == "heartbeat":
            if current["state"] not in IN_FLIGHT:
                raise EvidenceError(f"task {task_id} is {current['state']}")
            updated = {**current, "heartbeat_at": evidence.utc_now()}
        else:
            sources, target = EDGES[action]
            if current["state"] not in sources:
                raise EvidenceError(
                    f"task {task_id} is {current['state']}; cannot {action}"
                )
            if action == "claim" and task_id not in ready(manifest, plan):
                raise EvidenceError(f"task {task_id} is not ready")
            updated = {**current, "state": target, "heartbeat_at": evidence.utc_now()}
            if action == "claim":
                updated["worker"] = worker
                updated["attempts"] = current["attempts"] + 1
            if action == "fail":
                if not reason:
                    raise EvidenceError("a failed attempt needs --reason")
                if current["attempts"] >= MAX_ATTEMPTS:
                    updated["state"] = "failed"
                else:
                    delay = BACKOFF_MINUTES * 2 ** (current["attempts"] - 1)
                    retry = now + timedelta(minutes=delay)
                    updated["retry_at"] = retry.isoformat(timespec="seconds")
                updated["last_failure"] = reason
        manifest.setdefault("tasks", {})[task_id] = updated
        result.update(updated)

    evidence.update_manifest(root, run_id, record, event_type=f"task.{action}")
    return result


def recover(root: Path, run_id: str, stale_minutes: int) -> list[str]:
    """Re-queue in-flight tasks whose heartbeat is stale (kill-and-resume)."""
    stalled: list[str] = []

    def record(manifest: dict[str, Any]) -> bool:
        evidence.require_open_run(manifest)
        limit = _now() - timedelta(minutes=stale_minutes)
        for task_id, item in (manifest.get("tasks") or {}).items():
            if item["state"] in IN_FLIGHT and _time(item["heartbeat_at"]) < limit:
                item["state"] = "retry-queued"
                item["last_failure"] = "stalled: no heartbeat"
                item.pop("retry_at", None)
                stalled.append(task_id)
        return bool(stalled)

    evidence.update_manifest(root, run_id, record, event_type="task.recovered")
    return stalled
