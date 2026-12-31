"""Select installed Solidity compilers for a source file or project."""

from __future__ import annotations

import os
import re
from pathlib import Path

from solc_select.solc_select import artifact_path, installed_versions

Version = tuple[int, int, int]

PRAGMA_RE = re.compile(r"\bpragma\s+solidity\s*([^;]+);", re.I)
TOKEN_RE = re.compile(r"(\^|>=|<=|>|<|=)?\s*(\d+)\s*\.\s*(\d+)(?:\s*\.\s*(\d+))?")
CONSTRUCTOR_RE = re.compile(r"\bconstructor\s*\(")
DECLARATION_RE = re.compile(r"\b(?:contract|library|interface)\s+[A-Za-z_$]")
FALLBACK_SOLC: tuple[str, ...] = ("0.4.26", "0.5.17", "0.6.12", "0.7.6", "0.8.20")
CONSTRUCTOR_MIN: Version = (0, 4, 22)
_IGNORED_PROJECT_DIRS = {".git", ".hg", ".svn", ".venv", "artifacts", "build", "cache", "node_modules", "out", "venv"}


_NON_CODE_RE = re.compile(r"""\"(?:\\.|[^\"\\])*(?:\"|\\?\Z)|'(?:\\.|[^'\\])*(?:'|\\?\Z)|//[^\n]*|/\*.*?(?:\*/|\Z)""", re.S)
_NOT_NEWLINE_RE = re.compile(r"[^\n]")


def blank_non_code(source: str) -> str:
    """Replace comments and string literals with spaces, keeping offsets and newlines."""
    return _NON_CODE_RE.sub(lambda match: _NOT_NEWLINE_RE.sub(" ", match.group()), source)


def _read(path: str | Path) -> str:
    return Path(path).read_text(encoding="utf-8", errors="replace")


def pragma_expressions(path: str | Path) -> list[str]:
    """Return every `pragma solidity` expression in source order, ignoring comments and strings."""
    return [match.group(1).strip() for match in PRAGMA_RE.finditer(blank_non_code(_read(path)))]


def pragma_from(path: str | Path) -> str:
    expressions = pragma_expressions(path)
    return expressions[0] if expressions else ""


def _line(source: str, offset: int) -> int:
    return source.count("\n", 0, offset) + 1


def split_sections(source: str, versions: list[Version]) -> tuple[str, list[tuple[int, int, str]]]:
    """Return the text to compile and the `(line_start, line_end, pragma)` sections it drops.

    Flattened contracts repeat compatible pragmas and must compile whole. Some
    corpora instead concatenate files whose pragmas no single release satisfies;
    then only the first unit can compile, provided it declares something.
    """
    code = blank_non_code(source)
    matches = list(PRAGMA_RE.finditer(code))
    if len(matches) <= 1 or not DECLARATION_RE.search(code, 0, matches[1].start()):
        return source, []
    if compatible_versions([match.group(1).strip() for match in matches], versions):
        return source, []
    bounds = [match.start() for match in matches[1:]] + [len(source)]
    omitted = [(_line(source, start), _line(source, end - 1), match.group(1).strip()) for match, start, end in zip(matches[1:], bounds, bounds[1:])]
    return source[: matches[1].start()], omitted


def compile_segment(source: str, versions: list[Version]) -> str:
    """Return the text to compile: the whole source unless it concatenates incompatible units."""
    return split_sections(source, versions)[0]


# Every release a pragma could name, so a conflict is told apart from a missing compiler.
_KNOWN_RELEASES: list[Version] = [(0, minor, patch) for minor in range(10) for patch in range(100)]


def pragma_conflict(path: str | Path, source: str, versions: list[Version]) -> str:
    """Describe why the pragmas of a multi-unit source admit no installed compiler."""
    code = blank_non_code(source)
    matches = list(PRAGMA_RE.finditer(code))
    expressions = [match.group(1).strip() for match in matches]
    if any(not compatible_versions([expression], _KNOWN_RELEASES) for expression in expressions):
        reason = "unrecognized pragma"
    elif compatible_versions(expressions, _KNOWN_RELEASES):
        reason = "a release satisfying all of them is not installed"
    else:
        reason = "the pragmas conflict"
    listed = "".join(f"\n  line {_line(source, match.start())}: pragma solidity {expression};" for match, expression in zip(matches, expressions))
    end = _line(source, matches[1].start() - 1)
    return f"No installed solc satisfies every pragma in {path} ({reason}):{listed}\n[spider] pass --first-section to compile only lines 1-{end} and record the rest as omitted"


def solidity_sources(path: str | Path) -> list[Path]:
    """Return deterministic Solidity inputs for a file or plain project directory."""
    source = Path(path).resolve()
    if source.is_file():
        return [source]
    if not source.is_dir():
        raise FileNotFoundError(source)
    files: list[Path] = []
    for root, directories, filenames in os.walk(source):
        directories[:] = sorted(name for name in directories if name not in _IGNORED_PROJECT_DIRS)
        files.extend(Path(root, name).resolve() for name in filenames if name.lower().endswith(".sol"))
    if not files:
        raise ValueError(f"No Solidity sources found under project directory: {source}")
    return sorted(files, key=Path.as_posix)


def _matches(version: Version, expression: str) -> bool:
    position = 0
    found = False
    for token in TOKEN_RE.finditer(expression):
        if expression[position : token.start()].strip():
            return False
        found = True
        operator, major, minor, patch = token.groups()
        other = (int(major), int(minor), int(patch or 0))
        if operator == "^":
            upper = (other[0] + 1, 0, 0) if other[0] else ((0, other[1] + 1, 0) if other[1] else (0, 0, other[2] + 1))
            valid = other <= version < upper
        elif operator:
            valid = {">=": version >= other, ">": version > other, "<=": version <= other, "<": version < other, "=": version == other}[operator]
        elif patch is None:
            valid = other <= version < (other[0], other[1] + 1, 0)
        else:
            valid = version == other
        if not valid:
            return False
        position = token.end()
    return found and not expression[position:].strip()


def _satisfies(version: Version, expression: str) -> bool:
    return any(_matches(version, branch.strip()) for branch in expression.split("||"))


def _version_key(version: Version) -> tuple[int, int, int]:
    # Pre-1.0 minor releases may be breaking: earliest minor family first, newest patch first.
    return (version[0], version[1], -version[2])


def _fmt(version: Version) -> str:
    return ".".join(map(str, version))


def compatible_versions(expressions: list[str], versions: list[Version]) -> list[str]:
    """Return versions that satisfy every non-empty pragma expression, in try order."""
    constraints = [expression for expression in expressions if expression]
    matches = [version for version in versions if all(_satisfies(version, expression) for expression in constraints)]
    return [_fmt(version) for version in sorted(matches, key=_version_key)]


def expand_candidates(expressions: list[str], versions: list[Version], uses_constructor: bool) -> list[str]:
    """Return a deterministic, de-duplicated solc retry order for one compilation unit."""
    installed = {_fmt(version) for version in versions}
    fallback = [item for item in FALLBACK_SOLC if item in installed]
    expressions = [expression.strip() for expression in expressions if expression.strip()]
    if not expressions:
        # Without a pragma any release may apply. Try the newest patch of every
        # minor family, oldest family first (pragma-less sources predate the
        # 0.5 breaking changes far more often than not), then the remaining
        # releases, so a capped ladder still covers each family once.
        ordered = sorted(versions, key=_version_key)
        heads = [version for index, version in enumerate(ordered) if index == 0 or ordered[index - 1][:2] != version[:2]]
        return list(dict.fromkeys([_fmt(version) for version in heads + ordered] + fallback))

    intersection = compatible_versions(expressions, versions)
    if intersection:
        # solc rejects any source whose pragma it does not satisfy, so only the
        # compatible releases can succeed. Constructor syntax needs >=0.4.22.
        if not uses_constructor:
            return intersection
        return sorted(intersection, key=lambda item: tuple(map(int, item.split("."))) < CONSTRUCTOR_MIN)
    # No installed release satisfies every pragma (conflicting or unavailable):
    # try each pragma's own releases, then its minor family, then the fallbacks.
    order: list[str] = []
    distinct = sorted(set(expressions))
    for expression in distinct:
        order += compatible_versions([expression], versions)
    for expression in distinct:
        token = TOKEN_RE.search(expression)
        if token is not None:
            family = (int(token.group(2)), int(token.group(3)))
            order += [_fmt(version) for version in sorted((v for v in versions if v[:2] == family), key=_version_key)]
    return list(dict.fromkeys(order + fallback))


def installed_solc_versions() -> list[Version]:
    return sorted(tuple(map(int, item.split("."))) for item in installed_versions() if artifact_path(item).is_file())


def solc_candidates(path: str | Path, version: str | None = None) -> list[tuple[str, Path]]:
    """Return `(version, binary)` pairs to try for a file or project, most likely first."""
    if version is not None:
        binary = artifact_path(version)
        if not binary.is_file():
            raise ValueError(f"solc {version} is not installed; run `solc-select install {version}`")
        return [(version, binary)]
    source_files = solidity_sources(path)
    installed = installed_solc_versions()
    texts = [blank_non_code(compile_segment(_read(source), installed)) for source in source_files]
    expressions = [match.group(1).strip() for text in texts for match in PRAGMA_RE.finditer(text)]
    uses_constructor = any(CONSTRUCTOR_RE.search(text) for text in texts)
    selected = expand_candidates(expressions, installed, uses_constructor)
    if not selected:
        constraints = sorted(set(filter(None, expressions)))
        raise ValueError(f"No installed solc satisfies {constraints!r}" if constraints else "No installed solc satisfies missing pragma")
    return [(item, artifact_path(item)) for item in selected]
