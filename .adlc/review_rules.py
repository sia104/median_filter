"""Review-loop rules (specification §6.1 stage 4, §15.4).

Pure functions: which model family a provider belongs to, how a findings file
is read, and what verdict a round reaches. ``asf review record`` applies them.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

SEVERITIES = ("P0", "P1", "P2", "P3")
FAMILIES = {
    "anthropic": ("anthropic", "claude", "opus", "sonnet", "haiku", "fable"),
    "openai": ("openai", "codex", "gpt"),
    "google": ("google", "gemini"),
}
MAX_FINDINGS = 200


class ReviewError(ValueError):
    """A review record is malformed or not allowed."""


def family(provider: str) -> str:
    """The model family of a provider, harness or model name."""
    value = provider.casefold()
    for name, markers in FAMILIES.items():
        if any(marker in value for marker in markers):
            return name
    return value


def read_findings(path: Path) -> list[dict[str, Any]]:
    """Findings as ``[{severity, title, file?, line?}]`` (or ``{"findings": [...]}``)."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ReviewError(f"cannot read the findings file: {error}") from error
    if isinstance(data, dict):
        data = data.get("findings")
    if not isinstance(data, list) or len(data) > MAX_FINDINGS:
        raise ReviewError(f"findings must be a list of at most {MAX_FINDINGS}")
    findings: list[dict[str, Any]] = []
    for index, item in enumerate(data):
        if (
            not isinstance(item, dict)
            or item.get("severity") not in SEVERITIES
            or not isinstance(item.get("title"), str)
            or not item["title"].strip()
        ):
            raise ReviewError(f"findings[{index}] needs a severity (P0-P3) and a title")
        finding = {"severity": item["severity"], "title": item["title"].strip()}
        if isinstance(item.get("file"), str):
            finding["file"] = item["file"]
        if isinstance(item.get("line"), int) and not isinstance(item["line"], bool):
            finding["line"] = item["line"]
        findings.append(finding)
    return findings


def verdict(
    findings: list[dict[str, Any]],
    blocking: tuple[str, ...],
    reviewer: dict[str, str],
    strong: dict[str, str],
) -> str:
    """``blocking``, ``clean`` (strong reviewer) or ``clean-light`` (needs strong)."""
    if any(item["severity"] in blocking for item in findings):
        return "blocking"
    return "clean" if reviewer == strong else "clean-light"
