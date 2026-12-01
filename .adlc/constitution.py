"""The ASF constitution (specification §15.1).

``CONSTITUTION.md`` at the project root holds numbered, versioned articles. A
project may add articles but may not remove or change one: compared with the
base branch, a missing or edited article is a weakened gate. Rulings must cite
an article that exists.
"""

from __future__ import annotations

import hashlib
import json
import re
import stat
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

CONSTITUTION_FILE = "CONSTITUTION.md"
VERSION_LINE = re.compile(r"^Version: (\d+\.\d+\.\d+)\s*$", re.M)
ARTICLE_HEADING = re.compile(r"^## (A[1-9][0-9]*)\. (\S.*)$")
ARTICLE_ID = re.compile(r"^A[1-9][0-9]*$")
# Raw HTML and code fences can hide text from a reader while the parser still
# sees it, so the constitution is plain Markdown only.
HIDING_CONSTRUCTS = re.compile(r"<[A-Za-z/!?]|^\s*(?:```|~~~)|^ {0,3}\[[^\]]*\]:")
# Anything but \n and \t that a parser or renderer may treat as a line break or
# hide: other C0/C1 controls, and Unicode line and paragraph separators.
FORBIDDEN_CHARACTERS = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u2028\u2029]")
# Only an unindented level-1 or level-2 heading ends an article: an indented
# one may sit inside a list item, so its text stays in the article's digest.
SECTION_HEADING = re.compile(r"^#{1,2}(?:\s|$)")
# Any ATX heading; one that names an article must use the canonical form.
ANY_HEADING = re.compile(r"^ {0,3}#{1,6}(?:[ \t]+(.*?))?[ \t]*$")
# A heading that mentions an article ID anywhere (also inside emphasis or code)
# must be the canonical heading of that article.
NAMES_ARTICLE = re.compile(r"(?<![A-Za-z0-9])A[0-9]+(?![0-9])")
# A setext underline turns the line above it into a heading the parser ignores.
SETEXT_UNDERLINE = re.compile(r"^ {0,3}(?:=+|-+)[ \t]*$")
INHERITED_ARTICLES = "defaults/constitution-articles.json"
REGULAR_MODES = (b"100644", b"100755")


class ConstitutionError(ValueError):
    """The constitution is missing, malformed or weakened."""


@dataclass(frozen=True)
class Constitution:
    version: str
    articles: dict[str, str]  # article ID -> normalized heading and body


def parse_constitution(text: str, source: str = CONSTITUTION_FILE) -> Constitution:
    """Parse a strict, plain-Markdown constitution.

    Lines end only with ``\\n``. An article runs from its ``## A<n>.`` heading to the
    next level-1 or level-2 heading, so subsections stay part of the article.
    """
    hidden = FORBIDDEN_CHARACTERS.search(text)
    if hidden:
        raise ConstitutionError(
            f"{source} contains control or line-separator character "
            f"U+{ord(hidden.group()):04X}; only \\n line endings are allowed"
        )
    lines = text.split("\n")
    for number, line in enumerate(lines, start=1):
        heading = ANY_HEADING.match(line)
        if (
            heading
            and NAMES_ARTICLE.search(heading.group(1) or "")
            and not ARTICLE_HEADING.match(line)
        ):
            raise ConstitutionError(
                f"{source} line {number}: an article heading must be exactly "
                "'## A<n>. <title>'"
            )
        if SETEXT_UNDERLINE.match(line) and number > 1 and lines[number - 2].strip():
            raise ConstitutionError(
                f"{source} line {number}: setext headings are not allowed; use '##'"
            )
        if HIDING_CONSTRUCTS.search(line):
            raise ConstitutionError(
                f"{source} line {number}: raw HTML (including comments), code "
                "fences and link reference definitions are not allowed (they can "
                "hide articles)"
            )
    version = VERSION_LINE.search(text)
    if version is None:
        raise ConstitutionError(f"{source} has no 'Version: X.Y.Z' line")
    articles: dict[str, list[str]] = {}
    current: list[str] | None = None
    for line in lines:
        heading = ARTICLE_HEADING.match(line)
        if heading:
            article_id = heading.group(1)
            if article_id in articles:
                raise ConstitutionError(f"{source} defines {article_id} twice")
            current = articles[article_id] = [line.rstrip()]
        elif SECTION_HEADING.match(line):
            current = None
        elif current is not None:
            current.append(line.rstrip())
    if not articles:
        raise ConstitutionError(f"{source} defines no articles")
    # Only trailing whitespace and surrounding blank lines are dropped: leading
    # indentation and blank lines carry Markdown structure (nesting, lists).
    normalized = {
        key: "\n".join(part.rstrip() for part in lines).strip("\n")
        for key, lines in articles.items()
    }
    return Constitution(version.group(1), normalized)


def _decode(data: bytes, source: str) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ConstitutionError(f"{source} is not valid UTF-8") from error


def load_constitution(project_root: Path) -> Constitution:
    return read_constitution(project_root / CONSTITUTION_FILE, CONSTITUTION_FILE)


def read_constitution(path: Path, label: str) -> Constitution:
    """Read a regular file (never a symlink, FIFO or device) and parse it."""
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError as error:
        raise ConstitutionError(f"missing {label}") from error
    if not stat.S_ISREG(mode):
        raise ConstitutionError(f"{label} must be a regular file")
    try:
        data = path.read_bytes()
    except OSError as error:
        raise ConstitutionError(f"cannot read {label}") from error
    return parse_constitution(_decode(data, label), label)


def _git(project_root: Path, *arguments: str) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(
            ("git", *arguments),
            cwd=project_root,
            capture_output=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ConstitutionError(f"git {arguments[0]} failed: {error}") from error


def _blob(project_root: Path, mode: bytes, blob: bytes, source: str) -> Constitution:
    if mode not in REGULAR_MODES:
        raise ConstitutionError(f"{source} is not a regular file")
    content = _git(project_root, "cat-file", "blob", blob.decode("ascii"))
    if content.returncode != 0:
        raise ConstitutionError(f"cannot read {source}")
    return parse_constitution(_decode(content.stdout, source), source)


def tree_constitution(project_root: Path, ref: str) -> Constitution | None:
    """The constitution committed at ``ref``; ``None`` only if provably absent."""
    listing = _git(project_root, "ls-tree", "-z", ref, "--", CONSTITUTION_FILE)
    if listing.returncode != 0:
        raise ConstitutionError(f"cannot read the tree of {ref}")
    if not listing.stdout:
        return None
    mode, kind, blob = listing.stdout.split(b"\t", 1)[0].split(b" ")
    if kind != b"blob":
        raise ConstitutionError(f"{ref}:{CONSTITUTION_FILE} is not a regular file")
    return _blob(project_root, mode, blob, f"{ref}:{CONSTITUTION_FILE}")


def index_constitution(project_root: Path) -> Constitution | None:
    """The staged constitution; ``None`` only if it is not in the index."""
    listing = _git(project_root, "ls-files", "-s", "-z", "--", CONSTITUTION_FILE)
    if listing.returncode != 0:
        raise ConstitutionError("cannot read the index")
    entries = [item for item in listing.stdout.split(b"\0") if item]
    if not entries:
        return None
    if len(entries) != 1:
        raise ConstitutionError(f"{CONSTITUTION_FILE} has unresolved index entries")
    mode, blob, _stage = entries[0].split(b"\t", 1)[0].split(b" ")
    return _blob(project_root, mode, blob, f"the staged {CONSTITUTION_FILE}")


def article_digests(constitution: Constitution) -> dict[str, str]:
    """The SHA-256 of each article's normalized text."""
    return {
        key: hashlib.sha256(text.encode("utf-8")).hexdigest()
        for key, text in constitution.articles.items()
    }


def inherited_articles(core_root: Path) -> dict[str, str]:
    """The article digests the core ships: articles every project inherits."""
    path = core_root / INHERITED_ARTICLES
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        digests = value["articles"]
    except (OSError, UnicodeDecodeError, ValueError, KeyError, TypeError) as error:
        raise ConstitutionError(
            f"cannot read the core's {INHERITED_ARTICLES}"
        ) from error
    if (
        not isinstance(digests, dict)
        or not digests
        or not all(
            isinstance(key, str)
            and ARTICLE_ID.fullmatch(key)
            and isinstance(digest, str)
            and re.fullmatch(r"[0-9a-f]{64}", digest)
            for key, digest in digests.items()
        )
    ):
        raise ConstitutionError(f"the core's {INHERITED_ARTICLES} is malformed")
    return dict(digests)


def approved_digests(
    project_root: Path, refs: list[str], core_root: Path
) -> dict[str, str]:
    """Articles approved outside the candidate: inherited ones and the base's."""
    approved = inherited_articles(core_root)
    for ref in refs:
        base = tree_constitution(project_root, ref)
        if base is not None:
            approved.update(article_digests(base))
    return approved


def require_article(
    project_root: Path, article: str | None, approved: dict[str, str]
) -> tuple[str, str]:
    """Return the cited article ID and the SHA-256 of its normalized text.

    The article must be approved (inherited by the core or on the base branch)
    with exactly the text it has now; an article that exists only in the
    candidate cannot be cited until it lands.
    """
    if not article or not ARTICLE_ID.fullmatch(article.strip()):
        raise ConstitutionError(
            "a ruling must cite a constitution article by ID (for example A4)"
        )
    article = article.strip()
    digests = article_digests(load_constitution(project_root))
    if article not in digests:
        raise ConstitutionError(f"{CONSTITUTION_FILE} has no article {article}")
    if approved.get(article) != digests[article]:
        raise ConstitutionError(
            f"article {article} is not approved on the base branch; only approved "
            "articles can be cited"
        )
    return article, digests[article]


def inherited_weakening(project_root: Path, core_root: Path) -> list[str]:
    """Inherited articles missing or changed in the working tree (before Git)."""
    try:
        inherited = inherited_articles(core_root)
        current = article_digests(load_constitution(project_root))
    except ConstitutionError as error:
        return [str(error)]
    return [
        f"inherited article {article_id} was "
        f"{'removed' if article_id not in current else 'changed'}"
        for article_id, digest in sorted(inherited.items())
        if current.get(article_id) != digest
    ]


def ref_weakening(project_root: Path, ref: str, core_root: Path) -> list[str]:
    """Inherited articles missing or changed in the constitution committed at ``ref``."""
    try:
        inherited = inherited_articles(core_root)
        committed = tree_constitution(project_root, ref)
    except ConstitutionError as error:
        return [str(error)]
    current = article_digests(committed) if committed else {}
    return [
        f"inherited article {article_id} was "
        f"{'removed' if article_id not in current else 'changed'} in {ref}"
        for article_id, digest in sorted(inherited.items())
        if current.get(article_id) != digest
    ]


def constitution_weakening(
    project_root: Path, refs: list[str], core_root: Path
) -> list[str]:
    """Describe every protected article removed or changed in the candidate.

    Protected articles are those of each base ref and those whose digests the
    core ships in ``defaults/constitution-articles.json`` (the inherited articles,
    which also guard a project's first commit). The candidate is the working tree, the index and the
    commit at ``HEAD``: a commit that weakens an article fails even if the
    working copy restores it.
    """
    findings: list[str] = []
    try:
        inherited = inherited_articles(core_root)
    except ConstitutionError as error:
        return [str(error)]
    candidates: dict[str, Constitution | None] = {}
    readers: list[tuple[str, Callable[[], Constitution | None]]] = [
        ("working tree", lambda: load_constitution(project_root)),
        ("index", lambda: index_constitution(project_root)),
    ]
    try:
        head = _git(project_root, "rev-parse", "--verify", "--quiet", "HEAD")
    except ConstitutionError as error:
        return [str(error)]
    if head.returncode == 0:
        readers.append(("HEAD commit", lambda: tree_constitution(project_root, "HEAD")))
    for label, reader in readers:
        try:
            candidates[label] = reader()
        except ConstitutionError as error:
            findings.append(str(error))
    if findings:
        return findings
    protected: list[tuple[str, dict[str, str]]] = [("the inherited core", inherited)]
    for ref in refs:
        try:
            base = tree_constitution(project_root, ref)
        except ConstitutionError as error:
            findings.append(str(error))
            continue
        if base is not None:  # None: the base has no constitution yet
            protected.append((ref, article_digests(base)))
    for ref, protected_digests in protected:
        for label, candidate in candidates.items():
            if candidate is None:
                findings.append(
                    f"the {label} has no {CONSTITUTION_FILE} but {ref} does"
                )
                continue
            current = article_digests(candidate)
            for article_id, digest in protected_digests.items():
                if article_id not in current:
                    findings.append(
                        f"article {article_id} of {ref} was removed in the {label}"
                    )
                elif current[article_id] != digest:
                    findings.append(
                        f"article {article_id} of {ref} was changed in the {label}"
                    )
    return findings
