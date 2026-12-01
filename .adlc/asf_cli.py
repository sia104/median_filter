"""The ``asf`` command line: the only writer of ASF run state.

Every command of specification §13 steps 1-7 is implemented. A placeholder for
future work would exit 3 with "not implemented", so that nothing passes silently.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

import attest
import evidence
import factory_eval
import governance
import holdouts
import lab
import landing
import release
import sandbox
import tasks
from adlc_config import ConfigError, load_config
from evidence import EvidenceError
from external_skills import (
    ExternalSkillError,
    lock_issues,
    upstream_issues,
    vendor_skill,
)
from lifecycle import STATES
from plan_check import plan_issues, requirements, spec_issues
from preflight import TrustedBaseError, trusted_base_refs
from project_gates import GateConfigError, add_gate, write_project_gates
from risk import RiskError, compute_tier

EXIT_ERROR = 2
EXIT_FAILED = 1
EXIT_NOT_IMPLEMENTED = 3
CORE_DIRECTORY = ".adlc"

# Every command is implemented; a future placeholder exits 3, never passes.
NOT_IMPLEMENTED: dict[tuple[str, ...], int] = {}


def project_root_for(value: str | None) -> Path:
    if value:
        return Path(value).resolve()
    try:
        top = subprocess.run(
            ("git", "rev-parse", "--show-toplevel"),
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return Path.cwd().resolve()
    return Path(top).resolve()


def _root(args: argparse.Namespace) -> Path:
    return Path(args.root).resolve()


def run_new(args: argparse.Namespace) -> int:
    evidence.create_run(args)
    return 0


def run_show(args: argparse.Namespace) -> int:
    evidence.show_command(args)
    return 0


def run_validate(args: argparse.Namespace) -> int:
    evidence.validate_command(args)
    return 0


def run_transition(args: argparse.Namespace) -> int:
    lifecycle = evidence.transition_run(
        _root(args), Path.cwd(), args.run_id, args.target, args.reason, args.evidence
    )
    print(json.dumps(lifecycle, indent=2, sort_keys=True))
    return 0


def run_resume(args: argparse.Namespace) -> int:
    lifecycle = evidence.resume_run(
        _root(args), Path.cwd(), args.run_id, args.reason, args.article
    )
    print(json.dumps(lifecycle, indent=2, sort_keys=True))
    return 0


def ruling_record(args: argparse.Namespace) -> int:
    evidence.ruling_record(
        _root(args), Path.cwd(), args.run_id, args.article, args.summary, args.evidence
    )
    print("ruling recorded")
    return 0


def spec_record(args: argparse.Namespace) -> int:
    digest = evidence.spec_record(_root(args), Path.cwd(), args.run_id, args.path)
    print(digest)
    return 0


def _read_spec(path_value: str) -> tuple[Path, str]:
    path = Path(path_value)
    try:
        return path, path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise EvidenceError(f"cannot read the specification: {error}") from error


def _report(problems: list[str], success: str) -> int:
    for problem in problems:
        print(f"error: {problem}", file=sys.stderr)
    if not problems:
        print(success)
    return EXIT_FAILED if problems else 0


def spec_lint(args: argparse.Namespace) -> int:
    _, text = _read_spec(args.path)
    found = len(requirements(text))
    return _report(spec_issues(text), f"{found} requirements, all in EARS form")


def plan_check(args: argparse.Namespace) -> int:
    path, text = _read_spec(args.path)
    problems, summary = plan_issues(text, path.parent)
    return _report(
        problems,
        f"{len(summary.get('tasks', []))} tasks cover "
        f"{len(summary.get('requirements', []))} requirements",
    )


def review_record(args: argparse.Namespace) -> int:
    entry = evidence.review_record(
        _root(args),
        Path.cwd(),
        args.run_id,
        {"provider": args.provider, "model": args.model, "effort": args.effort},
        Path(args.file),
        args.implementer,
        args.kind,
    )
    print(json.dumps(entry, indent=2, sort_keys=True))
    return 0


def land(args: argparse.Namespace) -> int:
    record = landing.land(_root(args), Path.cwd(), args.run_id)
    print(f"landed {args.run_id}: {record['pull_request']} at {record['head']}")
    print(f"attestation sha256 {record['sha256']}")
    return 0


def retro_record(args: argparse.Namespace) -> int:
    count = landing.retro_record(
        _root(args), args.run_id, Path(args.file) if args.file else None, args.none
    )
    print(f"{count} lessons recorded" if count else "no lessons recorded")
    return 0


def _named(value: str) -> tuple[str, str]:
    name, separator, command = value.partition("=")
    if not separator:
        raise EvidenceError(f"expected NAME=COMMAND, got {value!r}")
    return name.strip(), command.strip()


def gates_init(args: argparse.Namespace) -> int:
    try:
        write_project_gates(Path.cwd(), [_named(item) for item in args.verify])
    except GateConfigError as error:
        raise EvidenceError(str(error)) from error
    print("project gates written: .adlc/quality-gates.json, .github/workflows/adlc.yml")
    return 0


def gates_add(args: argparse.Namespace) -> int:
    try:
        add_gate(Path.cwd(), args.name, args.command, ci=not args.local_only)
    except (GateConfigError, OSError, ValueError, KeyError) as error:
        raise EvidenceError(f"cannot add the gate: {error}") from error
    print(f"gate {args.name} added")
    return 0


def holdout_seal(args: argparse.Namespace) -> int:
    count = holdouts.seal(_root(args), Path.cwd(), args.run_id, Path(args.file))
    print(f"{count} holdout scenarios sealed")
    return 0


def holdout_evaluate(args: argparse.Namespace) -> int:
    outcome = holdouts.evaluate(_root(args), Path.cwd(), args.run_id)
    print(json.dumps(outcome, indent=2, sort_keys=True))
    return 0 if outcome["passed"] else EXIT_FAILED


def sandbox_exec(args: argparse.Namespace) -> int:
    command = list(args.command)
    if command[:1] == ["--"]:
        command = command[1:]
    return sandbox.execute(
        _root(args), Path.cwd(), args.run_id, command, not args.no_network
    )


def task_command(args: argparse.Namespace) -> int:
    root, project_root = _root(args), Path.cwd()
    if args.task_command in ("list", "next"):
        manifest = evidence.load_run(root, args.run_id)
        plan = tasks.plan_tasks(project_root, manifest)
        value: object = (
            tasks.states(manifest, plan)
            if args.task_command == "list"
            else tasks.ready(manifest, plan)
        )
    elif args.task_command == "recover":
        value = tasks.recover(root, args.run_id, args.stale_minutes)
    else:
        value = tasks.move(
            root,
            project_root,
            args.run_id,
            args.task_id,
            args.task_command,
            worker=getattr(args, "worker", None),
            reason=getattr(args, "reason", None),
        )
    print(json.dumps(value, indent=2, sort_keys=True))
    return 0


def keys_init(args: argparse.Namespace) -> int:
    try:
        line = attest.init_key()
    except attest.AttestError as error:
        raise EvidenceError(str(error)) from error
    if args.write:
        signers = Path.cwd() / attest.ALLOWED_SIGNERS
        present = signers.read_text("utf-8").splitlines() if signers.is_file() else []
        if line not in present:
            signers.parent.mkdir(parents=True, exist_ok=True)
            with signers.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        print(f"added this host's key to {attest.ALLOWED_SIGNERS}; land it via a PR")
    print(line)
    return 0


def audit(args: argparse.Namespace) -> int:
    try:
        base = args.base or f"origin/{load_config(_root(args)).base_branch}"
        report = attest.audit(Path.cwd(), base)
    except (attest.AttestError, ConfigError) as error:
        raise EvidenceError(str(error)) from error
    print(json.dumps(report, indent=2, sort_keys=True))
    return EXIT_FAILED if report["gaps"] else 0


def readme_record(args: argparse.Namespace) -> int:
    entry = governance.readme_record(
        _root(args),
        Path.cwd(),
        args.run_id,
        args.provider,
        args.model,
        args.result == "pass",
        Path(args.file),
    )
    print(json.dumps(entry, indent=2, sort_keys=True))
    return 0


def github_protect(args: argparse.Namespace) -> int:
    try:
        branch = load_config(_root(args)).base_branch
    except ConfigError as error:
        raise EvidenceError(str(error)) from error
    checks = args.check or governance.workflow_jobs(Path.cwd())
    print(json.dumps(governance.protect(Path.cwd(), branch, checks), indent=2))
    return 0


def lesson_recurring(args: argparse.Namespace) -> int:
    groups = governance.recurring(_root(args), args.min)
    for group in groups:
        if args.propose:
            path = governance.propose(Path.cwd(), group, args.open_pr)
            group["proposal"] = str(path.relative_to(Path.cwd()))
    print(json.dumps(groups, indent=2, sort_keys=True))
    return 0


def release_status(args: argparse.Namespace) -> int:
    try:
        base = args.base or f"origin/{load_config(_root(args)).base_branch}"
    except ConfigError as error:
        raise EvidenceError(str(error)) from error
    report = release.status(_root(args), Path.cwd(), base)
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["releasable"] else EXIT_FAILED


def lab_command(args: argparse.Namespace) -> int:
    try:
        action = (args.command_group, getattr(args, "action", None))
        value: object
        if action == ("board", "post"):
            value = {"id": lab.post(args.lab, args.agent, args.text, args.reply_to)}
        elif action == ("board", "list"):
            value = lab.posts(args.lab, args.mentions)
        elif action == ("board", "serve"):
            print(f"serving the {args.lab} board on http://{args.host}:{args.port}/")
            lab.serve(args.lab, args.host, args.port)
            return 0
        elif action == ("queue", "request"):
            value = {"id": lab.request(args.lab, args.agent, Path.cwd(), args.branch)}
        elif action == ("queue", "work"):
            goals = lab.read_goals(Path(args.goals))
            done = []
            while (result := lab.work_once(args.lab, Path.cwd(), goals)) is not None:
                done.append(result)
                if args.once:
                    break
            value = done
        else:
            goals = lab.read_goals(Path(args.goals))
            value = {
                "benchmark": goals.benchmark,
                "targets": goals.targets,
                "time_box_hours": goals.time_box_hours,
                "ranking": lab.report(args.lab, goals),
            }
    except (lab.LabError, OSError, subprocess.CalledProcessError) as error:
        raise EvidenceError(str(error)) from error
    print(json.dumps(value, indent=2, sort_keys=True))
    return 0


def eval_suite(args: argparse.Namespace) -> int:
    report = factory_eval.run_suite(Path.cwd(), _root(args), args.update_baseline)
    print(json.dumps(report, indent=2, sort_keys=True))
    return EXIT_FAILED if report["regressions"] or report["failed"] else 0


def decision_go(args: argparse.Namespace) -> int:
    evidence.decision_go(_root(args), Path.cwd(), args.run_id)
    print("go recorded")
    return 0


def gate_run(args: argparse.Namespace) -> int:
    passed = evidence.gate_run(_root(args), Path.cwd(), args.run_id, args.names)
    return 0 if passed else EXIT_FAILED


def gate_check(args: argparse.Namespace) -> int:
    evidence.gate_check(_root(args), Path.cwd(), args.run_id)
    print("all required gates executed, passed and fresh")
    return 0


def tier(args: argparse.Namespace) -> int:
    root = _root(args)
    try:
        config = load_config(root)
        base_branch = config.base_branch
        if args.run_id:
            recorded = evidence.load_run(root, args.run_id)["git"]["base_branch"]
            if recorded != base_branch:
                raise EvidenceError(
                    f"configured base {base_branch!r} differs from the run's recorded "
                    f"base {recorded!r}"
                )
        snapshot = evidence.repository_state(Path.cwd()) if args.run_id else None
        assessment, inputs = compute_tier(
            Path.cwd(), base_branch, config.repository_visibility, args.label
        )
    except (ConfigError, RiskError) as error:
        raise EvidenceError(f"risk tier cannot be computed: {error}") from error
    result = {**assessment.as_dict(), "inputs": inputs}
    if args.run_id and snapshot is not None:
        evidence.record_risk_assessment(root, Path.cwd(), args.run_id, result, snapshot)
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


def skills_verify(args: argparse.Namespace) -> int:
    # The same check as preflight, including pins removed against the base.
    try:
        base_branch = load_config(_root(args)).base_branch
        refs = trusted_base_refs(Path.cwd(), base_branch)
    except (ConfigError, TrustedBaseError) as error:
        raise EvidenceError(f"the base cannot be compared: {error}") from error
    problems = (
        upstream_issues(Path.cwd(), refs)
        if args.upstream
        else lock_issues(Path.cwd(), refs)
    )
    for problem in problems:
        print(f"error: {problem}", file=sys.stderr)
    if not problems:
        print("external skills are pinned, licensed and unmodified")
    return EXIT_FAILED if problems else 0


def skills_vendor(args: argparse.Namespace) -> int:
    try:
        entry = vendor_skill(
            Path.cwd(),
            args.name,
            args.repository,
            args.commit,
            args.source_path,
            args.license,
            args.license_file,
            Path(args.permission_file) if args.permission_file else None,
        )
    except ExternalSkillError as error:
        raise EvidenceError(str(error)) from error
    print(
        f"vendored {entry['name']} at {entry['commit']} ({len(entry['files'])} files)"
    )
    return 0


def size(args: argparse.Namespace) -> int:
    try:
        base_branch = load_config(_root(args)).base_branch
    except ConfigError as error:
        raise EvidenceError(str(error)) from error
    report = evidence.size_report(Path.cwd(), base_branch, args.base)
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["within_budget"] else EXIT_FAILED


def usage_record(args: argparse.Namespace) -> int:
    result = evidence.usage_record(
        _root(args),
        Path.cwd(),
        args.run_id,
        args.role,
        args.provider,
        args.window_used,
        args.turns,
    )
    print(json.dumps(result, sort_keys=True))
    return 0


def usage_check(args: argparse.Namespace) -> int:
    status = evidence.usage_status(_root(args), Path.cwd(), args.run_id)
    print(json.dumps(status, indent=2, sort_keys=True))
    return 0 if status["turns_allowed"] else EXIT_FAILED


def _wrap(
    handler: Callable[[argparse.Namespace], None],
) -> Callable[[argparse.Namespace], int]:
    def run(args: argparse.Namespace) -> int:
        handler(args)
        return 0

    return run


def not_implemented(command: tuple[str, ...]) -> Callable[[argparse.Namespace], int]:
    step = NOT_IMPLEMENTED[command]

    def run(args: argparse.Namespace) -> int:
        del args
        print(
            f"error: asf {' '.join(command)} is not implemented (step {step})",
            file=sys.stderr,
        )
        return EXIT_NOT_IMPLEMENTED

    return run


def _stub(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    command: tuple[str, ...],
    help_text: str,
) -> None:
    parser = subparsers.add_parser(command[-1], help=f"{help_text} (not implemented)")
    parser.add_argument("arguments", nargs=argparse.REMAINDER)
    parser.set_defaults(handler=not_implemented(command))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="asf", description=__doc__, allow_abbrev=False
    )
    parser.add_argument(
        "--project-root", help="project root (default: Git top level of the cwd)"
    )
    commands = parser.add_subparsers(dest="command", required=True)

    run = commands.add_parser("run", help="create and move runs")
    run_commands = run.add_subparsers(dest="run_command", required=True)
    new = run_commands.add_parser("new", help="create a run (state: intake)")
    new.add_argument("--run-id")
    new.add_argument("--project")
    new.add_argument("--harness")
    new.add_argument("--model")
    new.add_argument("--request-file", required=True)
    new.set_defaults(handler=run_new)
    show = run_commands.add_parser("show", help="show the run state")
    show.add_argument("run_id")
    show.set_defaults(handler=run_show)
    validate = run_commands.add_parser("validate", help="validate ledger and hashes")
    validate.add_argument("run_id")
    validate.set_defaults(handler=run_validate)
    transition = run_commands.add_parser(
        "transition", help="take one state-machine edge (guarded by executed facts)"
    )
    transition.add_argument("run_id")
    transition.add_argument("target", choices=STATES)
    transition.add_argument("--reason")
    transition.add_argument("--evidence", action="append", default=[])
    transition.set_defaults(handler=run_transition)
    resume = run_commands.add_parser(
        "resume", help="return from waiting-usage or escalated to the prior state"
    )
    resume.add_argument("run_id")
    resume.add_argument("--reason")
    resume.add_argument(
        "--article", help="constitution article the ruling relies on (escalated)"
    )
    resume.set_defaults(handler=run_resume)

    ruling = commands.add_parser("ruling", help="rulings made under P4")
    ruling_commands = ruling.add_subparsers(dest="ruling_command", required=True)
    ruling_rec = ruling_commands.add_parser(
        "record", help="log a ruling; it must cite a constitution article"
    )
    ruling_rec.add_argument("run_id")
    ruling_rec.add_argument("--article", required=True, help="article ID, e.g. A4")
    ruling_rec.add_argument("--summary", required=True)
    ruling_rec.add_argument("--evidence", action="append", default=[])
    ruling_rec.set_defaults(handler=ruling_record)

    spec = commands.add_parser("spec", help="specification facts")
    spec_commands = spec.add_subparsers(dest="spec_command", required=True)
    spec_rec = spec_commands.add_parser("record", help="freeze the spec path and hash")
    spec_rec.add_argument("run_id")
    spec_rec.add_argument("path")
    spec_rec.set_defaults(handler=spec_record)
    lint = spec_commands.add_parser(
        "lint", help="check REQ-IDs, EARS form and that nothing is left TBD"
    )
    lint.add_argument("path")
    lint.set_defaults(handler=spec_lint)

    plan = commands.add_parser("plan", help="plan facts")
    plan_commands = plan.add_subparsers(dest="plan_command", required=True)
    plan_chk = plan_commands.add_parser(
        "check",
        help="check plan.md and tasks.json beside a spec: REQ coverage, an "
        "acyclic DAG, disjoint files for parallel tasks",
    )
    plan_chk.add_argument("path", help="the specification")
    plan_chk.set_defaults(handler=plan_check)

    decision = commands.add_parser("decision", help="human decisions (interactive)")
    decision_commands = decision.add_subparsers(dest="decision_command", required=True)
    go = decision_commands.add_parser("go", help="the human go for a frozen spec")
    go.add_argument("run_id")
    go.set_defaults(handler=decision_go)

    gate = commands.add_parser("gate", help="executed quality gates")
    gate_commands = gate.add_subparsers(dest="gate_command", required=True)
    gate_exec = gate_commands.add_parser(
        "run", help="execute required gates (all when no name is given)"
    )
    gate_exec.add_argument("run_id")
    gate_exec.add_argument("names", nargs="*")
    gate_exec.set_defaults(handler=gate_run)
    check = gate_commands.add_parser(
        "check", help="fail unless every required gate passed for this HEAD and tree"
    )
    check.add_argument("run_id")
    check.set_defaults(handler=gate_check)

    gates = commands.add_parser("gates", help="the project's own quality gates (§11)")
    gate_config = gates.add_subparsers(dest="gates_command", required=True)
    gates_new = gate_config.add_parser(
        "init",
        help="replace the gates with the project's verify gates plus gitleaks and "
        "Semgrep (a weakening against the base branch is still refused)",
    )
    gates_new.add_argument(
        "--verify",
        action="append",
        default=[],
        help="NAME=COMMAND run locally and in CI (repeatable)",
    )
    gates_new.set_defaults(handler=gates_init)
    gates_more = gate_config.add_parser("add", help="add a required gate")
    gates_more.add_argument("name")
    gates_more.add_argument("command", help="one argv command line (no shell)")
    gates_more.add_argument(
        "--local-only", action="store_true", help="do not add it to CI"
    )
    gates_more.set_defaults(handler=gates_add)

    tier_parser = commands.add_parser(
        "tier", help="compute the risk tier from changed paths, labels and target"
    )
    tier_parser.add_argument(
        "--label", action="append", default=[], help="label (can only raise the tier)"
    )
    tier_parser.add_argument("--run-id", help="also record the assessment in a run")
    tier_parser.set_defaults(handler=tier)

    usage = commands.add_parser("usage", help="usage ledger (§15.4)")
    usage_commands = usage.add_subparsers(dest="usage_command", required=True)
    usage_rec = usage_commands.add_parser(
        "record", help="record subscription usage; pauses the run at the threshold"
    )
    usage_rec.add_argument("run_id")
    usage_rec.add_argument("--role", required=True)
    usage_rec.add_argument("--provider", required=True, help="e.g. claude, codex")
    usage_rec.add_argument(
        "--window-used",
        type=float,
        required=True,
        help="fraction of the current subscription window used, 0 to 1",
    )
    usage_rec.add_argument("--turns", type=int, default=0)
    usage_rec.set_defaults(handler=usage_record)
    usage_chk = usage_commands.add_parser(
        "check", help="exit 0 only if new agent turns may start"
    )
    usage_chk.add_argument("run_id")
    usage_chk.set_defaults(handler=usage_check)

    size_parser = commands.add_parser(
        "size", help="changed lines against the pull-request size budget (§15.4)"
    )
    size_parser.add_argument(
        "--base", help="measure from the merge base with this ref (stacked PRs)"
    )
    size_parser.set_defaults(handler=size)

    evidence_parser = commands.add_parser("evidence", help="attach run evidence")
    evidence_commands = evidence_parser.add_subparsers(
        dest="evidence_command", required=True
    )
    attach = evidence_commands.add_parser(
        "attach", help="attach immutable raw evidence"
    )
    attach.add_argument("run_id")
    attach.add_argument("category", choices=evidence.RAW_CATEGORIES)
    attach.add_argument("file")
    attach.add_argument("--name")
    attach.set_defaults(handler=_wrap(evidence.attach_command))
    identify = evidence_commands.add_parser(
        "identify", help="register a committed repository file without copying it"
    )
    identify.add_argument("run_id")
    identify.add_argument("category", choices=evidence.RAW_CATEGORIES)
    identify.add_argument("file")
    identify.set_defaults(handler=_wrap(evidence.identify_command))
    derive = evidence_commands.add_parser(
        "derive", help="store derived evidence with raw support"
    )
    derive.add_argument("run_id")
    derive.add_argument("category", choices=evidence.DERIVED_CATEGORIES)
    derive.add_argument("file")
    derive.add_argument("--name")
    derive.add_argument("--support", action="append", required=True)
    derive.set_defaults(handler=_wrap(evidence.derived_command))
    reference = evidence_commands.add_parser(
        "reference", help="record an external reference"
    )
    reference.add_argument("run_id")
    reference.add_argument("category", choices=evidence.RAW_CATEGORIES)
    reference.add_argument("uri")
    reference.add_argument("--description", required=True)
    reference.set_defaults(handler=_wrap(evidence.reference_command))
    unverified = evidence_commands.add_parser(
        "unverified", help="record an unverified acceptance criterion"
    )
    unverified.add_argument("run_id")
    unverified.add_argument("criterion")
    unverified.add_argument("--reason", required=True)
    unverified.set_defaults(handler=_wrap(evidence.unverified_command))
    failure = evidence_commands.add_parser(
        "failure", help="record a failure or intervention"
    )
    failure.add_argument("run_id")
    failure.add_argument("--summary", required=True)
    failure.add_argument("--intervention")
    failure.add_argument("--retry", action="store_true")
    failure.add_argument("--deviation", action="store_true")
    failure.add_argument("--evidence", action="append", default=[])
    failure.set_defaults(handler=_wrap(evidence.failure_command))

    lesson = commands.add_parser("lesson", help="candidate lessons")
    lesson_commands = lesson.add_subparsers(dest="lesson_command", required=True)
    lesson_new = lesson_commands.add_parser("create", help="propose a candidate lesson")
    lesson_new.add_argument("lesson_id")
    lesson_new.add_argument("--observation", required=True)
    lesson_new.add_argument("--support", action="append", required=True)
    lesson_new.add_argument("--why", required=True)
    lesson_new.add_argument("--target", choices=evidence.LESSON_TARGETS, required=True)
    lesson_new.set_defaults(handler=_wrap(evidence.lesson_create_command))
    lesson_status = lesson_commands.add_parser(
        "status", help="record a human lesson decision (interactive)"
    )
    lesson_status.add_argument("lesson_id")
    lesson_status.add_argument(
        "status",
        choices=tuple(item for item in evidence.LESSON_STATUSES if item != "proposed"),
    )
    lesson_status.add_argument("--decision-evidence", required=True)
    lesson_status.add_argument("--reason", required=True)
    lesson_status.set_defaults(handler=_wrap(evidence.lesson_status_command))
    lesson_again = lesson_commands.add_parser(
        "recurring", help="lessons whose suggestion recurs across runs (§15.6)"
    )
    lesson_again.add_argument("--min", type=int, default=3)
    lesson_again.add_argument(
        "--propose", action="store_true", help=f"write {governance.PROPOSALS}/*.md"
    )
    lesson_again.add_argument(
        "--open-pr", action="store_true", help="also open a draft PR for each"
    )
    lesson_again.set_defaults(handler=lesson_recurring)
    readme = commands.add_parser("readme", help="the README test (A12)")
    readme_commands = readme.add_subparsers(dest="readme_command", required=True)
    readme_rec = readme_commands.add_parser(
        "record", help="a fresh agent followed only the README; record the result"
    )
    readme_rec.add_argument("run_id")
    readme_rec.add_argument("--provider", required=True)
    readme_rec.add_argument("--model", required=True)
    readme_rec.add_argument("--result", choices=("pass", "fail"), required=True)
    readme_rec.add_argument("--log", dest="file", required=True)
    readme_rec.set_defaults(handler=readme_record)
    github = commands.add_parser("github", help="GitHub repository settings")
    github_commands = github.add_subparsers(dest="github_command", required=True)
    protect = github_commands.add_parser(
        "protect", help="protect the base branch: PRs and CI required (A20)"
    )
    protect.add_argument(
        "--check", action="append", help="required check (default: workflow jobs)"
    )
    protect.set_defaults(handler=github_protect)

    skills = commands.add_parser("skills", help="pinned external skills (§15.3)")
    skill_commands = skills.add_subparsers(dest="skills_command", required=True)
    verify = skill_commands.add_parser(
        "verify", help="fail unless every external skill is pinned and unmodified"
    )
    verify.add_argument(
        "--upstream",
        action="store_true",
        help="also re-fetch each pinned commit and compare the vendored bytes",
    )
    verify.set_defaults(handler=skills_verify)
    vendor = skill_commands.add_parser(
        "vendor", help="vendor an external skill at an exact commit SHA"
    )
    vendor.add_argument("name")
    vendor.add_argument("--repository", required=True)
    vendor.add_argument("--commit", required=True, help="exact 40-character SHA")
    vendor.add_argument(
        "--path", dest="source_path", required=True, help="skill directory upstream"
    )
    vendor.add_argument("--license", required=True, help="SPDX identifier")
    vendor.add_argument(
        "--license-file",
        action="append",
        default=[],
        help="upstream licence file (repeat for NOTICE files)",
    )
    vendor.add_argument(
        "--permission-file",
        help="the author's written permission, if upstream has no licence file "
        "(needs a LicenseRef-* licence)",
    )
    vendor.set_defaults(handler=skills_vendor)

    task = commands.add_parser("task", help="task sub-states of the plan DAG (§8)")
    task_commands = task.add_subparsers(dest="task_command", required=True)
    for name, text in (
        ("list", "every task's state"),
        ("next", "tasks ready to claim: dependencies done, no file overlap in flight"),
    ):
        item = task_commands.add_parser(name, help=text)
        item.add_argument("run_id")
        item.set_defaults(handler=task_command)
    for name, text in (
        ("claim", "claim a ready task"),
        ("start", "the claimed task is running"),
        ("heartbeat", "the task is still running"),
        ("done", "the running task is done"),
        ("fail", "a failed attempt; retried with backoff, then failed"),
    ):
        item = task_commands.add_parser(name, help=text)
        item.add_argument("run_id")
        item.add_argument("task_id")
        if name == "claim":
            item.add_argument("--worker", required=True)
        if name == "fail":
            item.add_argument("--reason", required=True)
        item.set_defaults(handler=task_command)
    recover = task_commands.add_parser(
        "recover", help="re-queue in-flight tasks with a stale heartbeat (resume)"
    )
    recover.add_argument("run_id")
    recover.add_argument("--stale-minutes", type=int, default=30)
    recover.set_defaults(handler=task_command)

    sandbox_parser = commands.add_parser(
        "sandbox", help="builder sandbox on the Linux box (bubblewrap, §6.2)"
    )
    sandbox_commands = sandbox_parser.add_subparsers(
        dest="sandbox_command", required=True
    )
    sandbox_run = sandbox_commands.add_parser(
        "exec", help="run a builder command sandboxed: asf sandbox exec RUN -- CMD"
    )
    sandbox_run.add_argument("run_id")
    sandbox_run.add_argument("--no-network", action="store_true")
    sandbox_run.add_argument("command", nargs=argparse.REMAINDER)
    sandbox_run.set_defaults(handler=sandbox_exec)

    review = commands.add_parser("review", help="review-loop verdicts")
    review_commands = review.add_subparsers(dest="review_command", required=True)
    review_rec = review_commands.add_parser(
        "record",
        help="record a review round; blocking findings return the run to building",
    )
    review_rec.add_argument("run_id")
    review_rec.add_argument("--provider", required=True, help="e.g. codex")
    review_rec.add_argument("--model", required=True)
    review_rec.add_argument("--effort", required=True)
    review_rec.add_argument(
        "--findings",
        dest="file",
        required=True,
        help="JSON list of {severity: P0-P3, title, file?, line?}",
    )
    review_rec.add_argument(
        "--implementer", help="implementer provider, if the run did not record one"
    )
    review_rec.add_argument(
        "--kind",
        choices=("general", "security"),
        default="general",
        help="security: the second, security-focused reviewer for high tier (§7)",
    )
    review_rec.set_defaults(handler=review_record)
    holdout = commands.add_parser("holdout", help="sealed holdout scenarios")
    holdout_commands = holdout.add_subparsers(dest="holdout_command", required=True)
    seal = holdout_commands.add_parser(
        "seal",
        help="check REQ coverage and the red check, then move scenarios into the "
        "sealed store",
    )
    seal.add_argument("run_id")
    seal.add_argument("--scenarios", dest="file", required=True)
    seal.set_defaults(handler=holdout_seal)
    holdout_eval = holdout_commands.add_parser(
        "eval", help="run every sealed scenario through the real interface, 3 times"
    )
    holdout_eval.add_argument("run_id")
    holdout_eval.set_defaults(handler=holdout_evaluate)
    eval_parser = commands.add_parser(
        "eval", help="factory eval suite: benchmarks and ablations vs the baseline (P7)"
    )
    eval_parser.add_argument(
        "--update-baseline",
        action="store_true",
        help="record the results as the baseline, only if nothing regressed",
    )
    eval_parser.set_defaults(handler=eval_suite)
    land_parser = commands.add_parser(
        "land",
        help="re-check the tier gates, require green CI, attest, and merge after "
        "the human confirms",
    )
    land_parser.add_argument("run_id")
    land_parser.set_defaults(handler=land)
    retro = commands.add_parser("retro", help="the run's retrospective (§15.6)")
    retro_commands = retro.add_subparsers(dest="retro_command", required=True)
    retro_rec = retro_commands.add_parser(
        "record", help="append lessons to lessons.jsonl, or record that there are none"
    )
    retro_rec.add_argument("run_id")
    retro_rec.add_argument(
        "--lessons",
        dest="file",
        help="JSON list of {failure, root_cause, fix, suggestion: {kind, text}}",
    )
    retro_rec.add_argument("--none", help="why this run produced no lessons")
    retro_rec.set_defaults(handler=retro_record)
    audit_parser = commands.add_parser(
        "audit",
        help="every merge on the base carries a valid signed attestation (AC8)",
    )
    audit_parser.add_argument("--base", help="default: origin/<base branch>")
    audit_parser.set_defaults(handler=audit)
    release_parser = commands.add_parser("release", help="release mode facts (§6.5)")
    release_commands = release_parser.add_subparsers(
        dest="release_command", required=True
    )
    release_state = release_commands.add_parser(
        "status", help="last tag, changes since, audit and open runs"
    )
    release_state.add_argument("--base", help="default: origin/<base branch>")
    release_state.set_defaults(handler=release_status)
    board = commands.add_parser("board", help="lab message board (§6.3)")
    board.set_defaults(command_group="board")
    board_commands = board.add_subparsers(dest="action", required=True)
    board_post = board_commands.add_parser("post", help="post, or reply one level")
    board_post.add_argument("--agent", required=True, help="e.g. agent-03")
    board_post.add_argument("--text", required=True)
    board_post.add_argument("--reply-to", type=int)
    board_list = board_commands.add_parser("list", help="posts, oldest first")
    board_list.add_argument("--mentions", help="only posts that @mention this agent")
    board_serve = board_commands.add_parser("serve", help="read-only web viewer")
    board_serve.add_argument("--host", default="127.0.0.1")
    board_serve.add_argument("--port", type=int, default=8765)
    queue = commands.add_parser("queue", help="lab resource queue (FIFO, §6.3)")
    queue.set_defaults(command_group="queue")
    queue_commands = queue.add_subparsers(dest="action", required=True)
    queue_request = queue_commands.add_parser(
        "request", help="ask the queue to benchmark a branch at its current commit"
    )
    queue_request.add_argument("--agent", required=True)
    queue_request.add_argument("--branch", required=True)
    queue_work = queue_commands.add_parser(
        "work", help="host only: run queued requests with the GOALS.md benchmark"
    )
    queue_work.add_argument("--goals", required=True)
    queue_work.add_argument("--once", action="store_true")
    lab_parser = commands.add_parser("lab", help="lab report (§6.3)")
    lab_parser.set_defaults(command_group="lab")
    lab_commands = lab_parser.add_subparsers(dest="action", required=True)
    lab_report = lab_commands.add_parser(
        "report", help="branches ranked by queued benchmark results"
    )
    lab_report.add_argument("--goals", required=True)
    for parser_ in (
        board_post,
        board_list,
        board_serve,
        queue_request,
        queue_work,
        lab_report,
    ):
        parser_.add_argument("--lab", required=True)
        parser_.set_defaults(handler=lab_command)
    keys = commands.add_parser("keys", help="attestation signing keys")
    key_commands = keys.add_subparsers(dest="keys_command", required=True)
    key_new = key_commands.add_parser(
        "init", help="create this host's signing key and print its signer line"
    )
    key_new.add_argument(
        "--write", action="store_true", help=f"append it to {attest.ALLOWED_SIGNERS}"
    )
    key_new.set_defaults(handler=keys_init)
    return parser


# Variables that would make Git inspect a different repository, index or
# working tree than the project asf was asked to operate on.
REDIRECTING_GIT_VARIABLES = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_NAMESPACE",
    "GIT_REPLACE_REF_BASE",
    "GIT_NO_REPLACE_OBJECTS",
    "GIT_GRAFT_FILE",
    "GIT_SHALLOW_FILE",
)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    raw = list(sys.argv[1:] if argv is None else argv)
    positional = list(raw)
    while positional and positional[0].startswith("--project-root"):
        del positional[: 1 if "=" in positional[0] else 2]
    for command in NOT_IMPLEMENTED:
        if tuple(positional[: len(command)]) == command:
            return not_implemented(command)(argparse.Namespace())
    if sum(1 for item in raw if item.split("=", 1)[0] == "--project-root") > 1:
        print("error: --project-root may be given only once", file=sys.stderr)
        return EXIT_ERROR
    args = parser.parse_args(raw)
    redirected = sorted(
        name for name in REDIRECTING_GIT_VARIABLES if name in os.environ
    )
    if redirected:
        print(
            f"error: unset {', '.join(redirected)}; asf binds results to the "
            "project's own repository, index and working tree",
            file=sys.stderr,
        )
        return EXIT_ERROR
    invocation = Path.cwd()
    for name in ("request_file", "file", "path", "permission_file"):
        value = getattr(args, name, None)
        if isinstance(value, str) and not Path(value).is_absolute():
            # Input files are relative to where asf was invoked, not the root.
            setattr(args, name, str((invocation / value).resolve()))
    project_root = project_root_for(args.project_root)
    os.chdir(project_root)
    # The core, its gate baseline and the evidence store are always the
    # project's own .adlc directory; there is no override.
    args.root = str(project_root / CORE_DIRECTORY)
    try:
        result: int = args.handler(args)
    except EvidenceError as error:
        print(f"error: {error}", file=sys.stderr)
        return EXIT_ERROR
    return result


if __name__ == "__main__":
    raise SystemExit(main())
