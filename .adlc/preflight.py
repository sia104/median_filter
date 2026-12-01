"""Deterministic repository and ASF core preflight checks."""

from __future__ import annotations

import argparse
import json
import platform
import re
import shutil
import subprocess
import tomllib
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from adlc_config import ConfigError, load_config
from constitution import CONSTITUTION_FILE, constitution_weakening
from external_skills import lock_issues
from gitops import GitOpsError, git_identity, is_project_repository

EXPECTED_ADLC_VERSION = "ASF-V1-dev"
REQUIRED_SKILLS = ("spec-it", "implement-it", "test-it", "retrospect-it")


def command_output(project_root: Path, *command: str) -> str | None:
    try:
        result = subprocess.run(
            command,
            cwd=project_root,
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return None
    return result.stdout.strip()


def command_succeeds(project_root: Path, *command: str) -> bool:
    try:
        subprocess.run(
            command, cwd=project_root, check=True, capture_output=True, timeout=10
        )
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return False
    return True


def remote_name(remote: str | None) -> str | None:
    if not remote:
        return None
    if "://" in remote:
        path = urlsplit(remote).path
    elif ":" in remote:
        path = remote.split(":", 1)[1]
    else:
        path = remote
    name = Path(path).name
    return name.removesuffix(".git") or None


def sanitized_remote(remote: str | None) -> str | None:
    if not remote or "://" not in remote:
        return remote
    parsed = urlsplit(remote)
    if not parsed.hostname:
        return None
    host = parsed.hostname
    if parsed.port:
        host = f"{host}:{parsed.port}"
    return parsed._replace(netloc=host, query="", fragment="").geturl()


def issue(
    code: str,
    message: str,
    *,
    severity: str = "error",
    human_approval: bool = False,
) -> dict[str, Any]:
    return {
        "code": code,
        "severity": severity,
        "message": message,
        "requires_human_approval": human_approval,
    }


def normalize_command(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def workflow_run_commands(workflow_text: str) -> set[str]:
    commands: list[str] = []
    lines = workflow_text.splitlines()
    index = 0
    while index < len(lines):
        line = lines[index]
        match = re.match(r"^(\s*)run:\s*(.*)$", line)
        if match is None:
            index += 1
            continue
        indent = len(match.group(1))
        rest = match.group(2).strip()
        if rest in {">", "|", ">-", "|-"}:
            parts: list[str] = []
            index += 1
            while index < len(lines):
                child = lines[index]
                if child.strip() and len(child) - len(child.lstrip(" ")) <= indent:
                    break
                parts.append(child.strip())
                index += 1
            commands.append(normalize_command(" ".join(parts)))
            continue
        commands.append(normalize_command(rest.strip("'\"")))
        index += 1
    return set(commands)


def evidence_locality_issues(project_root: Path) -> list[dict[str, Any]]:
    problems: list[dict[str, Any]] = []
    ignored = command_output(
        project_root, "git", "check-ignore", ".adlc/evidence/example.json"
    )
    if ignored is None:
        problems.append(
            issue(
                "adlc-evidence-not-ignored",
                ".adlc/evidence/ must be ignored by Git",
            )
        )
    tracked = command_output(project_root, "git", "ls-files", ".adlc/evidence")
    if tracked:
        problems.append(
            issue(
                "adlc-evidence-tracked",
                ".adlc/evidence/ contains tracked files",
            )
        )
    return problems


# Tool configuration files that take precedence over a protected pyproject.toml.
SHADOWING_CONFIGS = (
    "pytest.ini",
    ".pytest.ini",
    "tox.ini",
    "setup.cfg",
    "mypy.ini",
    ".mypy.ini",
    "ruff.toml",
    ".ruff.toml",
)
# Files tools resolve for configuration, and the text that makes each one a
# tool configuration (an empty tuple means the file always is one).
SHADOW_MARKERS: dict[str, tuple[str, ...]] = {
    "pytest.ini": (),
    ".pytest.ini": (),
    "mypy.ini": (),
    ".mypy.ini": (),
    "ruff.toml": (),
    ".ruff.toml": (),
    "tox.ini": ("[pytest]",),
    "setup.cfg": ("[tool:pytest]", "[mypy"),
    "pyproject.toml": ("[tool.pytest", "[tool.mypy", "[tool.ruff"),
    "conftest.py": ("addopts", "pytest_collection_modifyitems", "collect_ignore"),
}
COLLECT_ONLY = re.compile(r"--collect-only|(?<![\w-])--co(?![\w-])")


PROTECTED_TOOLS = ("mypy", "ruff", "pytest")


def collects_only(relative: str, text: str) -> bool:
    """Whether a protected config makes pytest collect without running tests.

    TOML files are judged by their parsed pytest options, so comments that
    merely mention the flag are fine; an unparsable file counts as weakening.
    """
    if not relative.endswith(".toml"):
        return bool(COLLECT_ONLY.search(text))
    try:
        tools = tomllib.loads(text).get("tool", {})
    except tomllib.TOMLDecodeError:
        return True
    pytest_table = tools.get("pytest", {}) if isinstance(tools, dict) else {}
    options = (
        pytest_table.get("ini_options", {}) if isinstance(pytest_table, dict) else {}
    )
    addopts = options.get("addopts", "") if isinstance(options, dict) else ""
    values = addopts if isinstance(addopts, list) else [addopts]
    return any(COLLECT_ONLY.search(str(item)) for item in values)


ROOT_MYPY_SOURCES = ("mypy.ini", ".mypy.ini", "pyproject.toml", "setup.cfg")


def root_mypy_configuration(project_root: Path, ref: str | None) -> dict[str, str]:
    """Mypy settings discovered from the project root (where gates run mypy).

    ``ref=None`` reads the working tree. Only the mypy-relevant part of shared
    files is returned, so unrelated edits to them do not matter.
    """
    found: dict[str, str] = {}
    for name in ROOT_MYPY_SOURCES:
        if ref is None:
            path = project_root / name
            text = path.read_text(encoding="utf-8") if path.is_file() else None
        else:
            text = command_output(project_root, "git", "show", f"{ref}:{name}")
        if text is None:
            continue
        if name == "pyproject.toml":
            try:
                table = tomllib.loads(text).get("tool", {}).get("mypy")
            except tomllib.TOMLDecodeError:
                found[name] = "<unparsable>"
                continue
            if table is not None:
                found[name] = json.dumps(table, sort_keys=True)
        elif name == "setup.cfg":
            sections = re.findall(r"^\[mypy[^\]]*\][^\[]*", text, re.M)
            if sections:
                found[name] = "".join(section.strip() for section in sections)
        else:
            found[name] = text.strip()
    return found


def protected_tool_tables(text: str) -> dict[str, Any]:
    """The [tool.mypy], [tool.ruff] and [tool.pytest] tables of a TOML file.

    Any change to them, including overrides that keep every protected
    fragment, needs explicit human approval on the base branch.
    """
    tools = tomllib.loads(text).get("tool", {})
    if not isinstance(tools, dict):
        return {}
    return {name: tools.get(name) for name in PROTECTED_TOOLS}


def shadowing_configs(protected: Path) -> list[Path]:
    """Tool configuration that the protected gates would resolve instead of,
    or on top of, the protected file.

    pytest and mypy configuration is resolved from the gate's invocation
    (the protected directory and its ``tests`` directory); ruff configuration
    and pytest hooks in ``conftest.py`` apply to every file below them.
    """
    top = {protected.parent, protected.parent / "tests"}
    found: list[Path] = []
    for path in sorted(protected.parent.rglob("*")):
        parts = set(path.relative_to(protected.parent).parts)
        if parts & {".venv", "evidence", "__pycache__"} or any(
            part.endswith("_cache") for part in parts
        ):
            continue
        if path == protected or not path.is_file() or path.name not in SHADOW_MARKERS:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            found.append(path)
            continue
        hierarchical = path.name in {"ruff.toml", ".ruff.toml"} or (
            path.name == "pyproject.toml" and "[tool.ruff" in text
        )
        if path.name == "conftest.py":
            hierarchical = any(item in text for item in SHADOW_MARKERS["conftest.py"])
        markers = SHADOW_MARKERS[path.name]
        resolved_here = path.parent in top and (
            not markers or any(item in text for item in markers)
        )
        if hierarchical or resolved_here:
            found.append(path)
    return found


def workflow_triggers(text: str) -> str:
    """The top-level ``on:`` block of a workflow, normalized for comparison."""
    lines = text.splitlines()
    collected: list[str] = []
    inside = False
    for line in lines:
        top_level = bool(line) and not line[0].isspace()
        if top_level and inside and line.startswith("-"):
            collected.append(line.rstrip())  # a block sequence at column 0
            continue
        if top_level:
            key = line.split(":", 1)[0].strip().strip("'\"")
            if inside:
                break
            if key in {"on", "true"}:
                inside = True
                collected.append(line.strip())
            continue
        if inside and line.strip() and not line.strip().startswith("#"):
            collected.append(line.rstrip())
    return "\n".join(collected)


QUALITY_GATE_ISSUE_CODES = frozenset(
    {
        "missing-quality-gate-baseline",
        "quality-gate-baseline-unreadable",
        "quality-gate-baseline-weakened",
        "quality-gate-weakened",
        "quality-gate-configuration-changed",
        "constitution-weakened",
        "external-skill-unpinned",
    }
)


def gate_identities(baseline: dict[str, Any]) -> set[tuple[str, str, str]]:
    identities: set[tuple[str, str, str]] = set()
    gates = baseline.get("required_gates", [])
    for gate in gates if isinstance(gates, list) else []:
        if isinstance(gate, dict):
            identities.add(
                (
                    str(gate.get("name")),
                    str(gate.get("command")),
                    str(gate.get("execution_mode", "argv")),
                )
            )
    return identities


def baseline_weakening(
    base_baseline: dict[str, Any], baseline: dict[str, Any]
) -> list[str]:
    """Describe every way ``baseline`` is less strict than ``base_baseline``."""
    findings: list[str] = []
    removed_commands = sorted(
        set(base_baseline.get("required_commands", []))
        - set(baseline.get("required_commands", []))
    )
    findings.extend(f"required command removed: {item}" for item in removed_commands)
    removed_gates = sorted(gate_identities(base_baseline) - gate_identities(baseline))
    findings.extend(
        f"required gate removed or changed: {item[0]}" for item in removed_gates
    )
    for relative, fragments in base_baseline.get("required_fragments", {}).items():
        kept = set(baseline.get("required_fragments", {}).get(relative, []))
        if not set(fragments).issubset(kept):
            findings.append(f"protected fragments removed for {relative}")
    if base_baseline.get("workflow") != baseline.get("workflow"):
        findings.append("quality-gate workflow path changed")
    return findings


class TrustedBaseError(RuntimeError):
    """No comparison base independent of the candidate could be established."""


def remote_default(project_root: Path) -> tuple[str, str] | None:
    """The real ``origin``'s default branch and its tip (``None`` without one).

    The configured base branch is part of the candidate change, so the remote
    is asked directly instead of trusting configuration or cached refs.
    """
    if not command_succeeds(project_root, "git", "remote", "get-url", "origin"):
        return None
    listing = command_output(
        project_root, "git", "ls-remote", "--symref", "origin", "HEAD"
    )
    if listing is None:
        raise TrustedBaseError("cannot read the default branch of origin")
    branch: str | None = None
    tip: str | None = None
    for line in listing.splitlines():
        if line.startswith("ref: refs/heads/") and line.endswith("\tHEAD"):
            branch = line.removeprefix("ref: refs/heads/").removesuffix("\tHEAD")
        elif line.endswith("\tHEAD"):
            tip = line.split("\t", 1)[0]
    if branch is None or tip is None:
        heads = command_output(project_root, "git", "ls-remote", "--heads", "origin")
        if heads is None or heads.strip():
            raise TrustedBaseError(
                "origin has branches but no resolvable default branch (HEAD)"
            )
        return None  # an empty remote has no default branch yet
    return branch, tip


def remote_default_branch(project_root: Path) -> str | None:
    default = remote_default(project_root)
    return default[0] if default else None


def trusted_base_refs(project_root: Path, base_branch: str) -> list[str]:
    """Comparison refs for ``base_branch``; raises if the base is not trustworthy."""
    remote = remote_default(project_root)
    refs = base_refs_for(project_root, base_branch)
    if remote is None:
        return refs
    default, tip = remote
    if default != base_branch:
        raise TrustedBaseError(
            f"configured base {base_branch!r} is not origin's default branch {default!r}"
        )
    tracking = f"refs/remotes/origin/{default}"
    local_tip = command_output(project_root, "git", "rev-parse", "--verify", tracking)
    if tracking not in refs or local_tip != tip:
        raise TrustedBaseError(
            f"origin/{default} is not up to date with origin; fetch it before "
            "comparing quality gates or computing the tier"
        )
    local = f"refs/heads/{base_branch}"
    if local in refs:
        local_head = command_output(project_root, "git", "rev-parse", "--verify", local)
        if local_head != tip and command_succeeds(
            project_root, "git", "merge-base", "--is-ancestor", local, tracking
        ):
            refs.remove(local)  # strictly behind the verified origin tip
    return refs


def base_refs_for(project_root: Path, base_branch: str) -> list[str]:
    """Existing local and remote-tracking refs of the configured base branch."""
    candidates = [f"refs/heads/{base_branch}", f"refs/remotes/origin/{base_branch}"]
    return [
        ref
        for ref in dict.fromkeys(candidates)
        if command_succeeds(
            project_root, "git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"
        )
    ]


# Textual (not structural) detection of conditional or failure-tolerant
# execution, including quoted keys, flow mappings and YAML merge keys.
CONDITIONAL_EXECUTION = re.compile(
    r"""(?:^|[\s{,])["']?(?:if|continue-on-error|env|defaults|working-directory|shell"""
    r"""|ref|repository)"""
    r"""["']?\s*:|<<\s*:|GITHUB_ENV""",
    re.M,
)


def quality_gate_issues(
    project_root: Path, adlc_root: Path, base_branch: str
) -> list[dict[str, Any]]:
    """Report quality-gate weakening. Every finding is a hard error."""
    baseline_path = adlc_root / "quality-gates.json"
    try:
        baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return [issue("missing-quality-gate-baseline", "Quality-gate baseline missing")]
    if not isinstance(baseline, dict):
        return [issue("missing-quality-gate-baseline", "Quality-gate baseline invalid")]

    problems: list[dict[str, Any]] = []
    try:
        relative_baseline = baseline_path.relative_to(project_root).as_posix()
    except ValueError:
        relative_baseline = ""
    try:
        refs = trusted_base_refs(project_root, base_branch) if relative_baseline else []
    except TrustedBaseError as error:
        return [issue("quality-gate-baseline-unreadable", str(error))]
    if not refs:
        problems.append(
            issue(
                "quality-gate-baseline-unreadable",
                f"Quality gates cannot be compared: base branch {base_branch!r} "
                "has no commit or the baseline is outside the project",
            )
        )
    for ref in refs:
        if not command_succeeds(
            project_root, "git", "cat-file", "-e", f"{ref}:{relative_baseline}"
        ):
            problems.append(
                issue(
                    "quality-gate-baseline-unreadable",
                    f"{ref} has no {relative_baseline}; commit the core to the base "
                    "branch first (explicit first install)",
                )
            )
            continue
        base_text = command_output(
            project_root, "git", "show", f"{ref}:{relative_baseline}"
        )
        try:
            base_baseline = json.loads(base_text or "")
        except json.JSONDecodeError:
            base_baseline = None
        if not isinstance(base_baseline, dict):
            problems.append(
                issue(
                    "quality-gate-baseline-unreadable",
                    f"Quality-gate baseline on {ref} cannot be read for comparison",
                )
            )
            continue
        for finding in baseline_weakening(base_baseline, baseline):
            problems.append(
                issue(
                    "quality-gate-baseline-weakened",
                    f"Quality-gate baseline is less strict than {ref}: {finding}",
                    human_approval=True,
                )
            )
    workflow = project_root / baseline.get("workflow", "")
    workflow_text = workflow.read_text(encoding="utf-8") if workflow.is_file() else ""
    for ref in refs:
        base_workflow = command_output(
            project_root, "git", "show", f"{ref}:{baseline.get('workflow', '')}"
        )
        if base_workflow is not None and workflow_triggers(base_workflow) != (
            workflow_triggers(workflow_text)
        ):
            problems.append(
                issue(
                    "quality-gate-weakened",
                    f"{baseline.get('workflow')} triggers differ from {ref}",
                    human_approval=True,
                )
            )
    if CONDITIONAL_EXECUTION.search(workflow_text):
        problems.append(
            issue(
                "quality-gate-weakened",
                f"{baseline.get('workflow')} uses `if:`, `continue-on-error:`, `env:`, "
                "`defaults:`, `working-directory:`, `shell:`, GITHUB_ENV or a YAML "
                "merge key; required commands must run unconditionally, in the "
                "default directory and environment, and fail the job",
                human_approval=True,
            )
        )
    workflow_commands = workflow_run_commands(workflow_text)
    normalized_workflow_commands = {
        normalize_command(command) for command in workflow_commands
    }
    for command in baseline.get("required_commands", []):
        if normalize_command(command) not in normalized_workflow_commands:
            problems.append(
                issue(
                    "quality-gate-weakened",
                    f"Required CI command is absent: {command}",
                    human_approval=True,
                )
            )

    for relative, fragments in baseline.get("required_fragments", {}).items():
        target = project_root / relative
        text = target.read_text(encoding="utf-8") if target.is_file() else ""
        for shadow in shadowing_configs(target):
            shadow_relative = shadow.relative_to(project_root).as_posix()
            if refs and all(
                command_output(project_root, "git", "show", f"{ref}:{shadow_relative}")
                == shadow.read_text(encoding="utf-8").strip()
                for ref in refs
            ):
                continue  # already approved on the base branch
            problems.append(
                issue(
                    "quality-gate-configuration-changed",
                    f"{shadow.relative_to(project_root).as_posix()} would override "
                    f"the protected settings of {relative}",
                    human_approval=True,
                )
            )
        for ref in refs if relative.endswith(".toml") else []:
            base_text = command_output(project_root, "git", "show", f"{ref}:{relative}")
            if base_text is None:
                continue
            try:
                changed = protected_tool_tables(base_text) != protected_tool_tables(
                    text
                )
            except tomllib.TOMLDecodeError:
                changed = True
            if changed:
                problems.append(
                    issue(
                        "quality-gate-configuration-changed",
                        f"{relative} changes protected tool settings relative to {ref}",
                        human_approval=True,
                    )
                )
        if collects_only(relative, text):
            problems.append(
                issue(
                    "quality-gate-configuration-changed",
                    f"{relative} makes pytest collect tests without running them",
                    human_approval=True,
                )
            )
        for fragment in fragments:
            if fragment not in text:
                problems.append(
                    issue(
                        "quality-gate-configuration-changed",
                        f"Protected quality-gate setting is absent from {relative}",
                        human_approval=True,
                    )
                )
    current_mypy = root_mypy_configuration(project_root, None)
    for ref in refs:
        if root_mypy_configuration(project_root, ref) != current_mypy:
            problems.append(
                issue(
                    "quality-gate-configuration-changed",
                    f"mypy configuration discovered from the project root differs "
                    f"from {ref}",
                    human_approval=True,
                )
            )
    for finding in constitution_weakening(project_root, refs, adlc_root):
        problems.append(
            issue(
                "constitution-weakened",
                f"{CONSTITUTION_FILE}: {finding}; articles may be added but not "
                "removed or changed without human approval on the base branch",
                human_approval=True,
            )
        )
    for finding in lock_issues(project_root, refs):
        problems.append(issue("external-skill-unpinned", f"external skill: {finding}"))
    return problems


def run_preflight(
    project_root: Path, adlc_root: Path, base_branch: str | None = None
) -> dict[str, Any]:
    project_root = project_root.resolve()
    adlc_root = adlc_root.resolve()
    problems: list[dict[str, Any]] = []
    try:
        config = load_config(adlc_root)
    except ConfigError as error:
        config = None
        problems.append(issue("invalid-adlc-config", str(error)))
    remote = command_output(project_root, "git", "config", "--get", "remote.origin.url")
    branch = command_output(project_root, "git", "branch", "--show-current")
    base = base_branch or (config.base_branch if config else "main")
    status = command_output(project_root, "git", "status", "--porcelain")
    version_path = adlc_root / "VERSION"
    version = (
        version_path.read_text(encoding="utf-8").strip()
        if version_path.is_file()
        else None
    )
    ci_files = sorted((project_root / ".github" / "workflows").glob("*.y*ml"))
    if not is_project_repository(project_root):
        problems.append(
            issue(
                "missing-project-git-repository",
                "Project root is not the top level of a Git repository",
            )
        )
    try:
        git_identity(project_root)
    except GitOpsError as error:
        problems.append(issue("missing-git-identity", str(error)))

    repository_name = remote_name(remote)
    if repository_name and repository_name.casefold() != project_root.name.casefold():
        problems.append(
            issue(
                "repository-identity-mismatch",
                f"Directory {project_root.name!r} does not match remote {repository_name!r}",
                severity="warning",
            )
        )
    if not remote:
        problems.append(issue("missing-remote", "Git remote origin is not configured"))
    if not branch:
        problems.append(
            issue("missing-current-branch", "Current Git branch is unknown")
        )
    if branch == base:
        problems.append(
            issue(
                "on-base-branch",
                "A feature branch is required before implementation",
                severity="warning",
            )
        )
    if status:
        problems.append(
            issue(
                "dirty-working-tree",
                "Working tree contains uncommitted changes",
                severity="warning",
            )
        )
    if version != EXPECTED_ADLC_VERSION:
        problems.append(
            issue(
                "unknown-adlc-version",
                f"Expected {EXPECTED_ADLC_VERSION}, found {version!r}",
            )
        )

    missing_skills = [
        name
        for name in REQUIRED_SKILLS
        if not (project_root / ".codex" / "skills" / name / "SKILL.md").is_file()
    ]
    for name in missing_skills:
        problems.append(
            issue("missing-required-skill", f"Missing required skill: {name}")
        )
    if not ci_files:
        problems.append(issue("missing-ci", "No CI workflow is present"))
    for required in ("evidence.py", "lifecycle.py", "preflight.py"):
        if not (adlc_root / required).is_file():
            problems.append(
                issue("missing-evidence-subsystem", f"Missing .adlc/{required}")
            )

    expected_tools = ["git", "python3"]
    if (project_root / "uv.lock").is_file():
        expected_tools.append("uv")
    for tool in expected_tools:
        if shutil.which(tool) is None:
            problems.append(
                issue("missing-tool", f"Required tool is unavailable: {tool}")
            )
    problems.extend(evidence_locality_issues(project_root))
    problems.extend(quality_gate_issues(project_root, adlc_root, base))

    return {
        "schema_version": "1.0",
        "repository": {
            "project_name": project_root.name,
            "remote": sanitized_remote(remote),
            "remote_name": repository_name,
            "base_branch": base,
            "current_branch": branch,
            "working_tree_clean": not bool(status),
        },
        "adlc": {
            "version": version,
            "required_skills": list(REQUIRED_SKILLS),
            "ci_configuration_present": bool(ci_files),
            "evidence_subsystem_present": (adlc_root / "evidence.py").is_file(),
            "repository_visibility": (
                config.repository_visibility if config is not None else None
            ),
        },
        "tooling": {
            "python": platform.python_version(),
            "git": command_output(project_root, "git", "--version"),
            "uv": command_output(project_root, "uv", "--version"),
        },
        "issues": problems,
        "ok": not any(problem["severity"] == "error" for problem in problems),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", default=".")
    parser.add_argument("--adlc-root", default=".adlc")
    parser.add_argument("--base-branch")
    args = parser.parse_args()
    report = run_preflight(
        Path(args.project_root), Path(args.adlc_root), args.base_branch
    )
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["ok"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
