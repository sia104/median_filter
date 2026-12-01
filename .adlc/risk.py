"""Deterministic risk-tier computation (specification section 7).

The tier is computed from changed paths, labels and the landing target. It is
never declared by an agent: no input to this module lowers a tier, and every
failure to compute one is an error rather than a default.
"""

from __future__ import annotations

import re
import subprocess
import tomllib
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath
from typing import Any

from preflight import TrustedBaseError, trusted_base_refs

PROJECT_WORKFLOW = ".asf/WORKFLOW.md"
DEFAULT_WORKFLOW = ".adlc/defaults/WORKFLOW.md"
FRONT_MATTER = "+++"
LOW = "low"
HIGH = "high"

# Paths that let a change subvert its own tier or gates. They are always high
# risk and cannot be removed by configuration.
FLOOR_PATTERNS: dict[str, tuple[str, ...]] = {
    "asf-config": (".asf/**",),
    "factory-code": (".adlc/**",),
    "ci": (".github/workflows/**",),
    "constitution": ("CONSTITUTION.md",),
}


class RiskError(ValueError):
    """The risk tier cannot be computed deterministically."""


@dataclass(frozen=True)
class RiskConfig:
    high_risk_paths: dict[str, tuple[str, ...]] = field(default_factory=dict)
    high_risk_labels: tuple[str, ...] = ()
    high_risk_targets: tuple[str, ...] = ()

    def union(self, other: RiskConfig) -> RiskConfig:
        paths = {key: list(value) for key, value in self.high_risk_paths.items()}
        for category, patterns in other.high_risk_paths.items():
            merged = paths.setdefault(category, [])
            merged.extend(item for item in patterns if item not in merged)
        return RiskConfig(
            {key: tuple(value) for key, value in sorted(paths.items())},
            tuple(dict.fromkeys((*self.high_risk_labels, *other.high_risk_labels))),
            tuple(dict.fromkeys((*self.high_risk_targets, *other.high_risk_targets))),
        )


FLOOR = RiskConfig(dict(FLOOR_PATTERNS))


@dataclass(frozen=True)
class Target:
    base_branch: str
    repository_visibility: str
    base_published: bool
    # An existing origin whose visibility asf cannot verify; configured
    # visibility is part of the candidate change and is not trusted for it.
    origin_configured: bool = False


@dataclass(frozen=True)
class Assessment:
    tier: str
    reasons: tuple[dict[str, str], ...]
    changed_paths: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "tier": self.tier,
            "reasons": [dict(item) for item in self.reasons],
            "changed_paths": list(self.changed_paths),
        }


CREDENTIALS_IN_URL = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/@\s]+@")


def redact(text: str) -> str:
    """Remove user information (tokens, passwords) from URLs in ``text``."""
    return CREDENTIALS_IN_URL.sub(r"\1***@", text)


def _segment_regex(segment: str) -> str:
    parts: list[str] = []
    for character in segment:
        if character == "*":
            parts.append("[^/]*")
        elif character == "?":
            parts.append("[^/]")
        else:
            parts.append(re.escape(character))
    return "".join(parts)


def compile_pattern(pattern: str) -> re.Pattern[str]:
    """Compile one high-risk path pattern; see the default WORKFLOW.md rules."""
    if not isinstance(pattern, str) or not pattern.strip():
        raise RiskError("risk path patterns must be non-empty strings")
    value = pattern.strip()
    if value.endswith("/"):
        value += "**"
    if value.startswith("/") or ".." in PurePosixPath(value).parts:
        raise RiskError(f"risk path pattern must be repository-relative: {pattern!r}")
    if "/" not in value:
        if "**" in value:
            raise RiskError(f"'**' must be its own path segment: {pattern!r}")
        expression = rf"(?:^|.*/){_segment_regex(value)}(?:/.*)?"
    else:
        segments = value.split("/")
        pieces: list[str] = []
        for index, segment in enumerate(segments):
            last = index == len(segments) - 1
            if segment == "**":
                pieces.append(".*" if last else "(?:[^/]+/)*")
            elif "**" in segment:
                raise RiskError(f"'**' must be its own path segment: {pattern!r}")
            else:
                pieces.append(_segment_regex(segment) + ("" if last else "/"))
        expression = "".join(pieces)
    return re.compile(rf"^{expression}$", re.IGNORECASE)


def _string_list(value: object, label: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(
        isinstance(item, str) and item.strip() for item in value
    ):
        raise RiskError(f"{label} must be an array of non-empty strings")
    return tuple(item.strip() for item in value)


def parse_workflow(text: str, source: str = "WORKFLOW.md") -> RiskConfig:
    """Parse the TOML front matter of a WORKFLOW.md file."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != FRONT_MATTER:
        raise RiskError(f"{source} must begin with a '+++' TOML front matter block")
    try:
        end = next(
            index
            for index, line in enumerate(lines[1:], start=1)
            if line.strip() == FRONT_MATTER
        )
    except StopIteration as error:
        raise RiskError(f"{source} front matter is not terminated by '+++'") from error
    try:
        data = tomllib.loads("\n".join(lines[1:end]))
    except tomllib.TOMLDecodeError as error:
        raise RiskError(f"{source} front matter is invalid TOML: {error}") from error
    risk = data.get("risk")
    if not isinstance(risk, dict):
        raise RiskError(f"{source} must define a [risk] table")
    unknown = set(risk) - {"high_risk_paths", "high_risk_labels", "high_risk_targets"}
    if unknown:
        raise RiskError(
            f"{source} [risk] has unknown keys: {', '.join(sorted(unknown))}"
        )
    paths_value = risk.get("high_risk_paths")
    if not isinstance(paths_value, dict) or not paths_value:
        raise RiskError(f"{source} must define [risk.high_risk_paths]")
    paths: dict[str, tuple[str, ...]] = {}
    for category, patterns in paths_value.items():
        values = _string_list(patterns, f"risk.high_risk_paths.{category}")
        for pattern in values:
            compile_pattern(pattern)
        paths[str(category)] = values
    return RiskConfig(
        paths,
        tuple(
            item.casefold()
            for item in _string_list(
                risk.get("high_risk_labels", []), "risk.high_risk_labels"
            )
        ),
        _string_list(risk.get("high_risk_targets", []), "risk.high_risk_targets"),
    )


def assess(
    changed_paths: Iterable[str],
    labels: Iterable[str],
    target: Target,
    config: RiskConfig,
) -> Assessment:
    """Compute the tier. Pure: identical inputs always give identical output."""
    effective = FLOOR.union(config)
    compiled = [
        (category, pattern, compile_pattern(pattern))
        for category, patterns in effective.high_risk_paths.items()
        for pattern in patterns
    ]
    paths = tuple(sorted(set(changed_paths)))
    reasons: list[dict[str, str]] = []
    for path in paths:
        for category, pattern, expression in compiled:
            if expression.fullmatch(path):
                reasons.append(
                    {
                        "kind": "path",
                        "category": category,
                        "path": path,
                        "pattern": pattern,
                    }
                )
                break
    risky_labels = set(effective.high_risk_labels)
    for label in sorted({item.strip().casefold() for item in labels if item.strip()}):
        if label in risky_labels:
            reasons.append({"kind": "label", "label": label})
    for pattern in effective.high_risk_targets:
        if fnmatchcase(target.base_branch.casefold(), pattern.casefold()):
            reasons.append(
                {"kind": "target", "target": target.base_branch, "pattern": pattern}
            )
            break
    if not target.base_published and (
        target.repository_visibility == "public" or target.origin_configured
    ):
        reasons.append({"kind": "target", "target": "public-repository-first-publish"})
    return Assessment(HIGH if reasons else LOW, tuple(reasons), paths)


def _git(project_root: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ("git", *arguments),
            cwd=project_root,
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except subprocess.TimeoutExpired as error:
        # The exception text contains the raw arguments (possibly a URL with
        # credentials), so it is deliberately not included.
        raise RiskError(f"git {arguments[0]} timed out") from error
    except OSError as error:
        raise RiskError(f"git {arguments[0]} failed: {redact(str(error))}") from error


def _git_ok(project_root: Path, *arguments: str) -> str:
    result = _git(project_root, *arguments)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip() or "failed"
        raise RiskError(f"git {' '.join(arguments[:2])} failed: {detail}")
    return result.stdout


def _ref_exists(project_root: Path, ref: str) -> bool:
    return (
        _git(
            project_root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"
        ).returncode
        == 0
    )


def base_refs(project_root: Path, base_branch: str) -> tuple[str, ...]:
    """Existing refs of the base branch: the published one and the local one."""
    try:
        refs = tuple(trusted_base_refs(project_root, base_branch))
    except TrustedBaseError as error:
        raise RiskError(f"{error}; tier unknown") from error
    if not refs:
        raise RiskError(f"base branch {base_branch!r} does not exist; tier unknown")
    return refs


def changed_paths(project_root: Path, refs: Sequence[str]) -> tuple[str, ...]:
    """Paths changed against every base ref, including uncommitted work."""
    if not _ref_exists(project_root, "HEAD"):
        raise RiskError("HEAD does not exist; tier unknown")
    hidden = hidden_index_flags(project_root)
    if hidden:
        raise RiskError(
            "assume-unchanged or skip-worktree flags hide changes; tier unknown: "
            + ", ".join(hidden[:5])
        )
    paths: set[str] = set()
    for ref in refs:
        merge_base = _git_ok(project_root, "merge-base", ref, "HEAD").strip()
        # Committed, staged and unstaged changes are collected separately, so
        # an uncommitted edit cannot hide a committed change (or vice versa).
        for arguments in (
            (merge_base, "HEAD"),
            ("--cached", merge_base),
            (merge_base,),
        ):
            diff = _git_ok(
                project_root,
                "diff",
                "--name-only",
                "--no-renames",
                "--ignore-submodules=none",
                "-z",
                *arguments,
                "--",
            )
            paths.update(filter(None, diff.split("\0")))
    unstaged = _git_ok(
        project_root,
        "diff",
        "--name-only",
        "--no-renames",
        "--ignore-submodules=none",
        "-z",
        "--",
    )
    paths.update(filter(None, unstaged.split("\0")))
    untracked = _git_ok(
        project_root, "ls-files", "--others", "--exclude-standard", "-z"
    )
    paths.update(filter(None, untracked.split("\0")))
    return tuple(sorted(paths))


def hidden_index_flags(project_root: Path) -> list[str]:
    """Tracked paths whose worktree changes Git is told to ignore."""
    listing = _git_ok(project_root, "ls-files", "-v", "-z")
    hidden: list[str] = []
    for entry in filter(None, listing.split("\0")):
        tag, _, path = entry.partition(" ")
        if tag.islower() or tag.upper() == "S":
            hidden.append(path)
    return hidden


def base_published_on_origin(project_root: Path, base_branch: str) -> bool:
    """Ask the real remote (not a cached tracking ref) whether base exists.

    Both the fetch and the push destination of ``origin`` must already have
    the base branch; a push URL pointing at an empty repository is a first
    publication.
    """
    fetch_urls = _git(project_root, "remote", "get-url", "--all", "origin")
    if fetch_urls.returncode != 0:
        return False
    push_urls = _git(project_root, "remote", "get-url", "--push", "--all", "origin")
    destinations = dict.fromkeys(
        line.strip()
        for item in (fetch_urls, push_urls)
        if item.returncode == 0
        for line in item.stdout.splitlines()
        if line.strip()
    )
    wanted = f"refs/heads/{base_branch}"
    for destination in destinations:
        result = _git(project_root, "ls-remote", "--heads", destination, wanted)
        if result.returncode != 0:
            detail = redact((result.stderr or result.stdout).strip() or "failed")
            raise RiskError(
                f"cannot determine whether {redact(destination)} has "
                f"{base_branch!r}: {detail}"
            )
        names = {line.split("\t", 1)[-1] for line in result.stdout.splitlines()}
        if wanted not in names:
            return False
    return True


def _workflow_at_ref(project_root: Path, ref: str) -> RiskConfig | None:
    for relative in (PROJECT_WORKFLOW, DEFAULT_WORKFLOW):
        if _git(project_root, "cat-file", "-e", f"{ref}:{relative}").returncode == 0:
            text = _git_ok(project_root, "show", f"{ref}:{relative}")
            return parse_workflow(text, f"{ref}:{relative}")
    return None


def _workflow_in_tree(project_root: Path) -> RiskConfig | None:
    for relative in (PROJECT_WORKFLOW, DEFAULT_WORKFLOW):
        path = project_root / relative
        if path.is_file():
            return parse_workflow(path.read_text(encoding="utf-8"), relative)
    return None


def effective_config(project_root: Path, refs: Sequence[str]) -> RiskConfig:
    configs = [_workflow_at_ref(project_root, ref) for ref in refs]
    configs.append(_workflow_in_tree(project_root))
    present = [item for item in configs if item is not None]
    if not present:
        raise RiskError("no ASF workflow configuration found; tier unknown")
    merged = RiskConfig()
    for item in present:
        merged = merged.union(item)
    return merged


def compute_tier(
    project_root: Path,
    base_branch: str,
    repository_visibility: str,
    labels: Iterable[str] = (),
) -> tuple[Assessment, dict[str, Any]]:
    """Compute the tier for the working tree of ``project_root``."""
    label_values = tuple(labels)
    refs = base_refs(project_root, base_branch)
    origin_configured = (
        _git(project_root, "remote", "get-url", "origin").returncode == 0
    )
    target = Target(
        base_branch,
        repository_visibility,
        base_published=base_published_on_origin(project_root, base_branch),
        origin_configured=origin_configured,
    )
    assessment = assess(
        changed_paths(project_root, refs),
        label_values,
        target,
        effective_config(project_root, refs),
    )
    inputs: dict[str, Any] = {
        "base_refs": {
            ref: _git_ok(project_root, "rev-parse", ref).strip() for ref in refs
        },
        "labels": sorted(
            {item.strip().casefold() for item in label_values if item.strip()}
        ),
        "labels_source": (
            "caller; labels can only raise the tier. Authoritative pull-request "
            "labels are read by asf land (step 2)"
        ),
        "target": {
            "base_branch": target.base_branch,
            "repository_visibility": target.repository_visibility,
            "base_published": target.base_published,
        },
    }
    return assessment, inputs
