"""``asf eval``: the factory eval suite and its regression check (§12 AC9, P7).

Runs ``evals/run_benchmarks.py --all`` (every benchmark and every ablation) and
compares each result with ``evals/baseline.json``. A result that passed in the
baseline and fails now is a regression, and a factory change with a regression
does not land (P7, A7). ``--update-baseline`` records the new results, but only
when nothing regressed, so the baseline can only improve.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import evidence
from evidence import EvidenceError

RUNNER = "evals/run_benchmarks.py"
BASELINE = "evals/baseline.json"


def key(result: dict[str, Any]) -> str:
    return f"{result['benchmark']}/{result.get('ablate') or 'full'}"


def compare(baseline: dict[str, bool], results: list[dict[str, Any]]) -> dict[str, Any]:
    now = {key(item): bool(item["passed"]) for item in results}
    regressions = sorted(
        name for name, passed in baseline.items() if passed and not now.get(name)
    )
    improvements = sorted(
        name for name, passed in now.items() if passed and not baseline.get(name)
    )
    return {"results": now, "regressions": regressions, "improvements": improvements}


def run_suite(project_root: Path, root: Path, update: bool) -> dict[str, Any]:
    runner = project_root / RUNNER
    if not runner.is_file():
        raise EvidenceError(
            f"no eval suite here ({RUNNER}); asf eval runs in the factory"
        )
    done = subprocess.run(
        (sys.executable, str(runner), "--all"),
        cwd=project_root,
        capture_output=True,
        text=True,
        timeout=3 * 3600,
        check=False,
    )
    try:
        results = json.loads(done.stdout)["results"]
    except (json.JSONDecodeError, KeyError) as error:
        raise EvidenceError(
            f"the eval suite failed to report: {done.stderr[-2000:]}"
        ) from error
    path = project_root / BASELINE
    baseline = json.loads(path.read_text("utf-8")) if path.is_file() else {}
    report = compare(baseline, results)
    report["failed"] = sorted(
        name for name, passed in report["results"].items() if not passed
    )
    stamp = evidence.utc_now().replace(":", "")
    archive = root / "evidence" / "evals" / f"{stamp}.json"
    archive.parent.mkdir(parents=True, exist_ok=True)
    archive.write_text(
        json.dumps({"report": report, "results": results}, indent=2), "utf-8"
    )
    report["archive"] = str(archive.relative_to(project_root))
    if update and not report["regressions"]:
        path.write_text(
            json.dumps(report["results"], indent=2, sort_keys=True) + "\n", "utf-8"
        )
        report["baseline_updated"] = True
    return report
