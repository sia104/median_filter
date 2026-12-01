"""Hermetic Git environment for every ASF core test.

Tests must not depend on the host's or user's Git configuration (initial
branch, identity, signing, hooks, templates, credential helpers). Every test
gets an isolated global config, no system config, and no inherited ``GIT_*``
variables. The isolated config deliberately uses an unusual default branch and
``user.useConfigOnly`` so that any test relying on an implicit default fails on
every host rather than only on some.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

HERMETIC_DEFAULT_BRANCH = "hermetic-implicit-default"


def hermetic_git_config(home: Path) -> Path:
    hooks = home / "no-hooks"
    templates = home / "no-templates"
    hooks.mkdir()
    templates.mkdir()
    config = home / "gitconfig"
    config.write_text(
        "\n".join(
            (
                "[init]",
                f"\tdefaultBranch = {HERMETIC_DEFAULT_BRANCH}",
                f"\ttemplateDir = {templates}",
                "[user]",
                "\tuseConfigOnly = true",
                "[commit]",
                "\tgpgSign = false",
                "[tag]",
                "\tgpgSign = false",
                "[core]",
                f"\thooksPath = {hooks}",
                "\tautocrlf = false",
                "\tfsmonitor = false",
                "[gc]",
                "\tauto = 0",
                "[maintenance]",
                "\tauto = false",
                "",
            )
        ),
        encoding="utf-8",
    )
    return config


@pytest.fixture(autouse=True)
def hermetic_git(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Path:
    for name in list(os.environ):
        if name.startswith("GIT_") or name in {"EMAIL", "XDG_CONFIG_HOME"}:
            monkeypatch.delenv(name, raising=False)
    home = tmp_path_factory.mktemp("hermetic-home")
    config = hermetic_git_config(home)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
    return config
