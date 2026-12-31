"""Public extraction facade and Slither project compilation."""

from __future__ import annotations

import os
import posixpath
import re
from pathlib import Path
from typing import Any

from crytic_compile import CryticCompile
from crytic_compile.compilation_unit import CompilationUnit
from crytic_compile.compiler.compiler import CompilerVersion
from crytic_compile.platform import solc_standard_json as _standard_json
from crytic_compile.platform.solc_standard_json import SolcStandardJson
from slither.core.declarations import contract as _slither_contract
from slither.core.declarations import function_top_level as _slither_function_top_level
from slither.core.expressions import literal as _slither_literal
from slither.core.solidity_types import ElementaryType
from slither.core.solidity_types import array_type as _slither_array_type
from slither.core.solidity_types.elementary_type import Fixed, Int, Ufixed, Uint
from slither.exceptions import SlitherException
from slither.slither import Slither
from slither.slithir import convert as _slither_convert
from slither.slithir.operations import Assignment, HighLevelCall
from slither.slithir.variables import TupleVariable
from slither.solc_parsing import slither_compilation_unit_solc as _slither_compilation_unit_solc
from slither.visitors.expression.constants_folding import ConstantFolding as _slither_constant_folding
from slither.visitors.slithir import expression_to_slithir as _slither_expression

from ._builder import build_graph as _build_graph
from ._graph import DOT_REPRESENTATIONS, _canonical_path, to_dot
from .errors import classify_compile_error
from .remap import solc_remappings
from .solc import SolcUnavailable, installed_solc_versions, pragma_conflict, solc_candidates, solidity_sources, split_sections

__all__ = ["DOT_REPRESENTATIONS", "ExtractError", "extract", "to_dot"]

_SOURCE_ERRORS = frozenset({"constructor_lparen", "pragma_mismatch", "parser", "undeclared"})


class ExtractError(RuntimeError):
    """Raised when every solc candidate in the retry ladder fails."""

    def __init__(self, message: str, attempts: list[tuple[str, str, str]]) -> None:
        super().__init__(message)
        self.attempts = attempts



def _solidity_tokens(source: str) -> list[tuple[str, str]]:
    """Tokenize enough Solidity to read named import aliases without regex."""
    tokens: list[tuple[str, str]] = []
    index = 0
    while index < len(source):
        character = source[index]
        if character.isspace():
            index += 1
            continue
        if source.startswith("//", index):
            newline = source.find("\n", index + 2)
            index = len(source) if newline < 0 else newline + 1
            continue
        if source.startswith("/*", index):
            closing = source.find("*/", index + 2)
            index = len(source) if closing < 0 else closing + 2
            continue
        if character in {"'", '"'}:
            quote = character
            end = index + 1
            while end < len(source):
                if source[end] == "\\":
                    end += 2
                    continue
                end += 1
                if source[end - 1] == quote:
                    break
            tokens.append(("string", source[index + 1 : end - 1] if source[end - 1 : end] == quote else source[index + 1 : end]))
            index = end
            continue
        if character.isalpha() or character in "_$":
            end = index + 1
            while end < len(source) and (source[end].isalnum() or source[end] in "_$"):
                end += 1
            tokens.append(("identifier", source[index:end]))
            index = end
            continue
        tokens.append((character, character))
        index += 1
    return tokens


def _solidity_import_aliases(source: str) -> list[tuple[str, list[tuple[str, str]]]]:
    """Return import paths and ``(foreign, local)`` named-import pairs."""
    tokens = _solidity_tokens(source)
    imports: list[tuple[str, list[tuple[str, str]]]] = []
    index = 0
    while index < len(tokens):
        if tokens[index] != ("identifier", "import"):
            index += 1
            continue
        cursor = index + 1
        aliases: list[tuple[str, str]] = []
        if cursor < len(tokens) and tokens[cursor] == ("{", "{"):
            cursor += 1
            while cursor < len(tokens) and tokens[cursor] != ("}", "}"):
                if tokens[cursor][0] != "identifier":
                    cursor += 1
                    continue
                foreign = tokens[cursor][1]
                local = foreign
                cursor += 1
                if cursor < len(tokens) and tokens[cursor] == ("identifier", "as"):
                    cursor += 1
                    if cursor >= len(tokens) or tokens[cursor][0] != "identifier":
                        break
                    local = tokens[cursor][1]
                    cursor += 1
                aliases.append((foreign, local))
                if cursor < len(tokens) and tokens[cursor] == (",", ","):
                    cursor += 1
            if cursor < len(tokens) and tokens[cursor] == ("}", "}"):
                cursor += 1
        while cursor < len(tokens) and tokens[cursor][0] != "string" and tokens[cursor] not in {
            ("identifier", "from"),
            (";", ";"),
        }:
            cursor += 1
        if cursor < len(tokens) and tokens[cursor] == ("identifier", "from"):
            cursor += 1
        if cursor < len(tokens) and tokens[cursor][0] == "string":
            imports.append((tokens[cursor][1], aliases))
            index = cursor
        else:
            index += 1
    return imports


def _recover_import_alias(local_name: str, import_directive: Any, scope: Any) -> str:
    """Recover a solc 0.5.x numeric alias from the original import statement."""
    source_path = Path(scope.filename.absolute)
    try:
        source = source_path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        raise SlitherException(f"Cannot recover import alias {local_name!r}: cannot read {source_path}: {error}") from error
    imported = posixpath.normpath(str(getattr(import_directive, "_filename", "")).replace("\\", "/"))
    used = posixpath.normpath(str(scope.filename.used).replace("\\", "/"))
    candidates: list[tuple[int, str]] = []
    for raw_path, aliases in _solidity_import_aliases(source):
        raw = posixpath.normpath(raw_path.replace("\\", "/"))
        resolved = posixpath.normpath(posixpath.join(posixpath.dirname(used), raw))
        score = 2 if raw == imported or resolved == imported else 0
        for foreign, local in aliases:
            if local == local_name:
                candidates.append((score, foreign))
    if not candidates:
        raise SlitherException(f"Cannot recover import alias {local_name!r} in {source_path}")
    best_score = max(score for score, _ in candidates)
    names = {name for score, name in candidates if score == best_score}
    if len(names) != 1:
        raise SlitherException(f"Ambiguous import alias {local_name!r} in {source_path}: {sorted(names)}")
    return next(iter(names))


_slither_import_aliases = _slither_compilation_unit_solc._handle_import_aliases


def _handle_import_aliases_with_recovery(symbol_aliases: list[dict[str, Any]], import_directive: Any, scope: Any) -> None:
    recovered: list[dict[str, Any]] = []
    for alias in symbol_aliases:
        foreign = alias.get("foreign")
        local_name = alias.get("local")
        # Slither treats a missing local name as an ordinary, non-renamed
        # import. There is no source alias to recover in that case.
        if isinstance(foreign, int) and not isinstance(foreign, bool) and isinstance(local_name, str) and local_name:
            foreign = {"name": _recover_import_alias(alias["local"], import_directive, scope)}
        recovered.append({**alias, "foreign": foreign})
    _slither_import_aliases(recovered, import_directive, scope)


# Spider derives data flow from its own CFG reaching definitions and never reads
# Slither's data-dependency contexts. Their transitive closure is superlinear in
# function size and dominates extraction time on large contracts, so skip it.
_slither_compilation_unit_solc.compute_dependency = lambda compilation_unit: None

# The same holds for SlithIR SSA: Spider reads only `node.irs`, never `irs_ssa`,
# phi nodes, or SSA read/write sets, so skip SSA construction and its fix-ups.
for _ssa_pass in ("convert_expression_to_slithir_ssa", "fix_phi", "update_read_write_using_ssa"):
    setattr(_slither_contract.Contract, _ssa_pass, lambda contract: None)
_slither_function_top_level.FunctionTopLevel.generate_slithir_ssa = lambda function, all_ssa_state_variables_instances: None

# Slither 0.11.5 renders every literal by concatenating ~5000 type names into a
# fresh list and scanning it. An ElementaryType never equals those strings, so
# the scan is always false for it; keep the exact result without the scan.
_NUMERIC_TYPE_NAMES = frozenset(Int + Uint + Fixed + Ufixed + ["address"])
_literal_str = _slither_literal.Literal.__str__


def _fast_literal_str(literal: Any) -> str:
    literal_type = literal.type
    if literal.subdenomination or not isinstance(literal_type, (ElementaryType, str)):
        return _literal_str(literal)
    if isinstance(literal_type, str) and literal_type in _NUMERIC_TYPE_NAMES:
        return str(_slither_literal.convert_string_to_int(literal.value))
    return str(literal.value)


_slither_literal.Literal.__str__ = _fast_literal_str

# solc 0.4.0-0.4.12 omit `src` on SourceUnit, so Slither guesses the file index
# from how many sources it has loaded. Up to 0.4.10 child `src` fields count files
# from 1, so that guess matches no file and every node loses its source anchor.
# Read the index the compiler actually used from the unit's children instead.
_parse_source_unit = _slither_compilation_unit_solc.SlitherCompilationUnitSolc._parse_source_unit


def _parse_source_unit_with_child_index(parser: Any, data: dict[str, Any], filename: str) -> None:
    if "src" not in data:
        indices = {match.group(1) for child in data.get("children") or data.get("nodes") or [] if (match := _SRC_FILE_INDEX.match(str(child.get("src", ""))))}
        if len(indices) == 1:
            data = {**data, "src": f"0:0:{indices.pop()}"}
    _parse_source_unit(parser, data, filename)


_SRC_FILE_INDEX = re.compile(r"\d+:\d+:(\d+)$")
_slither_compilation_unit_solc.SlitherCompilationUnitSolc._parse_source_unit = _parse_source_unit_with_child_index

# solc 0.5.12 emits numeric ``symbolAliases`` references. Slither rejects them
# even though the original import statement contains the exact source name.
_slither_compilation_unit_solc._handle_import_aliases = _handle_import_aliases_with_recovery

# Slither 0.11.5 formats some legacy fixed-array literals as ``0x...`` but
# parses that text with ``int(text)`` while computing storage size. Decode only
# that representation and leave all other literal semantics to Slither.
_array_storage_size = _slither_array_type.ArrayType.storage_size.fget


def _array_storage_size_with_hex_literals(array_type: Any) -> tuple[int, bool]:
    length_value = getattr(array_type, "_length_value", None)
    raw_value = getattr(length_value, "value", None)
    if isinstance(raw_value, str) and raw_value.lower().startswith("0x"):
        element_size, _ = array_type.type.storage_size
        return element_size * int(raw_value, 16), True
    assert _array_storage_size is not None
    return _array_storage_size(array_type)


_slither_array_type.ArrayType.storage_size = property(_array_storage_size_with_hex_literals)

# Slither 0.11.5 leaves single-return types wrapped in a list: a high-level call
# destination (which it then uses as a dict key) and the result of an address
# `balance`/`code`/`codehash` read. The list's repr embeds object addresses, so
# operation names changed on every run. Unwrap both around its type propagation;
# remove this shim when upstream fixes the conversion.
_propagate_types = _slither_convert.propagate_types


def _unwrap_single_type(variable: Any) -> None:
    variable_type = getattr(variable, "type", None)
    if isinstance(variable_type, list) and len(variable_type) == 1:
        variable.set_type(variable_type[0])


def _propagate_single_type(ir: Any, node: Any) -> Any:
    if isinstance(ir, HighLevelCall):
        _unwrap_single_type(getattr(ir, "destination", None))
    result = _propagate_types(ir, node)
    for operation in (ir, result):
        _unwrap_single_type(getattr(operation, "lvalue", None))
    return result


_slither_convert.propagate_types = _propagate_single_type


# Slither 0.11.5 assumes every tuple-shaped assignment has a tuple RHS. Solidity
# 0.4 also permits `(bool ok,) = address.call(...)`, whose RHS is a single bool.
_post_assignment = _slither_expression.ExpressionToSlithIR._post_assignement_operation


def _assign_single_tuple_call(visitor: Any, expression: Any) -> None:
    left = expression.expression_left.context.get(_slither_expression.key)
    right = expression.expression_right.context.get(_slither_expression.key)
    targets = [target for target in left if target is not None] if isinstance(left, list) else []
    if len(targets) == 1 and right is not None and not isinstance(right, (list, TupleVariable)):
        _slither_expression.get(expression.expression_left)
        _slither_expression.get(expression.expression_right)
        operation = Assignment(targets[0], right, targets[0].type)
        operation.set_expression(expression)
        visitor._result.append(operation)
        _slither_expression.set_val(expression, None)
        return
    _post_assignment(visitor, expression)


_slither_expression.ExpressionToSlithIR._post_assignement_operation = _assign_single_tuple_call


# Slither does not rewrite ternaries in its synthetic state-initializer
# function.  Collapse only conditions proven constant by Slither itself; a
# runtime-dependent ternary keeps the upstream SlithIR error instead of being
# approximated.
_visit_conditional = _slither_expression.ExpressionToSlithIR._visit_conditional_expression
_post_conditional = _slither_expression.ExpressionToSlithIR._post_conditional_expression


def _visit_constant_conditional(visitor: Any, expression: Any) -> None:
    condition_expression = expression.if_expression
    constant_variable = getattr(condition_expression, "value", None)
    constant_initializer = getattr(constant_variable, "expression", None)
    if (
        getattr(constant_variable, "is_constant", False)
        and getattr(getattr(constant_initializer, "type", None), "__str__", lambda: "")() == "bool"
    ):
        literal = getattr(constant_initializer, "converted_value", None)
        if isinstance(literal, str) and literal.lower() in {"true", "false"}:
            condition = literal.lower() == "true"
        else:
            condition = None
    else:
        condition = None
    if condition is None:
        try:
            folded = _slither_constant_folding(condition_expression, "bool").result()
        except Exception:
            _visit_conditional(visitor, expression)
            return
        value = folded.value
        if isinstance(value, bool):
            condition = value
        elif isinstance(value, str) and value.lower() in {"true", "false"}:
            condition = value.lower() == "true"
        else:
            _visit_conditional(visitor, expression)
            return
    selected = expression.then_expression if condition else expression.else_expression
    visitor._visit_expression(selected)
    _slither_expression.set_val(expression, _slither_expression.get(selected))


def _post_constant_conditional(visitor: Any, expression: Any) -> None:
    if _slither_expression.key in expression.context:
        return
    _post_conditional(visitor, expression)


_slither_expression.ExpressionToSlithIR._visit_conditional_expression = _visit_constant_conditional
_slither_expression.ExpressionToSlithIR._post_conditional_expression = _post_constant_conditional


class _SelectedSolcStandardJson(SolcStandardJson):
    """Standard JSON compilation that runs the given `solc` binary.

    Upstream `SolcStandardJson.compile` reads the version from `solc` but then
    runs the bare name `solc` from PATH. Run the selected binary instead and keep
    the recorded compiler name unchanged.
    """

    def compile(self, crytic_compile: CryticCompile, **kwargs: Any) -> None:
        solc = kwargs.get("solc", "solc")
        working_dir = kwargs.get("solc_working_dir")
        unit = CompilationUnit(crytic_compile, "standard_json")
        settings = self.to_dict().get("settings", {}).get("optimizer", {})
        unit.compiler_version = CompilerVersion(
            compiler="solc",
            version=_standard_json.get_version(solc, kwargs.get("solc_env")),
            optimized=_standard_json.is_optimized(kwargs.get("solc_args", "")) or settings.get("enabled", False),
            optimize_runs=settings.get("runs", None),
        )
        _standard_json.add_optimization(self._json, unit.compiler_version.optimized, unit.compiler_version.optimize_runs)
        executable = CompilerVersion(compiler=solc, version=unit.compiler_version.version, optimized=unit.compiler_version.optimized)
        output = _standard_json.run_solc_standard_json(self.to_dict(), executable, solc_disable_warnings=kwargs.get("solc_disable_warnings", False), working_dir=working_dir)
        _standard_json.parse_standard_json_output(output, unit, solc_working_dir=working_dir)


def _project_compilation(
    project: Path,
    source_files: list[Path],
    solc: Path,
    solc_args: str,
    solc_remaps: list[str] | None,
    contents: dict[Path, str],
) -> Slither:
    sources = {
        source.relative_to(project).as_posix(): {
            "content": contents[source] if source in contents else source.read_text(encoding="utf-8", errors="replace")
        }
        for source in source_files
    }
    remappings: list[str] = []
    for remapping in solc_remaps or []:
        prefix, separator, target = remapping.rpartition("=")
        if not separator:
            remappings.append(remapping)
            continue
        target_path = Path(target)
        if not target_path.is_absolute():
            target_path = project / target_path
        if not target_path.is_dir():
            remappings.append(remapping)
            continue
        target_path = target_path.resolve()
        try:
            normalized_target = target_path.relative_to(project).as_posix().rstrip("/") + "/"
        except ValueError:
            normalized_target = target_path.as_posix().rstrip("/") + "/"
        remappings.append(f"{prefix}={normalized_target}")
        for dependency in solidity_sources(target_path):
            key = normalized_target + dependency.relative_to(target_path).as_posix()
            content = dependency.read_text(encoding="utf-8")
            previous = sources.get(key)
            if previous is not None and previous["content"] != content:
                raise ValueError(f"remapping source resolves to conflicting contents: {key}")
            sources[key] = {"content": content}

    standard_json = _SelectedSolcStandardJson({"language": "Solidity", "sources": sources, "settings": {"remappings": remappings}})
    if "--optimize" in solc_args:
        standard_json.to_dict()["settings"]["optimizer"] = {"enabled": True}
    if "--via-ir" in solc_args:
        standard_json.to_dict()["settings"]["viaIR"] = True
    compilation = CryticCompile(standard_json, solc=str(solc), solc_args=solc_args, solc_working_dir=str(project))
    return Slither(compilation)


def _section_compilation(path: Path, segment: str, solc: Path, solc_args: str, solc_remaps: list[str] | None) -> Slither:
    """Compile a first-section copy under the original absolute source-unit name.

    Standard JSON content keeps the source unit at its real path, so relative
    imports, byte offsets, and graph file paths match the unmodified file.
    """
    remappings = []
    for remapping in solc_remaps or []:
        prefix, separator, target = remapping.rpartition("=")
        if separator and not Path(target).is_absolute():
            # Command-line remapping targets are relative to the process directory.
            remapping = f"{prefix}={(Path.cwd() / target).as_posix()}{'/' if target.endswith('/') else ''}"
        remappings.append(remapping)
    standard_json = SolcStandardJson({"language": "Solidity", "sources": {path.as_posix(): {"content": segment}}, "settings": {"remappings": remappings}})
    if "--optimize" in solc_args:
        standard_json.to_dict()["settings"]["optimizer"] = {"enabled": True}
    if "--via-ir" in solc_args:
        standard_json.to_dict()["settings"]["viaIR"] = True
    return Slither(CryticCompile(standard_json, solc=str(solc), solc_args=solc_args, solc_working_dir=path.anchor))


def _max_tries() -> int:
    try:
        return max(1, int(os.environ.get("SPIDER_MAX_SOLC_TRIES", "8")))
    except ValueError:
        return 8


def _solc_attempts(version: str) -> list[str]:
    attempts = ["", "--optimize"]
    if tuple(map(int, version.split("."))) >= (0, 8, 13):
        attempts.append("--via-ir --optimize")
    return attempts


def extract(
    path: str | Path,
    solc_remaps: list[str] | None = None,
    solc_version: str | None = None,
    *,
    first_section: bool = False,
    max_solc_tries: int | None = None,
    auto_install_solc: bool = False,
    auto_remap: bool = False,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Return one CPG for a Solidity entry file or plain project directory.

    A source whose pragmas no installed compiler satisfies together fails,
    unless `first_section` compiles only its first pragma section and records
    the rest in `graph["omitted_sections"]`. `max_solc_tries` caps distinct
    compiler versions (default: `SPIDER_MAX_SOLC_TRIES`, else 8). `auto_install_solc`
    installs, through solc-select, the newest release that satisfies the pragmas
    (or the requested `solc_version`) when none is installed. With `timeout`
    (seconds), extraction runs in a child process that is killed, together with
    its `solc`, when the limit expires; `ExtractError` is raised. `auto_remap`
    adds remappings from project remapping files and from unambiguous local
    matches for unresolved imports; explicit `solc_remaps` win.
    """
    if max_solc_tries is not None and max_solc_tries < 1:
        raise ValueError("max_solc_tries must be positive")
    max_tries = max_solc_tries or _max_tries()
    if timeout is not None:
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        from .batch import extract_with_timeout

        options = {"solc_version": solc_version, "first_section": first_section, "max_solc_tries": max_solc_tries, "auto_install_solc": auto_install_solc, "auto_remap": auto_remap}
        return extract_with_timeout(path, solc_remaps, options, timeout)
    path = Path(path).resolve()
    project_input = path.is_dir()
    source_files = solidity_sources(path)
    try:
        # Before splitting sections: an auto-installed compiler changes the installed set.
        candidates = solc_candidates(path, solc_version, auto_install=auto_install_solc)
    except SolcUnavailable as error:
        raise ExtractError(str(error), []) from error
    sources = {str(source): source.read_bytes() for source in source_files}
    truncated: dict[Path, str] = {}
    omitted: list[dict[str, Any]] = []
    installed = installed_solc_versions()
    for source in source_files:
        text = sources[str(source)].decode("utf-8", errors="replace")
        segment, dropped = split_sections(text, installed)
        if not dropped:
            continue
        if not first_section:
            raise ExtractError(pragma_conflict(source, text, installed), [])
        truncated[source] = segment
        file = _canonical_path(source)
        omitted += [{"file": file, "line_start": start, "line_end": end, "pragma": pragma} for start, end, pragma in dropped]
    compiled_text = {source: truncated[source] if source in truncated else sources[str(source)].decode("utf-8", errors="replace") for source in source_files}
    try:
        solc_remaps, remap_metadata = solc_remappings(path, project_input, compiled_text, solc_remaps, auto_remap)
    except ValueError as error:  # AmbiguousImportError or an unreadable foundry.toml
        raise ExtractError(f"{error}\n[spider] tried: ", []) from error
    attempt_log: list[tuple[str, str, str]] = []
    first_error: BaseException | None = None
    if path.drive:
        # solc 0.8.11 on Windows drops the drive prefix from absolute source-unit
        # names. Compile a drive-relative target from the drive root instead.
        target, options = path.relative_to(path.anchor).as_posix(), {"solc_working_dir": path.anchor}
    else:
        target, options = str(path), {}
    for selected_solc, solc in candidates[:max_tries]:
        for solc_args in _solc_attempts(selected_solc):
            try:
                if project_input:
                    compiled = _project_compilation(path, source_files, solc, solc_args, solc_remaps, truncated)
                elif truncated:
                    compiled = _section_compilation(path, truncated[path], solc, solc_args, solc_remaps)
                else:
                    compiled = Slither(target, solc_remaps=solc_remaps, solc=str(solc), solc_args=solc_args, **options)
                if not compiled.contracts:
                    raise RuntimeError("No contracts were found")
                graph = _build_graph(compiled, path, sources, source_files, selected_solc, solc_args, project_input)
                graph["graph"]["omitted_sections"] = omitted
                graph["graph"]["solc_remappings"] = remap_metadata
                return graph
            except (Exception, SystemExit) as error:
                first_error = first_error or error
                error_class = classify_compile_error(str(error))
                attempt_log.append((selected_solc, solc_args, error_class))
                if error_class == "missing_import" or error_class in _SOURCE_ERRORS:
                    # Optimizer/IR flags only help code generation failures.
                    break
        if attempt_log and attempt_log[-1][2] == "missing_import":
            break
    # The first candidate is the most pragma-compatible compiler, so its
    # diagnostic is the real cause; later attempts mostly report mismatches.
    tried = "; ".join(f"{version}/{args}/{cls}" for version, args, cls in attempt_log)
    message = f"{first_error or 'No solc candidate was attempted'}\n[spider] tried: {tried}"
    if len(candidates) > max_tries and not (attempt_log and attempt_log[-1][2] == "missing_import"):
        message += f"\n[spider] stopped after {max_tries} of {len(candidates)} candidate compilers; raise --max-solc-tries to try more"
    raise ExtractError(message, attempt_log) from first_error
