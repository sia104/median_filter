"""Specification lint and plan checks (specification §6.1, stages 0 and 1).

``spec_issues`` checks that a specification states its requirements as
numbered ``REQ-<n>`` items in EARS form and leaves nothing to be decided
(no TBD). ``plan_issues`` checks the plan that sits beside it: ``plan.md`` and
``tasks.json``, a task DAG in which every task names the requirements it
serves, the files it owns and its done criteria. Every requirement must be
covered, the DAG must be acyclic, and tasks that may run in parallel (neither
depends on the other) must own disjoint files.
"""

from __future__ import annotations

import json
import re
from pathlib import Path, PurePosixPath
from typing import Any

REQUIREMENT = re.compile(r"^\s*(?:[-*]\s+)?\**(REQ-\d+)\**\s*[:.]\s*(.+?)\s*$")
EARS = re.compile(r"^(?:The|When|While|Where|If)\b.*\bshall\b", re.IGNORECASE)
UNDECIDED = re.compile(r"\b(?:TBD|TBC|TODO|FIXME)\b|\?\?\?|NEEDS CLARIFICATION")
TASK_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
PLAN_FILE = "plan.md"
TASKS_FILE = "tasks.json"


def requirements(text: str) -> dict[str, str]:
    """Requirement ID -> statement, in document order (duplicates keep the first)."""
    found: dict[str, str] = {}
    for line in text.splitlines():
        match = REQUIREMENT.match(line)
        if match:
            found.setdefault(match.group(1), match.group(2))
    return found


def spec_issues(text: str) -> list[str]:
    problems: list[str] = []
    seen: set[str] = set()
    for number, line in enumerate(text.splitlines(), 1):
        if UNDECIDED.search(line):
            problems.append(f"line {number}: undecided text (TBD, TODO or ???)")
        match = REQUIREMENT.match(line)
        if not match:
            continue
        identifier, statement = match.groups()
        if identifier in seen:
            problems.append(f"line {number}: {identifier} is defined twice")
        seen.add(identifier)
        if not EARS.match(statement):
            problems.append(
                f"line {number}: {identifier} is not in EARS form (The/When/While/"
                "Where/If ... shall ...)"
            )
    if not seen:
        problems.append("the specification states no REQ-<n> requirements")
    return problems


def _owns(owner: str, path: str) -> bool:
    owner = owner.rstrip("/")
    return path == owner or path.startswith(owner + "/")


def _overlap(left: list[str], right: list[str]) -> list[str]:
    return sorted(
        {a for a in left for b in right if _owns(a, b) or _owns(b, a)}
        | {b for a in left for b in right if _owns(a, b) or _owns(b, a)}
    )


def _task_issues(index: int, task: object, known_reqs: set[str]) -> list[str]:
    if not isinstance(task, dict):
        return [f"tasks[{index}] must be an object"]
    label = f"task {task.get('id', index)!r}"
    problems: list[str] = []
    if not isinstance(task.get("id"), str) or not TASK_ID.fullmatch(task["id"]):
        problems.append(f"tasks[{index}].id is invalid")
    reqs = task.get("reqs")
    if not isinstance(reqs, list) or not reqs:
        problems.append(f"{label} must name the requirements it serves")
    else:
        problems += [
            f"{label} names an unknown requirement: {item}"
            for item in reqs
            if item not in known_reqs
        ]
    owned = task.get("owned_files")
    if (
        not isinstance(owned, list)
        or not owned
        or not all(isinstance(item, str) and item for item in owned)
    ):
        problems.append(f"{label} must list the files it owns")
    else:
        for item in owned:
            pure = PurePosixPath(item)
            if pure.is_absolute() or ".." in pure.parts:
                problems.append(f"{label} owns a path outside the project: {item}")
    done = task.get("done")
    criteria = done if isinstance(done, list) else [done]
    if not criteria or not all(isinstance(i, str) and i.strip() for i in criteria):
        problems.append(f"{label} must state its done criteria")
    depends = task.get("depends_on", [])
    if not isinstance(depends, list) or not all(isinstance(i, str) for i in depends):
        problems.append(f"{label}.depends_on must list task IDs")
    return problems


def _ancestors(graph: dict[str, list[str]]) -> tuple[dict[str, set[str]], list[str]]:
    """Every task's transitive dependencies, and the tasks on a cycle."""
    done: dict[str, set[str]] = {}
    cyclic: list[str] = []

    def visit(node: str, path: tuple[str, ...]) -> set[str]:
        if node in path:
            cyclic.extend(path[path.index(node) :])
            return set()
        if node not in done:
            result: set[str] = set()
            for parent in graph.get(node, []):
                result |= {parent, *visit(parent, (*path, node))}
            done[node] = result
        return done[node]

    for node in graph:
        visit(node, ())
    return done, sorted(set(cyclic))


def plan_issues(spec_text: str, plan_dir: Path) -> tuple[list[str], dict[str, Any]]:
    """Problems with the plan beside a spec, and a summary for the ledger."""
    reqs = requirements(spec_text)
    problems: list[str] = []
    if not (plan_dir / PLAN_FILE).is_file():
        problems.append(f"{PLAN_FILE} is missing beside the specification")
    try:
        data = json.loads((plan_dir / TASKS_FILE).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        return [*problems, f"{TASKS_FILE} cannot be read: {error}"], {}
    tasks = data.get("tasks") if isinstance(data, dict) else None
    if not isinstance(tasks, list) or not tasks:
        return [*problems, f"{TASKS_FILE} must hold a non-empty tasks list"], {}
    for index, task in enumerate(tasks):
        problems += _task_issues(index, task, set(reqs))
    if problems:
        return problems, {}
    ids = [task["id"] for task in tasks]
    if len(set(ids)) != len(ids):
        return ["task IDs must be unique"], {}
    graph = {task["id"]: list(task.get("depends_on", [])) for task in tasks}
    for task_id, parents in graph.items():
        problems += [
            f"task {task_id!r} depends on an unknown task: {item}"
            for item in parents
            if item not in graph
        ]
    ancestors, cyclic = _ancestors(graph)
    if cyclic:
        problems.append(f"the task graph has a cycle through: {', '.join(cyclic)}")
    covered = {req for task in tasks for req in task["reqs"]}
    problems += [
        f"{req} is not covered by any task" for req in reqs if req not in covered
    ]
    by_id = {task["id"]: task for task in tasks}
    for position, left in enumerate(ids):
        for right in ids[position + 1 :]:
            if left in ancestors.get(right, set()) or right in ancestors.get(
                left, set()
            ):
                continue
            shared = _overlap(by_id[left]["owned_files"], by_id[right]["owned_files"])
            if shared:
                problems.append(
                    f"parallel tasks {left!r} and {right!r} both own: "
                    + ", ".join(shared)
                )
    summary = {"requirements": sorted(reqs), "tasks": ids}
    return problems, summary
