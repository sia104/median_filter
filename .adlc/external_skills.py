"""Pinned external skills (specification §15.3).

External skills are vendored into ``skills/external/<name>/`` at an exact
upstream commit, and their licence is copied beside them. ``skills/external.lock.json``
records the repository, the 40-character commit SHA, the licence, the SHA-256
of every vendored file and which files are executable. A floating reference (a
branch, a tag, a short SHA), a missing licence or a vendored file that differs
from the lock is a preflight error. An upstream skill with no licence file may be
vendored with the author's written permission instead: the licence is then a
``LicenseRef-`` identifier and the permission is recorded in a locked
``PERMISSION.md`` beside the skill. Content is read from the pinned Git tree,
never from a checkout, so it is the exact blob bytes and modes. An update
re-vendors at a new SHA, so its pull request shows the upstream diff.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import re
import shutil
import subprocess
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlsplit

LOCK_FILE = "skills/external.lock.json"
VENDOR_ROOT = "skills/external"
LOCK_SCHEMA = "1.0"
PINNED_COMMIT = re.compile(r"^[0-9a-f]{40}$")
SHA256 = re.compile(r"^[0-9a-f]{64}$")
SKILL_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
SPDX = re.compile(r"^[A-Za-z0-9.+-]+(?: (?:AND|OR|WITH) [A-Za-z0-9.+-]+)*$")
ENTRY_KEYS = {
    "name",
    "repository",
    "commit",
    "source_path",
    "license",
    "files",
    "executable",
}
PERMISSION_FILE = "PERMISSION.md"
PERMISSION_LICENCE = "LicenseRef-"
REGULAR_FILE = "100644"
EXECUTABLE_FILE = "100755"

# Vendored path -> (content, executable)
Blobs = dict[str, tuple[bytes, bool]]


class ExternalSkillError(ValueError):
    """External skills cannot be vendored or verified."""


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _executable(path: Path) -> bool:
    # Git records a file as executable (100755) when its owner may execute it.
    return bool(path.stat().st_mode & 0o100)


def _relative(value: object, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise ExternalSkillError(f"{label} must be a non-empty relative path")
    pure = PurePosixPath(value)
    if pure.is_absolute() or ".." in pure.parts or "\\" in value:
        raise ExternalSkillError(f"{label} must be a relative path: {value!r}")
    return pure.as_posix()


def licence_name(source: str) -> str:
    """The vendored name of an upstream licence file."""
    return f"UPSTREAM-{PurePosixPath(source).name}"


def _licence_matches(licence: object, files: dict[str, Any]) -> bool:
    """Licence sources are non-empty and each maps to its locked UPSTREAM-* copy."""
    if not isinstance(licence, dict):
        return False
    sources, names = licence.get("sources"), licence.get("files")
    if sources == []:  # vendored with the author's written permission
        return (
            str(licence.get("spdx", "")).startswith(PERMISSION_LICENCE)
            and names == [PERMISSION_FILE]
            and PERMISSION_FILE in files
        )
    return (
        isinstance(sources, list)
        and isinstance(names, list)
        and bool(sources)
        and all(isinstance(item, str) and item for item in sources)
        and names == [licence_name(item) for item in sources]
        and len(set(names)) == len(names)
        and set(names) <= set(files)
    )


def _static_issues(entry: object, label: str) -> tuple[str | None, list[str]]:
    """Checks that need only the lock entry: pin, licence, file map, SKILL.md."""
    if not isinstance(entry, dict) or set(entry) != ENTRY_KEYS:
        return None, [f"{label} must have exactly: {', '.join(sorted(ENTRY_KEYS))}"]
    name = entry["name"]
    if not isinstance(name, str) or not SKILL_NAME.fullmatch(name):
        return None, [f"{label}.name is invalid"]
    problems: list[str] = []
    commit = entry["commit"]
    if not isinstance(commit, str) or not PINNED_COMMIT.fullmatch(commit):
        problems.append(
            f"{name}: floating reference {commit!r}; pin an exact 40-character "
            "commit SHA"
        )
    if not isinstance(entry["repository"], str) or not entry["repository"]:
        problems.append(f"{name}: repository is missing")
    licence = entry["license"]
    spdx = licence.get("spdx") if isinstance(licence, dict) else None
    if not isinstance(spdx, str) or not SPDX.fullmatch(spdx):
        problems.append(f"{name}: licence must record an SPDX identifier")
    files = entry["files"]
    if (
        not isinstance(files, dict)
        or not files
        or not all(
            isinstance(value, str) and SHA256.fullmatch(value)
            for value in files.values()
        )
    ):
        return None, [*problems, f"{name}: files must map vendored paths to SHA-256"]
    executable = entry["executable"]
    if (
        not isinstance(executable, list)
        or not all(isinstance(item, str) for item in executable)
        or not set(executable) <= set(files)
    ):
        return None, [*problems, f"{name}: executable must list vendored files"]
    if not _licence_matches(licence, files):
        problems.append(f"{name}: the licence files must be vendored and locked")
    if "SKILL.md" not in files:
        problems.append(f"{name}: SKILL.md must be vendored and locked")
    return name, problems


def _entry_issues(project_root: Path, entry: object, index: int) -> list[str]:
    name, problems = _static_issues(entry, f"{LOCK_FILE} skills[{index}]")
    if name is None or not isinstance(entry, dict):
        return problems
    files, executable = entry["files"], entry["executable"]
    directory = project_root / VENDOR_ROOT / name
    if directory.is_symlink():
        return [*problems, f"{name}: {VENDOR_ROOT}/{name} must not be a symlink"]
    present = (
        {
            path.relative_to(directory).as_posix()
            for path in directory.rglob("*")
            if path.is_file() or path.is_symlink()
        }
        if directory.is_dir()
        else set()
    )
    for relative, digest in sorted(files.items()):
        path = directory / relative
        if relative not in present or path.is_symlink():
            problems.append(f"{name}: vendored file missing: {relative}")
            continue
        try:
            same, mode_ok = (
                _sha256(path) == digest,
                _executable(path) == (relative in executable),
            )
        except OSError as error:
            problems.append(f"{name}: vendored file unreadable: {relative} ({error})")
            continue
        if not same:
            problems.append(f"{name}: vendored file differs from the lock: {relative}")
        elif not mode_ok:
            problems.append(
                f"{name}: vendored file mode differs from the lock: {relative}"
            )
    for extra in sorted(present - set(files)):
        problems.append(f"{name}: file not in the lock: {extra}")
    return problems


def load_lock(project_root: Path) -> dict[str, Any] | None:
    path = project_root / LOCK_FILE
    if not path.is_file():
        return None
    try:
        lock = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ExternalSkillError(
            f"{LOCK_FILE} cannot be read as JSON: {error}"
        ) from error
    if (
        not isinstance(lock, dict)
        or lock.get("schema_version") != LOCK_SCHEMA
        or not isinstance(lock.get("skills"), list)
    ):
        raise ExternalSkillError(
            f"{LOCK_FILE} must be schema {LOCK_SCHEMA} with skills"
        )
    return lock


def _base_pins(project_root: Path, ref: str) -> set[str] | None:
    """Skill names pinned at ``ref``; ``None`` only if the ref has no lock."""
    listing = subprocess.run(
        ("git", "ls-tree", "-z", ref, "--", LOCK_FILE),
        cwd=project_root,
        capture_output=True,
        timeout=30,
        check=False,
    )
    if listing.returncode != 0:
        raise ExternalSkillError(f"cannot read the tree of {ref}")
    if not listing.stdout:
        return None
    shown = subprocess.run(
        ("git", "show", f"{ref}:{LOCK_FILE}"),
        cwd=project_root,
        capture_output=True,
        timeout=30,
        check=False,
    )
    try:
        skills = json.loads(shown.stdout.decode("utf-8"))["skills"]
        return {str(item["name"]) for item in skills}
    except (UnicodeDecodeError, ValueError, KeyError, TypeError) as error:
        raise ExternalSkillError(f"cannot read {ref}:{LOCK_FILE}") from error


def lock_issues(project_root: Path, refs: Sequence[str] = ()) -> list[str]:
    """Every way the vendored external skills differ from a pinned, licensed lock.

    With base ``refs``, a skill pinned on a base that is no longer pinned here
    is also reported: removing a pin needs human approval on the base branch.
    """
    for relative in ("skills", VENDOR_ROOT, LOCK_FILE):
        if (project_root / relative).is_symlink():
            return [f"{relative} must not be a symlink"]
    problems: list[str] = []
    try:
        lock = load_lock(project_root)
        pinned = {
            str(item.get("name"))
            for item in (lock or {}).get("skills", [])
            if isinstance(item, dict)
        }
        for ref in refs:
            removed = sorted((_base_pins(project_root, ref) or set()) - pinned)
            problems.extend(f"pin {item} of {ref} was removed" for item in removed)
        problems.extend(_committed_lock_issues(project_root))
    except (ExternalSkillError, OSError) as error:
        return [str(error)]
    if problems:
        return problems
    try:
        return _tree_issues(project_root, lock)
    except OSError as error:
        return [f"{VENDOR_ROOT} cannot be read: {error}"]


def _committed_lock_issues(project_root: Path) -> list[str]:
    """Pin and licence checks on the staged and committed lock as well.

    The working tree may hide what the next commit (index) or the current
    commit (HEAD) records, so their locks must also be pinned and licensed.
    """
    problems: list[str] = []
    for label, spec in (
        ("staged", f":{LOCK_FILE}"),
        ("committed", f"HEAD:{LOCK_FILE}"),
    ):
        shown = subprocess.run(
            ("git", "show", spec),
            cwd=project_root,
            capture_output=True,
            timeout=30,
            check=False,
        )
        if shown.returncode != 0:
            continue  # not in the index or HEAD (or no repository)
        try:
            skills = json.loads(shown.stdout.decode("utf-8"))["skills"]
            if not isinstance(skills, list):
                raise TypeError("skills is not a list")
        except (UnicodeDecodeError, ValueError, KeyError, TypeError) as error:
            problems.append(f"the {label} {LOCK_FILE} cannot be read: {error}")
            continue
        for index, entry in enumerate(skills):
            _, found = _static_issues(entry, f"{label} {LOCK_FILE} skills[{index}]")
            problems.extend(f"{label} lock: {item}" for item in found)
    return problems


def _tree_issues(project_root: Path, lock: dict[str, Any] | None) -> list[str]:
    vendor_root = project_root / VENDOR_ROOT
    problems: list[str] = []
    if lock is None:
        if vendor_root.is_dir() and any(vendor_root.iterdir()):
            return [f"{VENDOR_ROOT}/ exists without {LOCK_FILE}"]
        return []
    names: list[str] = []
    for index, entry in enumerate(lock["skills"]):
        problems.extend(_entry_issues(project_root, entry, index))
        if isinstance(entry, dict):
            names.append(str(entry.get("name")))
    if len(set(names)) != len(names):
        problems.append(f"{LOCK_FILE} lists a skill more than once")
    if vendor_root.is_dir():
        for child in sorted(vendor_root.iterdir()):
            if child.name not in names:
                problems.append(f"{VENDOR_ROOT}/{child.name} is not in the lock")
    return problems


def _git(cwd: Path, *arguments: str) -> bytes:
    result = subprocess.run(
        ("git", *arguments), cwd=cwd, capture_output=True, timeout=600
    )
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", "replace").strip()[:500]
        raise ExternalSkillError(f"git {arguments[0]} failed: {detail}")
    return result.stdout


def _tree_entries(
    repository: Path, commit: str, path: str
) -> list[tuple[str, str, str, str]]:
    """``(mode, type, object, path)`` for each entry under ``path`` at ``commit``."""
    arguments = ["ls-tree", "-r", "-z", "--full-tree", commit]
    if path != ".":
        arguments += ["--", path]
    listing = _git(repository, *arguments)
    entries = []
    for item in filter(None, listing.split(b"\0")):
        meta, raw = item.split(b"\t", 1)
        mode, kind, obj = meta.decode("ascii").split(" ")
        name = raw.decode("utf-8", "surrogateescape")
        parts = name.split("/")
        if any(
            part in ("", ".", "..")
            or part.casefold() in (".git", ".gitattributes", ".gitmodules")
            or "\\" in part
            for part in parts
        ):
            raise ExternalSkillError(f"unsafe path in the upstream tree: {name!r}")
        entries.append((mode, kind, obj, name))
    return entries


def _blob(
    repository: Path, mode: str, kind: str, obj: str, path: str
) -> tuple[bytes, bool]:
    if kind != "blob" or mode not in (REGULAR_FILE, EXECUTABLE_FILE):
        raise ExternalSkillError(
            f"upstream entry is not a regular file (mode {mode}, {kind}): {path}"
        )
    return _git(repository, "cat-file", "blob", obj), mode == EXECUTABLE_FILE


def _check_repository(repository: str) -> None:
    """A repository operand that is neither a Git option nor carries credentials."""
    if not repository or repository.startswith("-"):
        raise ExternalSkillError(f"invalid repository: {repository!r}")
    parsed = urlsplit(repository)
    if parsed.username or parsed.password or "@" in parsed.netloc:
        raise ExternalSkillError(
            "repository URLs must not contain credentials; use a Git credential helper"
        )


def upstream_files(
    repository: str,
    commit: str,
    source_path: str,
    licence_sources: list[str],
    permission: bytes | None = None,
) -> tuple[Blobs, list[str]]:
    """The exact blobs and modes to vendor from ``repository`` at ``commit``.

    Returns the vendored path -> (content, executable) map and the licence names.
    Paths are resolved in the commit's tree: symlinks, submodules and anything
    outside the tree (such as ``.git``) cannot be selected.
    """
    if not PINNED_COMMIT.fullmatch(commit):
        raise ExternalSkillError(
            f"floating reference {commit!r}; pin an exact 40-character commit SHA"
        )
    _check_repository(repository)
    source_path = _relative(source_path, "source path").rstrip("/")
    sources = [_relative(item, "licence path") for item in licence_sources]
    if bool(sources) == (permission is not None):
        raise ExternalSkillError(
            "give the upstream licence file, or a permission file if it has none"
        )
    with tempfile.TemporaryDirectory(prefix="asf-vendor-") as temporary:
        bare = Path(temporary)
        _git(bare, "init", "-q", "--bare")
        _git(
            bare,
            "-c",
            "fetch.fsckObjects=true",
            "fetch",
            "-q",
            "--depth",
            "1",
            "--",
            repository,
            commit,
        )
        if _git(bare, "rev-parse", "--verify", f"{commit}^{{commit}}").strip() != (
            commit.encode("ascii")
        ):
            raise ExternalSkillError("the fetched commit does not match the pin")
        files: Blobs = {}
        prefix = "" if source_path == "." else f"{source_path}/"
        for mode, kind, obj, path in _tree_entries(bare, commit, source_path):
            if not path.startswith(prefix):
                raise ExternalSkillError(
                    f"source path is not a directory: {source_path}"
                )
            files[path.removeprefix(prefix)] = _blob(bare, mode, kind, obj, path)
        if not files:
            raise ExternalSkillError(
                f"source path not found at the commit: {source_path}"
            )
        names = [licence_name(item) for item in sources]
        # Top-level names of files and directories alike, case-insensitively.
        taken = {name.split("/", 1)[0].casefold() for name in files}
        for item, name in zip(sources, names, strict=True):
            entries = [
                entry for entry in _tree_entries(bare, commit, item) if entry[3] == item
            ]
            if len(entries) != 1:
                raise ExternalSkillError(f"licence not found at the commit: {item}")
            if name.casefold() in taken:
                raise ExternalSkillError(f"licence file name collides: {name}")
            taken.add(name.casefold())
            mode, kind, obj, _ = entries[0]
            content, _ = _blob(bare, mode, kind, obj, item)
            files[name] = (content, False)
        if permission is not None:
            if PERMISSION_FILE.casefold() in taken:
                raise ExternalSkillError(f"upstream already has {PERMISSION_FILE}")
            files[PERMISSION_FILE] = (permission, False)
            names = [PERMISSION_FILE]
    # Every path prefix, so `Guide/a` and `guide/b` (one directory on a
    # case-insensitive disk) and file-versus-directory clashes are caught.
    seen: dict[str, str] = {}
    for path in files:
        parts = path.split("/")
        for depth in range(1, len(parts) + 1):
            prefix = "/".join(parts[:depth])
            kind = "file" if depth == len(parts) else "directory"
            key = prefix.casefold()
            if seen.setdefault(key, f"{prefix}:{kind}") != f"{prefix}:{kind}":
                raise ExternalSkillError(
                    f"vendored paths collide on a case-insensitive disk: {prefix}"
                )
    folded = [name.casefold() for name in files]
    if len(set(folded)) != len(folded):
        raise ExternalSkillError(
            "vendored file names collide on a case-insensitive disk"
        )
    return files, names


@contextmanager
def _project_lock(project_root: Path) -> Iterator[None]:
    """Serialize vendoring in one project across processes."""
    # Inside the repository's own Git directory, so every process agrees on it
    # whatever its TMPDIR.
    try:
        location = _git(project_root, "rev-parse", "--git-path", "asf-vendor.lock")
    except ExternalSkillError as error:
        raise ExternalSkillError("vendoring needs a Git repository") from error
    path = project_root / location.decode("utf-8").strip()
    with path.open("a+b") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _write_tree(directory: Path, files: Blobs) -> None:
    root = directory.resolve()
    for relative, (content, executable) in files.items():
        target = directory / relative
        if not target.resolve().is_relative_to(root):
            raise ExternalSkillError(f"vendored path escapes the tree: {relative!r}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        target.chmod(0o755 if executable else 0o644)


def vendor_skill(
    project_root: Path,
    name: str,
    repository: str,
    commit: str,
    source_path: str,
    spdx: str,
    license_paths: list[str],
    permission_file: Path | None = None,
) -> dict[str, Any]:
    """Vendor ``source_path`` and the licence files of ``repository`` at ``commit``.

    The first licence path is the licence; further paths (for example an Apache
    NOTICE) are copied beside it. The new tree is staged and swapped in under a
    project lock, and the previous tree and lock are restored if anything fails.
    """
    if not SKILL_NAME.fullmatch(name):
        raise ExternalSkillError(f"invalid skill name: {name!r}")
    if not SPDX.fullmatch(spdx):
        raise ExternalSkillError("the licence must be an SPDX identifier")
    permission = None
    if permission_file is not None:
        if not spdx.startswith(PERMISSION_LICENCE):
            raise ExternalSkillError(
                f"a skill vendored by permission needs a {PERMISSION_LICENCE}* licence"
            )
        permission = permission_file.read_bytes()
        if not permission.strip():
            raise ExternalSkillError("the permission file is empty")
    for relative in ("skills", VENDOR_ROOT, f"{VENDOR_ROOT}/{name}", LOCK_FILE):
        if (project_root / relative).is_symlink():
            raise ExternalSkillError(f"{relative} must not be a symlink")
    files, licence_names = upstream_files(
        repository, commit, source_path, license_paths, permission
    )
    entry = {
        "name": name,
        "repository": repository,
        "commit": commit,
        "source_path": _relative(source_path, "source path").rstrip("/"),
        "license": {
            "spdx": spdx,
            "sources": [_relative(item, "licence path") for item in license_paths],
            "files": licence_names,
        },
        "files": {
            key: hashlib.sha256(value).hexdigest() for key, (value, _) in files.items()
        },
        "executable": sorted(
            key for key, (_, executable) in files.items() if executable
        ),
    }
    vendor_root = project_root / VENDOR_ROOT
    vendor_root.mkdir(parents=True, exist_ok=True)
    lock_path = project_root / LOCK_FILE
    destination = vendor_root / name
    with _project_lock(project_root):
        lock = load_lock(project_root) or {"schema_version": LOCK_SCHEMA, "skills": []}
        locked = [item for item in lock["skills"] if item.get("name") == name]
        if destination.exists() and not locked:
            raise ExternalSkillError(
                f"{destination} exists and is not a locked skill; refusing to replace it"
            )
        if locked and destination.exists():
            drift = _entry_issues(project_root, locked[0], 0)
            if drift:
                raise ExternalSkillError(
                    f"{destination} differs from its lock ({'; '.join(drift)}); "
                    "refusing to replace local changes"
                )
        skills = [item for item in lock["skills"] if item.get("name") != name]
        lock["skills"] = sorted([*skills, entry], key=lambda item: str(item["name"]))
        staging = Path(
            tempfile.mkdtemp(prefix=f".{name}-staging-", dir=vendor_root.parent)
        )
        backup = staging.with_name(staging.name.replace("staging", "previous"))
        previous_lock = lock_path.read_bytes() if lock_path.is_file() else None
        staged_tree = staging / "tree"
        written = succeeded = False
        try:
            _write_tree(staged_tree, files)
            written = True
            staged_lock = staging / "lock.json"
            staged_lock.write_text(
                json.dumps(lock, indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )
            if destination.exists():
                destination.rename(backup)
            staged_tree.rename(destination)
            staged_lock.replace(lock_path)
            succeeded = True
        except BaseException:
            # Recover from what is on disk, not from how far the code got: an
            # interrupt can land between a rename and the next statement.
            if written and not staged_tree.exists() and destination.exists():
                shutil.rmtree(destination)
            if backup.exists():
                backup.rename(destination)
            if previous_lock is None:
                lock_path.unlink(missing_ok=True)
            else:
                lock_path.write_bytes(previous_lock)
            raise
        finally:
            shutil.rmtree(staging, ignore_errors=True)
            if succeeded:  # a failed recovery keeps the backup for the human
                shutil.rmtree(backup, ignore_errors=True)
    return entry


def upstream_issues(project_root: Path, refs: Sequence[str] = ()) -> list[str]:
    """Re-fetch every pinned commit and compare the vendored bytes and modes."""
    problems = lock_issues(project_root, refs)
    if problems:
        return problems
    lock = load_lock(project_root)
    for entry in lock["skills"] if lock else []:
        name = entry["name"]
        directory = project_root / VENDOR_ROOT / name
        # The permission file is the factory's own record, locked by hash.
        permission = (
            (directory / PERMISSION_FILE).read_bytes()
            if not entry["license"]["sources"]
            else None
        )
        try:
            expected, licence_names = upstream_files(
                entry["repository"],
                entry["commit"],
                entry["source_path"],
                entry["license"]["sources"],
                permission,
            )
        except ExternalSkillError as error:
            problems.append(f"{name}: {error}")
            continue
        if entry["license"]["files"] != licence_names:
            problems.append(f"{name}: locked licence files differ from upstream")
        for relative in sorted(set(expected) | set(entry["files"])):
            path = directory / relative
            if relative not in expected:
                problems.append(
                    f"{name}: not in upstream {entry['commit']}: {relative}"
                )
            elif not path.is_file() or path.read_bytes() != expected[relative][0]:
                problems.append(f"{name}: differs from upstream: {relative}")
            elif _executable(path) != expected[relative][1]:
                problems.append(f"{name}: mode differs from upstream: {relative}")
    return problems
