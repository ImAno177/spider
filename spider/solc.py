"""Select installed Solidity compilers for a source file or project."""

from __future__ import annotations

import functools
import os
import re
import tempfile
from collections.abc import Callable
from pathlib import Path

from solc_select.solc_select import artifact_path, get_available_versions, install_artifacts, installed_versions

Version = tuple[int, int, int]

PRAGMA_RE = re.compile(r"\bpragma\s+solidity\b([^;]*);", re.I)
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


def _unquote(expression: str) -> str:
    # solc accepts `pragma solidity "0.5.1";`: keep string contents, blank comments.
    return _NON_CODE_RE.sub(lambda match: match.group()[1:-1] if match.group()[0] in "\"'" else " ", expression).strip()


def pragma_matches(source: str) -> list[tuple[int, str]]:
    """Return `(offset, expression)` for each `pragma solidity` outside comments and strings."""
    return [(match.start(), _unquote(source[match.start(1) : match.end(1)])) for match in PRAGMA_RE.finditer(blank_non_code(source))]


_ESCAPED_BYTE_RE = re.compile("[\udc80-\udcff]")


def decode_source(data: bytes) -> str:
    """Decode UTF-8 source, replacing each undecodable byte with `?` so byte offsets stay exact."""
    return _ESCAPED_BYTE_RE.sub("?", data.decode("utf-8", errors="surrogateescape"))


def _read(path: str | Path) -> str:
    return decode_source(Path(path).read_bytes())


def pragma_expressions(path: str | Path) -> list[str]:
    """Return every `pragma solidity` expression in source order, ignoring comments and strings."""
    return [expression for _, expression in pragma_matches(_read(path))]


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
    matches = pragma_matches(source)
    if len(matches) <= 1 or not DECLARATION_RE.search(blank_non_code(source), 0, matches[1][0]):
        return source, []
    if compatible_versions([expression for _, expression in matches], versions):
        return source, []
    bounds = [offset for offset, _ in matches[1:]] + [len(source)]
    omitted = [(_line(source, start), _line(source, end - 1), expression) for (_, expression), start, end in zip(matches[1:], bounds, bounds[1:])]
    return source[: matches[1][0]], omitted


def _blank(text: str) -> str:
    # One space per UTF-8 byte keeps every byte offset of the remaining text.
    return "".join(char if char == "\n" else " " * len(char.encode("utf-8")) for char in text)


def section_sources(source: str) -> list[tuple[int, int, str, str]]:
    """Return `(line_start, line_end, pragma, text)` per pragma section of a multi-unit source.

    The first section runs from the start of the file to the line before the
    second pragma. Each `text` keeps its own section and blanks every other
    byte, so compiling it under the original path keeps source anchors exact.
    """
    matches = pragma_matches(source)
    bounds = [0] + [offset for offset, _ in matches[1:]] + [len(source)]
    return [
        (_line(source, start), _line(source, end - 1), expression, _blank(source[:start]) + source[start:end] + _blank(source[end:]))
        for (_, expression), start, end in zip(matches, bounds, bounds[1:])
    ]


def compile_segment(source: str, versions: list[Version]) -> str:
    """Return the text to compile: the whole source unless it concatenates incompatible units."""
    return split_sections(source, versions)[0]


# Every release a pragma could name, so a conflict is told apart from a missing compiler.
_KNOWN_RELEASES: list[Version] = [(0, minor, patch) for minor in range(10) for patch in range(100)]


def pragma_conflict(path: str | Path, source: str, versions: list[Version]) -> str:
    """Describe why the pragmas of a multi-unit source admit no installed compiler."""
    matches = pragma_matches(source)
    expressions = [expression for _, expression in matches]
    if any(not compatible_versions([expression], _KNOWN_RELEASES) for expression in expressions):
        reason = "unrecognized pragma"
    elif compatible_versions(expressions, _KNOWN_RELEASES):
        reason = "a release satisfying all of them is not installed"
    else:
        reason = "the pragmas conflict"
    listed = "".join(f"\n  line {_line(source, offset)}: pragma solidity {expression};" for offset, expression in matches)
    end = _line(source, matches[1][0] - 1)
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


def _heads(ordered: list[Version]) -> list[Version]:
    """Return the first version of each minor family in `ordered`."""
    return [version for index, version in enumerate(ordered) if index == 0 or ordered[index - 1][:2] != version[:2]]


def compatible_versions(expressions: list[str], versions: list[Version]) -> list[str]:
    """Return versions that satisfy every non-empty pragma expression, in try order.

    The newest patch of each allowed minor family comes first, then the oldest
    (often the release a caret pragma names), then the rest, so a capped ladder
    spans the whole range instead of only adjacent newer patches.
    """
    constraints = [expression for expression in expressions if expression]
    matches = sorted((version for version in versions if all(_satisfies(version, expression) for expression in constraints)), key=_version_key)
    return list(dict.fromkeys(_fmt(version) for version in _heads(matches) + _heads(matches[::-1])[::-1] + matches))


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
        return list(dict.fromkeys([_fmt(version) for version in _heads(ordered) + ordered] + fallback))

    intersection = compatible_versions(expressions, versions)
    if intersection:
        # solc rejects any source whose pragma it does not satisfy, so only the
        # compatible releases can succeed. Constructor syntax needs >=0.4.22.
        if not uses_constructor:
            return intersection
        return list(dict.fromkeys(compatible_versions(expressions, [version for version in versions if version >= CONSTRUCTOR_MIN]) + intersection))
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


class SolcUnavailable(ValueError):
    """No usable compiler exists for the requested version or pragmas; retrying cannot help."""


def installed_solc_versions() -> list[Version]:
    return sorted(tuple(map(int, item.split("."))) for item in installed_versions() if artifact_path(item).is_file())


@functools.lru_cache(maxsize=1)
def known_releases() -> tuple[Version, ...] | None:
    """Return every release solc-select can install, or None when the list is unavailable (offline)."""
    try:
        return tuple(sorted(tuple(map(int, item.split("."))) for item in get_available_versions()))
    except Exception:
        return None


def _parses(expression: str) -> bool:
    for branch in expression.split("||"):
        position, found = 0, False
        for token in TOKEN_RE.finditer(branch):
            if branch[position : token.start()].strip():
                return False
            found, position = True, token.end()
        if not found or branch[position:].strip():
            return False
    return True


def _grid(expressions: list[str]) -> list[Version]:
    # Every pragma bound is an integer triple, so a satisfiable range contains a
    # version no component of which exceeds the largest bound plus one.
    limits = [0, 0, 0]
    for expression in expressions:
        for token in TOKEN_RE.finditer(expression):
            for index, value in enumerate(token.groups()[1:]):
                limits[index] = max(limits[index], min(int(value or 0), 200))
    return [(major, minor, patch) for major in range(limits[0] + 2) for minor in range(limits[1] + 2) for patch in range(limits[2] + 2)]


def summarize_versions(versions: list[Version]) -> str:
    """Render versions compactly, collapsing contiguous patch runs: `0.4.0-0.4.26, 0.5.17`."""
    parts: list[str] = []
    for version in sorted(versions):
        if parts and parts[-1][1][:2] == version[:2] and parts[-1][1][2] + 1 == version[2]:
            parts[-1] = (parts[-1][0], version)
        else:
            parts.append((version, version))
    return ", ".join(_fmt(low) if low == high else f"{_fmt(low)}-{_fmt(high)}" for low, high in parts) or "none"


def diagnose_pragmas(expressions: list[str], installed: list[Version], releases: tuple[Version, ...] | None) -> tuple[str, str | None] | None:
    """Classify pragmas no installed compiler satisfies.

    Returns `("missing", release)` when a release satisfies every pragma (release is
    None when the release list is unavailable), `("impossible", None)` when some
    pragma names no release at all, and None when the pragmas are satisfied,
    conflict with each other, or use syntax this scanner does not parse; those
    keep the compiler retry ladder.
    """
    constraints = [expression for expression in expressions if expression]
    if not constraints or compatible_versions(constraints, installed) or not all(_parses(item) for item in constraints):
        return None
    if releases is not None:
        universe = sorted(set(releases) | set(installed))
        matching = [version for version in universe if all(_satisfies(version, item) for item in constraints)]
        if matching:
            return "missing", _fmt(max(matching))
        if any(not any(_satisfies(version, item) for version in universe) for item in set(constraints)):
            return "impossible", None
        return None
    grid = _grid(constraints)
    if any(all(_satisfies(version, item) for item in constraints) for version in grid):
        return "missing", None
    return None


def _unavailable_message(constraints: list[str], installed: list[Version], kind: str, release: str | None) -> str:
    shown = ", ".join(f"'{item}'" for item in sorted(set(constraints)))
    if kind == "impossible":
        return f"Pragma {shown} names no solc release; installing compilers cannot help (installed: {summarize_versions(installed)})"
    message = f"No installed solc satisfies pragma {shown}; installed: {summarize_versions(installed)}"
    if release is None:
        return message + "; the solc release list is unavailable, so no install command can be suggested"
    return message + f"; run `solc-select install {release}` or pass --auto-install-solc"


def install_solc(version: str) -> bool:
    """Install one solc release through solc-select, serialized across processes."""
    lock_path = Path(tempfile.gettempdir()) / f"spider-solc-install-{version}.lock"
    with open(lock_path, "a+") as lock:
        try:
            import fcntl

            fcntl.flock(lock, fcntl.LOCK_EX)
        except ImportError:  # Windows: no advisory lock; solc-select skips installed versions
            pass
        if not artifact_path(version).is_file():
            install_artifacts([version], silent=True)
    return artifact_path(version).is_file()


def _pragmas(source_files: list[Path], installed: list[Version]) -> tuple[list[str], bool]:
    segments = [compile_segment(_read(source), installed) for source in source_files]
    expressions = [expression for segment in segments for _, expression in pragma_matches(segment)]
    return expressions, any(CONSTRUCTOR_RE.search(blank_non_code(segment)) for segment in segments)


def solc_candidates(path: str | Path, version: str | None = None, *, auto_install: bool = False) -> list[tuple[str, Path]]:
    """Return `(version, binary)` pairs to try for a file or project, most likely first.

    Raise SolcUnavailable instead of trying compilers solc would reject: when no
    installed release satisfies the pragmas but one exists (unless `auto_install`
    installs it), or when a pragma names no release.
    """
    if version is not None:
        binary = artifact_path(version)
        if not binary.is_file() and not (auto_install and install_solc(version)):
            raise SolcUnavailable(f"solc {version} is not installed; run `solc-select install {version}`")
        return [(version, binary)]
    source_files = solidity_sources(path)
    return _ranked(lambda installed: _pragmas(source_files, installed), auto_install)


def section_candidates(section: str, *, auto_install: bool = False) -> list[tuple[str, Path]]:
    """Return `(version, binary)` pairs for one text from `section_sources`."""
    scanned = [expression for _, expression in pragma_matches(section)], bool(CONSTRUCTOR_RE.search(blank_non_code(section)))
    return _ranked(lambda installed: scanned, auto_install)


def _ranked(scan: Callable[[list[Version]], tuple[list[str], bool]], auto_install: bool) -> list[tuple[str, Path]]:
    # `scan` reads the pragmas again after an install: section splitting depends on the installed set.
    installed = installed_solc_versions()
    expressions, uses_constructor = scan(installed)
    if (problem := diagnose_pragmas(expressions, installed, None)) is not None:
        # Only a pragma installed compilers cannot satisfy pays for the release lookup.
        problem = diagnose_pragmas(expressions, installed, known_releases())
    if problem is not None:
        kind, release = problem
        if not (kind == "missing" and release and auto_install and install_solc(release)):
            raise SolcUnavailable(_unavailable_message(expressions, installed, kind, release))
        installed = installed_solc_versions()
        expressions, uses_constructor = scan(installed)
    selected = expand_candidates(expressions, installed, uses_constructor)
    if not selected:
        constraints = sorted(set(filter(None, expressions)))
        raise SolcUnavailable(f"No installed solc satisfies {constraints!r}" if constraints else "No installed solc satisfies missing pragma")
    return [(item, artifact_path(item)) for item in selected]


def preflight(files: list[Path]) -> dict[str, object]:
    """Report, without compiling, the compilers a corpus needs and which are missing."""
    installed = installed_solc_versions()
    releases = known_releases()
    needed: dict[str, int] = {}
    missing: dict[str, int] = {}
    counts = {"files": len(files), "no_pragma": 0, "installed": 0, "missing": 0, "missing_unknown_release": 0, "conflicting": 0, "impossible": 0, "unparsed": 0}
    for source in files:
        expressions = [item for item in _pragmas([source], installed)[0] if item]
        if not expressions:
            counts["no_pragma"] += 1
        elif selected := compatible_versions(expressions, installed):
            counts["installed"] += 1
            needed[selected[0]] = needed.get(selected[0], 0) + 1
        elif not all(_parses(item) for item in expressions):
            counts["unparsed"] += 1
        elif (problem := diagnose_pragmas(expressions, installed, releases)) is None:
            counts["conflicting"] += 1
        elif problem[0] == "impossible":
            counts["impossible"] += 1
        elif problem[1] is None:
            counts["missing_unknown_release"] += 1
        else:
            counts["missing"] += 1
            needed[problem[1]] = needed.get(problem[1], 0) + 1
            missing[problem[1]] = missing.get(problem[1], 0) + 1
    order = lambda item: tuple(map(int, item.split(".")))  # noqa: E731
    return {
        **counts,
        "needed": dict(sorted(needed.items(), key=lambda pair: order(pair[0]))),
        "installed_versions": summarize_versions(installed),
        "missing_versions": sorted(missing, key=order),
        "release_list": releases is not None,
        "install_command": f"solc-select install {' '.join(sorted(missing, key=order))}" if missing else None,
    }
