"""Cost controls configured in WORKFLOW.md (specification §15.4).

The ``[review]`` and ``[usage]`` tables of the WORKFLOW.md front matter set the
pull-request size budget, the review-round caps per tier, the blocking
severities, the reviewer tiers and the usage pause threshold. A change cannot
loosen its own controls: the effective value is the strictest of the
base-branch configuration (or the built-in defaults when the base has none)
and the working-tree configuration. Loosening takes effect only after it has
landed on the base branch.
"""

from __future__ import annotations

import subprocess
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from risk import DEFAULT_WORKFLOW, FRONT_MATTER, PROJECT_WORKFLOW, compile_pattern

TIERS = ("low", "high")
SEVERITIES = ("P0", "P1", "P2", "P3")
REVIEWER_TIERS = ("light", "strong")


class WorkflowConfigError(ValueError):
    """The cost controls cannot be read deterministically."""


@dataclass(frozen=True)
class Reviewer:
    provider: str
    model: str
    effort: str


@dataclass(frozen=True)
class CostControls:
    max_changed_lines: int
    size_exclude: tuple[str, ...]
    rounds: dict[str, int]
    blocking_severities: tuple[str, ...]
    reviewers: dict[str, Reviewer]
    usage_pause_at: float

    def is_excluded(self, path: str) -> bool:
        return any(compile_pattern(item).fullmatch(path) for item in self.size_exclude)


LOCKFILES = (
    "*.lock",
    "package-lock.json",
    "npm-shrinkwrap.json",
    "pnpm-lock.yaml",
    "go.sum",
    "Package.resolved",
)
DEFAULTS = CostControls(
    max_changed_lines=600,
    size_exclude=LOCKFILES,
    rounds={"low": 3, "high": 6},
    blocking_severities=("P0", "P1"),
    reviewers={
        "light": Reviewer("codex", "gpt-6.2-sol", "medium"),
        "strong": Reviewer("codex", "gpt-6.2-sol", "xhigh"),
    },
    usage_pause_at=0.9,
)


def front_matter(text: str, source: str) -> dict[str, Any]:
    lines = text.splitlines()
    if not lines or lines[0].strip() != FRONT_MATTER:
        raise WorkflowConfigError(f"{source} must begin with a '+++' front matter")
    try:
        end = next(
            i for i, line in enumerate(lines[1:], 1) if line.strip() == FRONT_MATTER
        )
        return tomllib.loads("\n".join(lines[1:end]))
    except (StopIteration, tomllib.TOMLDecodeError) as error:
        raise WorkflowConfigError(
            f"{source} front matter is invalid: {error}"
        ) from error


def _positive_int(value: object, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise WorkflowConfigError(f"{label} must be a positive integer")
    return value


def parse_cost_controls(data: dict[str, Any], source: str) -> CostControls | None:
    """The controls a front matter sets, or ``None`` if it sets none."""
    review, usage = data.get("review"), data.get("usage")
    if review is None and usage is None:
        return None
    if not isinstance(review, dict) or not isinstance(usage, dict):
        raise WorkflowConfigError(f"{source} must define both [review] and [usage]")
    try:
        rounds = {
            tier: _positive_int(review["rounds"][tier], f"rounds.{tier}")
            for tier in TIERS
        }
        exclude = review["size_exclude"]
        blocking = review["blocking_severities"]
        reviewers = {
            tier: Reviewer(
                *(
                    str(review["reviewers"][tier][key])
                    for key in ("provider", "model", "effort")
                )
            )
            for tier in REVIEWER_TIERS
        }
        pause_at = usage["pause_at"]
        budget = _positive_int(review["max_changed_lines"], "max_changed_lines")
    except (KeyError, TypeError) as error:
        raise WorkflowConfigError(
            f"{source} cost controls are incomplete: {error}"
        ) from error
    if not isinstance(exclude, list) or not all(
        isinstance(item, str) for item in exclude
    ):
        raise WorkflowConfigError(f"{source} review.size_exclude must be strings")
    for pattern in exclude:
        compile_pattern(pattern)
    if not isinstance(blocking, list) or not {"P0", "P1"} <= set(blocking) <= set(
        SEVERITIES
    ):
        raise WorkflowConfigError(
            f"{source} blocking severities must include P0 and P1"
        )
    if (
        isinstance(pause_at, bool)
        or not isinstance(pause_at, int | float)
        or not 0 < pause_at <= 1
    ):
        raise WorkflowConfigError(f"{source} usage.pause_at must be in (0, 1]")
    return CostControls(
        budget, tuple(exclude), rounds, tuple(blocking), reviewers, float(pause_at)
    )


def stricter(base: CostControls, candidate: CostControls) -> CostControls:
    """The strictest combination; the base's reviewer tiers stay authoritative."""
    return CostControls(
        max_changed_lines=min(base.max_changed_lines, candidate.max_changed_lines),
        size_exclude=tuple(
            item for item in base.size_exclude if item in candidate.size_exclude
        ),
        rounds={tier: min(base.rounds[tier], candidate.rounds[tier]) for tier in TIERS},
        blocking_severities=tuple(
            item
            for item in SEVERITIES
            if item in base.blocking_severities or item in candidate.blocking_severities
        ),
        reviewers=dict(base.reviewers),
        usage_pause_at=min(base.usage_pause_at, candidate.usage_pause_at),
    )


def _workflow_text(project_root: Path, ref: str | None) -> tuple[str, str] | None:
    for relative in (PROJECT_WORKFLOW, DEFAULT_WORKFLOW):
        if ref is None:
            path = project_root / relative
            if path.is_file():
                return path.read_text(encoding="utf-8"), relative
            continue
        shown = subprocess.run(
            ("git", "show", f"{ref}:{relative}"),
            cwd=project_root,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if shown.returncode == 0:
            return shown.stdout, f"{ref}:{relative}"
    return None


def _controls_at(project_root: Path, ref: str | None) -> CostControls | None:
    found = _workflow_text(project_root, ref)
    if found is None:
        return None
    text, source = found
    return parse_cost_controls(front_matter(text, source), source)


def effective_cost_controls(project_root: Path, refs: Sequence[str]) -> CostControls:
    controls = DEFAULTS
    based = [item for item in (_controls_at(project_root, ref) for ref in refs) if item]
    if based:
        controls = based[0]
        for item in based[1:]:
            controls = stricter(controls, item)
    tree = _controls_at(project_root, None)
    return stricter(controls, tree) if tree else controls


def _git(project_root: Path, *arguments: str) -> str:
    result = subprocess.run(
        ("git", *arguments),
        cwd=project_root,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if result.returncode != 0:
        raise WorkflowConfigError(f"git {arguments[0]} failed: {result.stderr.strip()}")
    return result.stdout


def change_size(
    project_root: Path, base_ref: str, controls: CostControls
) -> dict[str, Any]:
    """Changed lines from the merge base with ``base_ref`` to the working tree."""
    merge_base = _git(project_root, "merge-base", "HEAD", base_ref).strip()
    counted: dict[str, int] = {}
    excluded: list[str] = []
    numstat = _git(
        project_root, "diff", "--numstat", "-z", "--no-renames", merge_base, "--"
    )
    for record in filter(None, numstat.split("\0")):
        added, deleted, path = record.split("\t", 2)
        lines = 0 if added == "-" else int(added) + int(deleted)
        (
            excluded.append(path)
            if controls.is_excluded(path)
            else counted.__setitem__(path, lines)
        )
    untracked = _git(project_root, "ls-files", "--others", "--exclude-standard", "-z")
    for path in filter(None, untracked.split("\0")):
        if controls.is_excluded(path):
            excluded.append(path)
            continue
        data = (
            (project_root / path).read_bytes()
            if (project_root / path).is_file()
            else b""
        )
        counted[path] = 0 if b"\0" in data else len(data.splitlines())
    total = sum(counted.values())
    return {
        "base_ref": base_ref,
        "merge_base": merge_base,
        "changed_lines": total,
        "budget": controls.max_changed_lines,
        "within_budget": total <= controls.max_changed_lines,
        "excluded": sorted(excluded),
        "files": dict(sorted(counted.items())),
    }
