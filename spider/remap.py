"""Assemble Solidity import remappings: explicit ones, and opt-in local discovery."""

from __future__ import annotations

import os
import re
from collections import deque
from pathlib import Path

REMAPPING_FILES = ("remappings.txt", "foundry.toml")
_ROOT_MARKERS = (*REMAPPING_FILES, ".git", "lib", "node_modules")

Remapping = tuple[str, str, str]  # (context, prefix, target)


class AmbiguousImportError(ValueError):
    """Raised when discovery finds several local files for one import, or conflicting targets."""


def _parse(text: str) -> Remapping | None:
    head, separator, target = text.strip().partition("=")
    if not separator or not head:
        return None
    context, colon, prefix = head.partition(":")
    return (context, prefix, target) if colon else ("", head, target)


def _render(context: str, prefix: str, target: str) -> str:
    return f"{context}:{prefix}={target}" if context else f"{prefix}={target}"


def _absolute(target: str, base: Path) -> str:
    """Return a remapping target as a normalized absolute posix path, keeping a trailing slash."""
    resolved = Path(os.path.normpath(os.path.join(base, target))).as_posix()
    return resolved + "/" if target.endswith(("/", "\\")) and not resolved.endswith("/") else resolved


def _canonical(text: str, base: Path) -> str:
    parsed = _parse(text)
    return text if parsed is None else _render(parsed[0], parsed[1], _absolute(parsed[2], base))


def project_scope(path: Path) -> list[Path]:
    """Return the directories discovery may read: the input directory up to its project root.

    The root is the nearest of the input directory and its ancestors that holds a
    remapping file, `.git`, `lib`, or `node_modules`. The walk never reaches the
    filesystem root or the home directory; with no marker the root is the input
    directory itself.
    """
    start = path if path.is_dir() else path.parent
    try:
        home = Path.home()
    except RuntimeError:  # no resolvable home directory
        home = None
    chain = [start]
    for parent in start.parents:
        if parent == Path(parent.anchor) or parent == home:
            break
        chain.append(parent)
    for index, directory in enumerate(chain):
        if any((directory / marker).exists() for marker in _ROOT_MARKERS):
            return chain[: index + 1]
    return [start]


_TOML_HEADER = re.compile(r"^[ \t]*\[([^\[\]\n]*)\][ \t]*(?:#[^\n]*)?$", re.M)
_TOML_REMAPPINGS = re.compile(r"^[ \t]*remappings[ \t]*=[ \t]*\[(.*?)\]", re.M | re.S)
_TOML_TOKEN = re.compile(r'"((?:\\.|[^"\\\n])*)"|\'([^\'\n]*)\'|#[^\n]*')


def _toml_remappings_fallback(text: str) -> list[str]:
    """Read `[profile.default] remappings` without a TOML library (Python 3.10)."""
    headers = list(_TOML_HEADER.finditer(text))
    for index, header in enumerate(headers):
        if header.group(1).replace(" ", "") != "profile.default":
            continue
        end = headers[index + 1].start() if index + 1 < len(headers) else len(text)
        match = _TOML_REMAPPINGS.search(text, header.end(), end)
        if not match:
            return []
        values = []
        for token in _TOML_TOKEN.finditer(match.group(1)):
            basic, literal = token.group(1), token.group(2)
            if basic is not None:
                values.append(re.sub(r"\\(.)", r"\1", basic))
            elif literal is not None:
                values.append(literal)
        return values
    return []


def foundry_remappings(text: str) -> list[str]:
    """Return `[profile.default] remappings` from foundry.toml text."""
    try:
        import tomllib
    except ModuleNotFoundError:  # Python 3.10
        return _toml_remappings_fallback(text)
    try:
        profile = tomllib.loads(text).get("profile", {}).get("default", {})
    except tomllib.TOMLDecodeError as error:
        raise ValueError(f"cannot parse foundry.toml: {error}") from error
    values = profile.get("remappings", []) if isinstance(profile, dict) else []
    return [value for value in values if isinstance(value, str)] if isinstance(values, list) else []


def _file_remappings(scope: list[Path]) -> list[tuple[Remapping, str]]:
    found: list[tuple[Remapping, str]] = []
    for directory in scope:
        for name in REMAPPING_FILES:
            file = directory / name
            if not file.is_file():
                continue
            text = file.read_text(encoding="utf-8", errors="replace")
            lines = text.splitlines() if name == "remappings.txt" else foundry_remappings(text)
            origin = f"{name}:{file.as_posix()}"
            for line in lines:
                if line.strip().startswith("#") or (parsed := _parse(line)) is None:
                    continue
                context, prefix, target = parsed
                found.append(((context, prefix, _absolute(target, directory)), origin))
    return found


def _candidates(scope: list[Path], import_path: str) -> list[tuple[str, str, Path]]:
    """Return distinct ``(prefix, target, file)`` local matches for a non-relative import.

    Layouts are tried per directory in this order: `node_modules/`, `lib/`,
    Foundry `lib/<name>/src/`, `contracts/`, and the directory itself.
    """
    parts = import_path.split("/")
    package = 2 if parts[0].startswith("@") and len(parts) > 2 else 1
    prefix = "/".join(parts[:package]) + ("/" if len(parts) > package else "")
    slash = "/" if prefix.endswith("/") else ""

    def layout(root: Path) -> tuple[str, str, Path]:
        return prefix, (root / prefix).as_posix() + slash, root / import_path

    layouts: list[tuple[str, str, Path]] = []
    for directory in scope:
        layouts += [layout(directory / "node_modules"), layout(directory / "lib")]
        if len(parts) > 1:
            source = directory / "lib" / parts[0] / "src"
            layouts.append((parts[0] + "/", source.as_posix() + "/", source.joinpath(*parts[1:])))
        layouts += [layout(directory / "contracts"), layout(directory)]
    matches: dict[Path, tuple[str, str, Path]] = {}
    for layout in layouts:
        file = layout[2]
        if file.is_file():
            matches.setdefault(file.resolve(), layout)
    return list(matches.values())


def _matching(remappings: list[Remapping], import_path: str) -> Remapping | None:
    applicable = [remapping for remapping in remappings if import_path.startswith(remapping[1])]
    return max(applicable, key=lambda remapping: len(remapping[1])) if applicable else None


def _import_paths(text: str) -> list[str]:
    from .extract import _solidity_import_aliases

    return [path.replace("\\", "/") for path, _ in _solidity_import_aliases(text)]


def solc_remappings(
    path: Path,
    project_input: bool,
    contents: dict[Path, str],
    cli_remaps: list[str] | None,
    auto_remap: bool,
) -> tuple[list[str] | None, list[dict[str, str]]]:
    """Return the remappings to compile with and their `graph.solc_remappings` metadata.

    Without ``auto_remap`` the explicit remappings pass through unchanged. With
    it, remapping files in the project scope and unambiguous local matches for
    unresolved non-relative imports are appended. Explicit remappings win: a
    discovered remapping under an explicit prefix is dropped.
    """
    base = path if project_input else Path.cwd()
    metadata = [{"remapping": _canonical(remap, base), "origin": "cli"} for remap in cli_remaps or []]
    if not auto_remap:
        return cli_remaps, metadata
    explicit = [parsed for remap in cli_remaps or [] if (parsed := _parse(remap))]
    scope = project_scope(path)
    compile_remaps = list(cli_remaps or [])
    known: list[Remapping] = [(context, prefix, _absolute(target, base)) for context, prefix, target in explicit]
    for remapping, origin in _file_remappings(scope):
        context, prefix, _ = remapping
        if any(context == other[0] and prefix.startswith(other[1]) for other in explicit):
            continue  # an explicit remapping owns this prefix
        if any((context, prefix) == other[:2] for other in known):
            continue  # first file wins: remappings.txt before foundry.toml, nearest directory first
        known.append(remapping)
        compile_remaps.append(_render(*remapping))
        metadata.append({"remapping": _render(*remapping), "origin": origin})

    automatic: dict[str, str] = {}
    queue = deque(sorted(contents, key=Path.as_posix))
    seen = set(queue)
    while queue:
        file = queue.popleft()
        try:
            text = contents[file] if file in contents else file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for import_path in _import_paths(text):
            if import_path.startswith(("./", "../")):
                resolved = Path(os.path.normpath(file.parent / import_path))
            elif remapping := _matching(known, import_path):
                resolved = Path(remapping[2] + import_path[len(remapping[1]) :])
            elif (base / import_path).is_file():
                resolved = base / import_path
            else:
                matches = _candidates(scope, import_path)
                if not matches:
                    continue
                if len(matches) > 1:
                    listed = ", ".join(match[2].as_posix() for match in matches)
                    raise AmbiguousImportError(f'Source "{import_path}" not found: --auto-remap matched {len(matches)} distinct files: {listed}')
                prefix, target, resolved = matches[0]
                if automatic.setdefault(prefix, target) != target:
                    raise AmbiguousImportError(
                        f'Source "{import_path}" not found: --auto-remap maps prefix {prefix!r} to both {automatic[prefix]} and {target}'
                    )
            resolved = resolved.resolve()
            if resolved.is_file() and resolved not in seen:
                seen.add(resolved)
                queue.append(resolved)
    for prefix in sorted(automatic):
        remapping = f"{prefix}={automatic[prefix]}"
        compile_remaps.append(remapping)
        metadata.append({"remapping": remapping, "origin": "auto"})
    return (compile_remaps if len(compile_remaps) > len(cli_remaps or []) else cli_remaps), metadata
