"""Lab mode: message board, resource queue and ranked report (specification §6.3).

Two stores keep agents and results apart:

* ``~/.asf-lab/<lab>/board.sqlite`` is shared with the agents: posts with
  one-level replies and ``@agent-NN`` mentions, and queue *requests* (a branch
  and commit to benchmark). Agents may write here.
* ``~/.asf/lab/<lab>/results.sqlite`` is written only by the queue worker on the
  host. The builder sandbox hides ``~/.asf``, so agents cannot reach it.

The worker takes requests in FIFO order, one at a time per lab (the shared GPU
or device). It checks out the requested commit in a fresh worktree and runs the
benchmark command fixed in ``GOALS.md`` by the human, never a command an agent
chose, with a fixed seed. It records the metrics from the last JSON line of the
output. ``report`` ranks branches by those results only, never by agent claims.
"""

from __future__ import annotations

import fcntl
import html
import json
import os
import re
import shlex
import sqlite3
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
MENTION = re.compile(r"@(agent-\d+)")
GOAL = re.compile(r"^\s*-\s*([A-Za-z0-9_.-]+)\s*(>=|<=)\s*(-?\d+(?:\.\d+)?)\s*$")
BENCHMARK = re.compile(r"^Benchmark:\s*`([^`]+)`", re.MULTILINE)
TIME_BOX = re.compile(r"^Time box:\s*(\d+(?:\.\d+)?)\s*h", re.MULTILINE | re.IGNORECASE)
JOB_TIMEOUT = 6 * 3600


class LabError(RuntimeError):
    """A lab command cannot proceed."""


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _check(value: str, label: str) -> str:
    if not NAME.fullmatch(value):
        raise LabError(f"invalid {label}: {value!r}")
    return value


def board_path(lab: str) -> Path:
    return Path.home() / ".asf-lab" / _check(lab, "lab") / "board.sqlite"


def results_path(lab: str) -> Path:
    return Path.home() / ".asf" / "lab" / _check(lab, "lab") / "results.sqlite"


@contextmanager
def _db(path: Path) -> Iterator[sqlite3.Connection]:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=30)
    connection.row_factory = sqlite3.Row
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS posts (id INTEGER PRIMARY KEY, parent INTEGER,
            agent TEXT NOT NULL, text TEXT NOT NULL, created TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS requests (id INTEGER PRIMARY KEY,
            agent TEXT NOT NULL, branch TEXT NOT NULL, commit_sha TEXT NOT NULL,
            state TEXT NOT NULL, created TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS results (id INTEGER PRIMARY KEY,
            request INTEGER NOT NULL, agent TEXT NOT NULL, branch TEXT NOT NULL,
            commit_sha TEXT NOT NULL, exit_code INTEGER NOT NULL,
            metrics TEXT NOT NULL, finished TEXT NOT NULL);
        """
    )
    try:
        yield connection
        connection.commit()
    finally:
        connection.close()


def post(lab: str, agent: str, text: str, parent: int | None = None) -> int:
    if not text.strip():
        raise LabError("a post needs text")
    with _db(board_path(lab)) as db:
        if parent is not None:
            row = db.execute(
                "SELECT parent FROM posts WHERE id = ?", (parent,)
            ).fetchone()
            if row is None or row["parent"] is not None:
                raise LabError("replies go to a top-level post (one level only)")
        cursor = db.execute(
            "INSERT INTO posts (parent, agent, text, created) VALUES (?, ?, ?, ?)",
            (parent, _check(agent, "agent"), text, _now()),
        )
        return int(cursor.lastrowid or 0)


def posts(lab: str, mentions: str | None = None) -> list[dict[str, Any]]:
    with _db(board_path(lab)) as db:
        rows = [dict(row) for row in db.execute("SELECT * FROM posts ORDER BY id")]
    if mentions:
        rows = [row for row in rows if mentions in MENTION.findall(row["text"])]
    return rows


def request(lab: str, agent: str, repo: Path, branch: str) -> int:
    """Queue a benchmark of ``branch`` as it is now (its commit is pinned)."""
    sha = subprocess.run(
        ("git", "rev-parse", "--verify", f"{branch}^{{commit}}"),
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )
    if sha.returncode != 0:
        raise LabError(f"unknown branch {branch!r}")
    with _db(board_path(lab)) as db:
        cursor = db.execute(
            "INSERT INTO requests (agent, branch, commit_sha, state, created) "
            "VALUES (?, ?, ?, 'queued', ?)",
            (_check(agent, "agent"), branch, sha.stdout.strip(), _now()),
        )
        return int(cursor.lastrowid or 0)


@dataclass(frozen=True)
class Goals:
    benchmark: str
    targets: list[tuple[str, str, float]]
    time_box_hours: float | None


def read_goals(path: Path) -> Goals:
    text = path.read_text(encoding="utf-8")
    command = BENCHMARK.search(text)
    targets = [
        (m.group(1), m.group(2), float(m.group(3)))
        for line in text.splitlines()
        if (m := GOAL.match(line))
    ]
    if command is None or not targets:
        raise LabError(
            "GOALS.md needs `Benchmark: `command`` and `- metric >= value` lines"
        )
    box = TIME_BOX.search(text)
    return Goals(command.group(1), targets, float(box.group(1)) if box else None)


def _metrics(output: str) -> dict[str, float]:
    for line in reversed(output.strip().splitlines()):
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            return {
                key: float(number)
                for key, number in value.items()
                if isinstance(number, int | float) and not isinstance(number, bool)
            }
    return {}


def work_once(lab: str, repo: Path, goals: Goals) -> dict[str, Any] | None:
    """Run the oldest queued request; ``None`` when the queue is empty."""
    lock_path = results_path(lab).with_suffix(".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # one job at a time per resource
        with _db(board_path(lab)) as db:
            row = db.execute(
                "SELECT * FROM requests WHERE state = 'queued' ORDER BY id LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            job = dict(row)
            db.execute(
                "UPDATE requests SET state = 'running' WHERE id = ?", (job["id"],)
            )
        with tempfile.TemporaryDirectory(prefix="asf-lab-") as scratch:
            checkout = Path(scratch) / "checkout"
            subprocess.run(
                (
                    "git",
                    "worktree",
                    "add",
                    "-q",
                    "--detach",
                    str(checkout),
                    job["commit_sha"],
                ),
                cwd=repo,
                check=True,
                capture_output=True,
            )
            try:
                env = {**os.environ, "ASF_SEED": "0", "PYTHONHASHSEED": "0"}
                try:
                    done = subprocess.run(
                        shlex.split(goals.benchmark),
                        cwd=checkout,
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=JOB_TIMEOUT,
                    )
                    code, output = done.returncode, done.stdout
                except (OSError, subprocess.TimeoutExpired) as error:
                    code, output = 124, str(error)
            finally:
                subprocess.run(
                    ("git", "worktree", "remove", "--force", str(checkout)),
                    cwd=repo,
                    capture_output=True,
                    check=False,
                )
        metrics = _metrics(output) if code == 0 else {}
        result = {**job, "exit_code": code, "metrics": metrics, "finished": _now()}
        with _db(results_path(lab)) as db:
            db.execute(
                "INSERT INTO results (request, agent, branch, commit_sha, exit_code, "
                "metrics, finished) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    job["id"],
                    job["agent"],
                    job["branch"],
                    job["commit_sha"],
                    code,
                    json.dumps(metrics, sort_keys=True),
                    result["finished"],
                ),
            )
        with _db(board_path(lab)) as db:
            db.execute(
                "UPDATE requests SET state = ? WHERE id = ?",
                ("done" if code == 0 else "failed", job["id"]),
            )
        post(
            lab,
            "queue",
            f"@{job['agent']} {job['branch']} {job['commit_sha'][:8]}: "
            f"exit {code}, {json.dumps(metrics, sort_keys=True)}",
        )
        return result


def report(lab: str, goals: Goals) -> list[dict[str, Any]]:
    """Branches ranked by goals met, then by the first goal's metric."""
    with _db(results_path(lab)) as db:
        rows = [dict(row) for row in db.execute("SELECT * FROM results ORDER BY id")]
    latest: dict[str, dict[str, Any]] = {}
    for row in rows:
        if row["exit_code"] == 0:
            latest[row["branch"]] = {**row, "metrics": json.loads(row["metrics"])}
    ranked = []
    for branch, row in latest.items():
        met = [
            name
            for name, op, value in goals.targets
            if name in row["metrics"]
            and (
                row["metrics"][name] >= value
                if op == ">="
                else row["metrics"][name] <= value
            )
        ]
        ranked.append(
            {
                "branch": branch,
                "commit": row["commit_sha"],
                "agent": row["agent"],
                "metrics": row["metrics"],
                "goals_met": met,
            }
        )
    primary, direction, _ = goals.targets[0]
    sign = 1 if direction == ">=" else -1
    ranked.sort(
        key=lambda item: (
            len(item["goals_met"]),
            sign * item["metrics"].get(primary, -sign * 1e300),
        ),
        reverse=True,
    )
    return ranked


def render_board(lab: str) -> str:
    rows = posts(lab)
    replies: dict[int, list[dict[str, Any]]] = {}
    for row in rows:
        if row["parent"] is not None:
            replies.setdefault(row["parent"], []).append(row)
    items = []
    for row in rows:
        if row["parent"] is None:
            nested = "".join(
                f"<li><b>{html.escape(r['agent'])}</b>: {html.escape(r['text'])}</li>"
                for r in replies.get(row["id"], [])
            )
            items.append(
                f"<li><b>{html.escape(row['agent'])}</b> <small>{html.escape(row['created'])}"
                f"</small>: {html.escape(row['text'])}<ul>{nested}</ul></li>"
            )
    return (
        f"<!doctype html><meta charset=utf-8><title>{html.escape(lab)} board</title>"
        f"<h1>{html.escape(lab)}</h1><ul>{''.join(items)}</ul>"
    )


def serve(lab: str, host: str, port: int) -> None:
    class Viewer(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - http.server naming
            body = render_board(lab).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    ThreadingHTTPServer((host, port), Viewer).serve_forever()
