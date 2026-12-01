"""Lab mode: board, FIFO queue with a fixed benchmark, ranked report (§6.3)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT / ".adlc"))

from test_adlc import asf, command, make_repository  # noqa: E402

import lab  # noqa: E402

GOALS = """# Goals

Benchmark: `python3 bench.py`
Time box: 12h

- accuracy >= 0.8
- latency_ms <= 50
"""


def test_board_threads_one_level_and_finds_mentions() -> None:
    first = lab.post("demo", "agent-01", "trying a CNN @agent-02")
    reply = lab.post("demo", "agent-02", "will break it", parent=first)
    with pytest.raises(lab.LabError, match="one level"):
        lab.post("demo", "agent-03", "nested", parent=reply)
    assert [p["id"] for p in lab.posts("demo", mentions="agent-02")] == [first]
    page = lab.render_board("demo")
    assert "trying a CNN" in page and "<script" not in page
    lab.post("demo", "agent-04", "<script>alert(1)</script>")
    assert "&lt;script&gt;" in lab.render_board("demo")


def branch(repo: Path, name: str, accuracy: float, latency: int) -> None:
    command("git", "switch", "-q", "-c", name, "master", cwd=repo)
    (repo / "bench.py").write_text(
        "import json, os\n"
        f"print(json.dumps({{'accuracy': {accuracy}, 'latency_ms': {latency}, "
        "'seed': int(os.environ['ASF_SEED'])}))\n",
        encoding="utf-8",
    )
    command("git", "add", "bench.py", cwd=repo)
    command("git", "commit", "-qm", name, cwd=repo)
    command("git", "switch", "-q", "master", cwd=repo)


def test_queue_runs_the_fixed_benchmark_and_report_ranks(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    branch(repo, "fast", 0.85, 20)
    branch(repo, "accurate", 0.95, 80)
    branch(repo, "weak", 0.50, 10)
    goals = tmp_path / "GOALS.md"
    goals.write_text(GOALS, encoding="utf-8")
    for agent, name in (
        ("agent-01", "fast"),
        ("agent-02", "accurate"),
        ("agent-03", "weak"),
    ):
        asf(
            repo,
            "queue",
            "request",
            "--lab",
            "bench",
            "--agent",
            agent,
            "--branch",
            name,
        )
    # The agent's own claim is never a result; only the worker writes results.
    asf(
        repo,
        "board",
        "post",
        "--lab",
        "bench",
        "--agent",
        "agent-03",
        "--text",
        "accuracy 0.99!",
    )
    worked = json.loads(
        asf(repo, "queue", "work", "--lab", "bench", "--goals", str(goals)).stdout
    )
    assert [job["branch"] for job in worked] == ["fast", "accurate", "weak"]  # FIFO
    assert worked[0]["metrics"]["seed"] == 0.0
    report = json.loads(
        asf(repo, "lab", "report", "--lab", "bench", "--goals", str(goals)).stdout
    )
    assert [row["branch"] for row in report["ranking"]] == ["fast", "accurate", "weak"]
    assert report["ranking"][0]["goals_met"] == ["accuracy", "latency_ms"]
    queue_posts = lab.posts("bench", mentions="agent-01")
    assert queue_posts and queue_posts[0]["agent"] == "queue"
