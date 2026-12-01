from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT / ".adlc"))

from risk import (  # noqa: E402
    DEFAULT_WORKFLOW,
    HIGH,
    LOW,
    RiskConfig,
    RiskError,
    Target,
    assess,
    compile_pattern,
    compute_tier,
    parse_workflow,
    redact,
)

DEFAULT_TEXT = (PROJECT_ROOT / DEFAULT_WORKFLOW).read_text(encoding="utf-8")
DEFAULTS = parse_workflow(DEFAULT_TEXT)
PRIVATE = Target("master", "private", base_published=True)


def command(*args: str, cwd: Path) -> str:
    return subprocess.run(
        args,
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
    ).stdout


@pytest.mark.parametrize(
    ("path", "category"),
    [
        ("src/auth/session.py", "auth"),
        ("app/OAuth.ts", "auth"),
        ("web/login_form.tsx", "auth"),
        ("api/passwords.py", "auth"),
        ("svc/payments/charge.go", "payments"),
        ("lib/billing.rb", "payments"),
        ("core/crypto/aes.rs", "crypto"),
        ("keys/server.pem", "crypto"),
        ("db/migrations/0001_init.py", "migrations"),
        ("schema/seed.sql", "migrations"),
        ("deploy/prod.sh", "infra-deploy"),
        ("infra/network.tf", "infra-deploy"),
        ("Dockerfile", "infra-deploy"),
        ("services/api/Dockerfile.prod", "infra-deploy"),
        ("docker-compose.yml", "infra-deploy"),
        ("charts/api/values.yaml", "infra-deploy"),
        ("overlays/production/kustomization.yaml", "infra-deploy"),
        (".github/workflows/ci.yml", "ci"),
        (".github/CODEOWNERS", "ci"),
        (".gitlab-ci.yml", "ci"),
        (".gitlab/ci/test.yml", "ci"),
        ("azure-pipelines.yml", "ci"),
        ("bitbucket-pipelines.yml", "ci"),
        (".travis.yml", "ci"),
        (".asf/WORKFLOW.md", "asf-config"),
        (".asf/gates.toml", "asf-config"),
        (".adlc/evidence.py", "factory-code"),
        (".codex/skills/spec-it/SKILL.md", "factory-code"),
        ("AGENTS.md", "factory-code"),
        ("docs/release-notes.md", "releases"),
        ("fastlane/Fastfile", "releases"),
    ],
)
def test_default_high_risk_paths(path: str, category: str) -> None:
    result = assess([path], [], PRIVATE, DEFAULTS)
    assert result.tier == HIGH
    assert result.reasons[0]["category"] == category
    assert result.reasons[0]["path"] == path


@pytest.mark.parametrize(
    "path",
    [
        "README.md",
        "src/app/main.py",
        "tests/test_main.py",
        "docs/usage.md",
        "web/components/Button.tsx",
        "pyproject.toml",
        "uv.lock",
    ],
)
def test_ordinary_paths_are_low_risk(path: str) -> None:
    assert assess([path], [], PRIVATE, DEFAULTS).tier == LOW


@pytest.mark.parametrize(
    ("pattern", "path", "matches"),
    [
        ("*auth*", "auth.py", True),
        ("*auth*", "a/b/auth/c.py", True),
        ("*auth*", "a/b/c.py", False),
        (".github/**", ".github/workflows/x.yml", True),
        (".github/**", "src/.github/x.yml", False),
        ("infra", "infra/main.tf", True),
        ("infra", "src/infrastructure.py", False),
        ("a/**/b.py", "a/b.py", True),
        ("a/**/b.py", "a/x/y/b.py", True),
        ("a/*/b.py", "a/x/y/b.py", False),
        ("Dockerfile*", "DOCKERFILE", True),
        ("deploy/", "deploy/run.sh", True),
    ],
)
def test_pattern_semantics(pattern: str, path: str, matches: bool) -> None:
    assert bool(compile_pattern(pattern).fullmatch(path)) is matches


@pytest.mark.parametrize("pattern", ["", "/abs/path", "../outside", "a**b"])
def test_invalid_patterns_are_rejected(pattern: str) -> None:
    with pytest.raises(RiskError):
        compile_pattern(pattern)


@pytest.mark.parametrize(
    ("labels", "tier"),
    [
        ([], LOW),
        (["security"], HIGH),
        (["SECURITY"], HIGH),
        (["low-risk"], LOW),
        (["low-risk", "release"], HIGH),
        (["tier:low", "high-risk"], HIGH),
    ],
)
def test_labels_only_raise_the_tier(labels: list[str], tier: str) -> None:
    assert assess(["src/app.py"], labels, PRIVATE, DEFAULTS).tier == tier
    assert assess([".adlc/risk.py"], labels, PRIVATE, DEFAULTS).tier == HIGH


@pytest.mark.parametrize(
    ("target", "tier"),
    [
        (Target("master", "private", True), LOW),
        (Target("main", "public", True), LOW),
        (Target("main", "public", False), HIGH),
        (Target("main", "private", False), LOW),
        (Target("release/2.0", "private", True), HIGH),
        (Target("production", "private", True), HIGH),
    ],
)
def test_target_rules(target: Target, tier: str) -> None:
    assert assess(["src/app.py"], [], target, DEFAULTS).tier == tier


def test_floor_cannot_be_configured_away() -> None:
    permissive = parse_workflow(
        "+++\n[risk.high_risk_paths]\nnothing = ['never-matches-anything']\n+++\n"
    )
    for path in (".asf/WORKFLOW.md", ".adlc/lifecycle.py", ".github/workflows/x.yml"):
        assert assess([path], [], PRIVATE, permissive).tier == HIGH
    assert assess(["src/auth.py"], [], PRIVATE, permissive).tier == LOW


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("no front matter\n", "must begin"),
        ("+++\n[risk.high_risk_paths]\na = ['x']\n", "not terminated"),
        ("+++\nnot = [toml\n+++\n", "invalid TOML"),
        ("+++\n[other]\n+++\n", "must define a \\[risk\\] table"),
        ("+++\n[risk]\nhigh_risk_labels = []\n+++\n", "high_risk_paths"),
        ("+++\n[risk.high_risk_paths]\na = 'x'\n+++\n", "array"),
        (
            "+++\n[risk]\ntier = 'low'\n[risk.high_risk_paths]\na = ['x']\n+++\n",
            "unknown",
        ),
    ],
)
def test_invalid_workflow_configuration_is_an_error(text: str, message: str) -> None:
    with pytest.raises(RiskError, match=message):
        parse_workflow(text)


def test_config_union_is_monotonic() -> None:
    extra = RiskConfig({"auth": ("*sso*",), "docs": ("docs/**",)}, ("docs",), ())
    merged = DEFAULTS.union(extra)
    assert set(DEFAULTS.high_risk_paths["auth"]) < set(merged.high_risk_paths["auth"])
    assert merged.high_risk_paths["docs"] == ("docs/**",)
    assert "docs" in merged.high_risk_labels


def make_repo(tmp_path: Path, workflow: str | None) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    command("git", "init", "-b", "master", cwd=repo)
    command("git", "config", "user.name", "ASF Test", cwd=repo)
    command("git", "config", "user.email", "asf@example.invalid", cwd=repo)
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    if workflow is not None:
        (repo / ".asf").mkdir()
        (repo / ".asf" / "WORKFLOW.md").write_text(workflow, encoding="utf-8")
    command("git", "add", ".", cwd=repo)
    command("git", "commit", "-m", "base", cwd=repo)
    command("git", "switch", "-c", "feature/x", cwd=repo)
    return repo


def test_compute_tier_uses_committed_and_uncommitted_changes(tmp_path: Path) -> None:
    repo = make_repo(tmp_path, DEFAULT_TEXT)
    (repo / "notes.md").write_text("low\n", encoding="utf-8")
    assessment, inputs = compute_tier(repo, "master", "private")
    assert assessment.tier == LOW
    assert assessment.changed_paths == ("notes.md",)
    assert set(inputs["base_refs"]) == {"refs/heads/master"}

    (repo / "billing").mkdir()
    (repo / "billing" / "plan.py").write_text("x = 1\n", encoding="utf-8")
    command("git", "add", "billing/plan.py", cwd=repo)
    command("git", "commit", "-m", "billing", cwd=repo)
    assessment, _ = compute_tier(repo, "master", "private")
    assert assessment.tier == HIGH
    assert {"billing/plan.py", "notes.md"} <= set(assessment.changed_paths)


def test_head_config_cannot_lower_its_own_tier(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path, "+++\n[risk.high_risk_paths]\npayments = ['*billing*']\n+++\n"
    )
    (repo / ".asf" / "WORKFLOW.md").write_text(
        "+++\n[risk.high_risk_paths]\nnone = ['never']\n+++\n", encoding="utf-8"
    )
    command("git", "add", ".", cwd=repo)
    command("git", "commit", "-m", "weaken", cwd=repo)
    (repo / "billing.py").write_text("x = 1\n", encoding="utf-8")
    assessment, _ = compute_tier(repo, "master", "private")
    categories = {reason.get("category") for reason in assessment.reasons}
    assert assessment.tier == HIGH
    assert {"payments", "asf-config"} <= categories


def test_bundled_defaults_apply_without_project_config(tmp_path: Path) -> None:
    repo = make_repo(tmp_path, None)
    (repo / ".adlc" / "defaults").mkdir(parents=True)
    (repo / DEFAULT_WORKFLOW).write_text(DEFAULT_TEXT, encoding="utf-8")
    (repo / "src").mkdir()
    (repo / "src" / "login.py").write_text("x = 1\n", encoding="utf-8")
    assessment, _ = compute_tier(repo, "master", "private")
    assert assessment.tier == HIGH


def test_missing_configuration_or_base_is_an_error(tmp_path: Path) -> None:
    repo = make_repo(tmp_path, None)
    with pytest.raises(RiskError, match="no ASF workflow configuration"):
        compute_tier(repo, "master", "private")
    with pytest.raises(RiskError, match="does not exist"):
        compute_tier(repo, "trunk", "private")


def test_uncommitted_revert_cannot_hide_a_committed_change(tmp_path: Path) -> None:
    repo = make_repo(tmp_path, DEFAULT_TEXT)
    (repo / "auth.py").write_text("token = 1\n", encoding="utf-8")
    command("git", "add", "auth.py", cwd=repo)
    command("git", "commit", "-m", "auth", cwd=repo)
    (repo / "auth.py").unlink()  # the working tree now matches the base again
    assessment, _ = compute_tier(repo, "master", "private")
    assert assessment.tier == HIGH
    assert "auth.py" in assessment.changed_paths


def test_public_first_publish_asks_the_real_remote(tmp_path: Path) -> None:
    repo = make_repo(tmp_path, DEFAULT_TEXT)
    (repo / "notes.md").write_text("x\n", encoding="utf-8")
    assessment, _ = compute_tier(repo, "master", "public")
    assert assessment.tier == HIGH  # no origin at all

    remote = tmp_path / "origin.git"
    command("git", "init", "--bare", "-b", "master", str(remote), cwd=tmp_path)
    command("git", "remote", "add", "origin", str(remote), cwd=repo)
    assessment, _ = compute_tier(repo, "master", "public")
    assert assessment.tier == HIGH  # origin exists but base is unpublished

    command("git", "push", "origin", "master", cwd=repo)
    assessment, inputs = compute_tier(repo, "master", "public")
    assert assessment.tier == LOW
    assert inputs["target"]["base_published"] is True

    fresh = tmp_path / "new-public.git"
    command("git", "init", "--bare", "-b", "master", str(fresh), cwd=tmp_path)
    command("git", "remote", "set-url", "origin", str(fresh), cwd=repo)
    assessment, _ = compute_tier(repo, "master", "public")
    assert assessment.tier == HIGH  # a stale tracking ref does not count


def test_submodule_ignore_settings_cannot_hide_a_gitlink_update(tmp_path: Path) -> None:
    repo = make_repo(tmp_path, DEFAULT_TEXT)
    first = command("git", "rev-parse", "HEAD", cwd=repo).strip()
    command("git", "switch", "master", cwd=repo)
    (repo / ".gitmodules").write_text(
        '[submodule "payments"]\n\tpath = payments\n\turl = ./payments\n'
        "\tignore = all\n",
        encoding="utf-8",
    )
    command(
        "git",
        "update-index",
        "--add",
        "--cacheinfo",
        f"160000,{first},payments",
        cwd=repo,
    )
    command("git", "add", ".gitmodules", cwd=repo)
    command("git", "commit", "-m", "add submodule", cwd=repo)
    command("git", "switch", "-C", "feature/x", cwd=repo)
    command("git", "commit", "--allow-empty", "-m", "second", cwd=repo)
    second = command("git", "rev-parse", "HEAD", cwd=repo).strip()
    command("git", "update-index", "--cacheinfo", f"160000,{second},payments", cwd=repo)
    command("git", "commit", "-m", "bump submodule", cwd=repo)
    assessment, _ = compute_tier(repo, "master", "private")
    assert "payments" in assessment.changed_paths
    assert assessment.tier == HIGH


def test_first_publish_checks_the_push_destination(tmp_path: Path) -> None:
    repo = make_repo(tmp_path, DEFAULT_TEXT)
    published = tmp_path / "published.git"
    command("git", "init", "--bare", "-b", "master", str(published), cwd=tmp_path)
    command("git", "remote", "add", "origin", str(published), cwd=repo)
    command("git", "push", "origin", "master", cwd=repo)
    (repo / "README.md").write_text("docs\n", encoding="utf-8")
    assert compute_tier(repo, "master", "public")[0].tier == LOW

    empty = tmp_path / "empty-public.git"
    command("git", "init", "--bare", "-b", "master", str(empty), cwd=tmp_path)
    command("git", "remote", "set-url", "--push", "origin", str(empty), cwd=repo)
    assessment, _ = compute_tier(repo, "master", "public")
    assert assessment.tier == HIGH


def test_every_push_destination_must_have_the_base(tmp_path: Path) -> None:
    repo = make_repo(tmp_path, DEFAULT_TEXT)
    published = tmp_path / "primary.git"
    command("git", "init", "--bare", "-b", "master", str(published), cwd=tmp_path)
    command("git", "remote", "add", "origin", str(published), cwd=repo)
    command("git", "push", "origin", "master", cwd=repo)
    mirror = tmp_path / "mirror.git"
    command("git", "init", "--bare", "-b", "master", str(mirror), cwd=tmp_path)
    command(
        "git",
        "remote",
        "set-url",
        "--add",
        "--push",
        "origin",
        str(published),
        cwd=repo,
    )
    command(
        "git", "remote", "set-url", "--add", "--push", "origin", str(mirror), cwd=repo
    )
    (repo / "README.md").write_text("docs\n", encoding="utf-8")
    assert compute_tier(repo, "master", "public")[0].tier == HIGH


def test_unverified_origin_first_publish_is_high_even_when_private(
    tmp_path: Path,
) -> None:
    repo = make_repo(tmp_path, DEFAULT_TEXT)
    (repo / "README.md").write_text("docs\n", encoding="utf-8")
    assert compute_tier(repo, "master", "private")[0].tier == LOW  # no origin yet
    empty = tmp_path / "maybe-public.git"
    command("git", "init", "--bare", "-b", "master", str(empty), cwd=tmp_path)
    command("git", "remote", "add", "origin", str(empty), cwd=repo)
    assert compute_tier(repo, "master", "private")[0].tier == HIGH


def test_credentials_are_redacted_from_diagnostics() -> None:
    text = "fatal: https://user:ghp_secret@github.com/o/r.git not found"
    assert redact(text) == "fatal: https://***@github.com/o/r.git not found"
    assert redact("git@github.com:o/r.git") == "git@github.com:o/r.git"


def test_timeouts_never_echo_remote_arguments(monkeypatch: pytest.MonkeyPatch) -> None:
    import risk

    secret_url = "https://user:ghp_secret@example.invalid/o/r.git"

    def timeout(*args: object, **kwargs: object) -> None:
        raise subprocess.TimeoutExpired(["git", "ls-remote", secret_url], 60)

    monkeypatch.setattr(risk.subprocess, "run", timeout)
    with pytest.raises(RiskError) as raised:
        risk._git(Path("."), "ls-remote", "--heads", secret_url)
    assert "ghp_secret" not in str(raised.value)
    assert "timed out" in str(raised.value)
