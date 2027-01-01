# Architecture

Spider has four stages: compiler selection, project construction, graph
extraction, and canonicalization.

```text
Solidity source file or project directory
  -> pragma parsing and compiler candidate order
  -> solc and Slither project construction (retry ladder)
  -> declarations, source anchors, CFG blocks, and SlithIR operations
  -> control flow, data flow, modifiers, calls, returns, and state effects
  -> canonical node IDs and edge order
  -> NetworkX node-link JSON, optional DOT views, and function-level samples
```

## Modules

| Module | Responsibility |
| --- | --- |
| `spider/solc.py` | Scan pragmas outside comments and strings, discover project sources, and order installed compiler candidates. |
| `spider/errors.py` | Classify compiler failures for retry decisions and batch manifests. |
| `spider/extract.py` | Apply Slither compatibility and performance shims, run the retry ladder, and expose `extract`. |
| `spider/_builder.py` | Construct declarations, control/data flow, calls, returns, modifiers, and state-effect relations. |
| `spider/_graph.py` | Store graph elements, attach source metadata, canonicalize output, and render DOT views. |
| `spider/functions.py` | Split a CPG into function-level samples in the CGP-Tuning/Joern node-link layout. |
| `spider/__main__.py` | Extract one input, write JSON, and process repeated DOT exports. |
| `spider/batch.py` | Run corpus extractions on reusable, killable worker processes, append and resume JSONL provenance, write aggregate results, and run time-limited `extract` calls. |

## Compiler selection

Spider reads every `pragma solidity` in the compiled sources (comments and
string literals are blanked first, though a quoted pragma such as
`pragma solidity "0.5.1";` keeps its version) and orders installed
`solc-select` releases that satisfy all of them. For pre-1.0 Solidity it tries
the newest patch of each compatible minor family, earliest family first, then
the oldest compatible patch of each family (often the release a caret pragma
names), then the remaining releases, so a capped ladder spans the whole range.
A source that uses `constructor(` applies the same order to 0.4.22+ first. A source without any pragma tries the
newest patch of every minor family, oldest family first, before the remaining
releases, so the capped ladder covers each family once.

A flattened file repeats compatible pragmas and compiles whole. A file that
concatenates units whose pragmas no installed release satisfies together, and
whose first unit declares a contract, library, or interface, fails with
`ExtractError` listing every pragma with its line and whether the pragmas
conflict or only lack an installed compiler. With `first_section=True`
(`--first-section`) Spider compiles the text before the second pragma instead
and records each dropped section in `graph["omitted_sections"]`. The prefix is
passed as Standard JSON content under the file's real absolute source-unit name,
compiled from the filesystem root, so relative imports, byte offsets, and node
paths match the original file and nothing is written next to the source.
With `all_sections=True` (`--all-sections`, single files only) each section is
compiled the same way, with every byte outside it replaced by a space (newlines
kept), against the candidates of its own pragma. The section graphs that
compile are merged by `_merge_graphs` and canonicalized once more, so node IDs
stay contiguous; `sections` records each section's compiler or error class,
and failed sections also enter `omitted_sections`. Strict-mode rejection of
any section still fails the whole input, and extraction fails when no section
compiles.

solc rejects any source whose pragma it does not satisfy. When no installed
release satisfies every pragma, `diagnose_pragmas` decides before compiling.
It checks the pragmas against `solc-select`'s release list, fetched once per
process and only on this path. If some release satisfies them all,
`SolcUnavailable` reports the constraint, the installed versions, and the
newest matching release's `solc-select install` command (`pragma_mismatch`).
`auto_install_solc=True` / `--auto-install-solc` installs that release under a
per-version file lock instead. If a pragma matches no release, extraction fails
as `impossible_pragma`. Offline, a range that any version satisfies is reported
as a missing compiler with no install command. Substituting an incompatible
compiler would only reproduce solc's version error. The fallback ladder
(per-pragma matches, the pinned minor family, then a fixed list) remains for
pragmas that conflict with each other and for syntax the scanner does not
parse, where solc is the only authority. `spider-batch --preflight` applies
the same classification to each corpus file without compiling. Each compiler is tried
plain, then with `--optimize`, then with `--via-ir --optimize` from 0.8.13.
Only error diagnostics pick a failure class, the first classifiable error
first; warnings and source excerpts are ignored, and `parser` requires a
`ParserError`, `SyntaxError`, or a solc 0.4 parse message (`Error: Expected ...`
or `... expected.`).
A `TypeError`, or solc 0.4's untyped `Error:`, is `type_error` when no error
picks another class.
Optimizer flags only fix code generation failures, so a parser, declaration,
type, constructor, or pragma error moves straight to the next compiler, and a
`missing_import` stops the ladder. Distinct versions are capped by
`max_solc_tries` (`--max-solc-tries`), else `SPIDER_MAX_SOLC_TRIES`, else 8.
Total failure raises `ExtractError` with the most compatible compiler's
diagnostic and the full attempt log, and says when the cap left candidate
compilers untried.

## Slither shims

`spider/extract.py` patches Slither 0.11.5 at import time. Each shim is
narrow, documented in place, and removable once upstream fixes the issue:

- Recover solc 0.5.x numeric import aliases from the original import tokens.
- Decode `0x...` fixed-array lengths when computing storage size.
- Unwrap single-element return types and single-value tuple assignments.
- Fold state-initializer ternaries that Slither's constant folder proves.
- Skip Slither's data-dependency pass. Spider computes its own reaching
  definitions and never reads those contexts, whose transitive closure is
  superlinear and dominated large-contract extraction (a 150-function contract
  went from about 180 s to about 3 s with byte-identical output).
- Skip SlithIR SSA construction (`convert_expression_to_slithir_ssa`, top-level
  `generate_slithir_ssa`, `fix_phi`, `update_read_write_using_ssa`). Spider reads
  only `node.irs`; output is byte-identical without it.
- Render literals without rebuilding a 5000-entry type-name list per call.
- Recover the source-unit index for solc 0.4.0-0.4.12, which omits `src` on
  `SourceUnit`; without it every node of those compilers lost its source anchor.
- Type untyped number literals (array lengths before solc 0.5.5) as `uint256`,
  so constant arithmetic such as `uint[20+1]` folds to `uint256[21]` instead of
  raising an empty `NotConstant`; an array length that still does not fold
  names its expression and source.
- Bind the result of a pre-0.6 `array.push(value)` to the new length when the
  same expression reads it, so `eggs.push(x).sub(1)` resolves its using-for
  call instead of losing the function's SlithIR.
- Leave a pre-0.5 constant whose initializer calls a function, such as
  `10 ** uint256(decimals())`, for the regular state-variable pass. Slither's
  early constant pass runs before functions are registered, logged
  `Variable not found`, and never parsed the initializer again.

Slither can also log an error and continue, for example when a function's
SlithIR cannot be generated. Each attempt captures `ERROR` records from its own
thread and the functions whose IR generation failed; the graph reports them in
`slither_errors` and `incomplete_functions`, and strict mode rejects the input
with class `incomplete`. An attempt that fails with an empty exception message
is reported with its exception type and raising location.

## Project construction

For a file input, Slither compiles that entry source and resolves its imports.
For a directory input, Spider recursively discovers `.sol` files and submits
their original contents to one Solidity Standard JSON compilation. The selected
compiler must satisfy every discovered non-empty pragma. Remapping targets are
added to the same input when they resolve to local directories. Upstream
`SolcStandardJson` runs the bare name `solc` from `PATH`, so Spider's subclass
runs the selected `solc-select` binary and records the compiler name unchanged.

Directory extraction does not flatten source text. Flattening runs after a
project has already compiled and rewrites declarations into generated source
units, which would replace the original file identities and byte anchors. A
Standard JSON compilation provides one cross-contract Slither unit while
preserving the original source paths.

Version-control directories, build outputs, caches, virtual environments,
`node_modules`, and generated artifact directories are excluded from initial
directory discovery. Dependencies under those paths can be supplied through
`--solc-remap`, or discovered with the opt-in `--auto-remap`.

`spider/remap.py` assembles the remappings before the compiler ladder runs.
Without `auto_remap` it passes explicit remappings through unchanged and only
records them. With it, it reads remapping files inside the bounded project
scope, then walks imports breadth-first from the compiled sources and resolves
each unresolved non-relative import against fixed local layouts. A prefix is
remapped only when exactly one file matches; otherwise extraction stops before
compiling, so a guessed dependency never enters the graph.

Spider creates one source manifest entry for every input or resolved source
unit and records raw-byte SHA-256, byte length, encoding, and canonical path.
Directory inputs always have `project` scope. File inputs have `project` scope
when compilation resolves more than one source unit and `file` otherwise.

Declarations are registered before function bodies. This lets references from
imports and inheritance resolve through canonical source identity rather than
the order in which Slither returns objects.

## Intraprocedural extraction

Each Slither CFG block owns its ordered SlithIR operation nodes. `EVAL_ORDER`
preserves operation order within a block and forwards through empty CFG blocks.
Dominance, post-dominance, control dependence, reads, writes, and reaching
definitions are derived after the base CFG is present.

Temporary and reference producers remain function-scoped. Local and state
variable consumers use definitions that reach the consumer's CFG position.
Index and member accesses keep explicit base/key and base/field provenance.

## Interprocedural extraction

Calls receive semantic interprocedural relations only when their source target
is resolved. Spider binds argument positions to parameters, formal return
positions to callers, and callee entry/exit points to callsite continuations.

Direct state effects are collected from functions and modifiers. Transitive
effects are then computed to a deterministic fixpoint over resolved call and
modifier dependencies. Unresolved calls keep their typed call relations but do
not receive an inferred source implementation.

## Canonicalization

Before serialization, attributed neighborhood refinement assigns node order
and IDs independently of Slither collection order. Edges are sorted by their
complete serialized payload. Host-specific absolute paths are excluded from
the canonical node-order key; `file_id` and source anchors carry source
identity within the graph.

## Output

The output is one `spider-cpg/1.0` NetworkX node-link JSON document. Repeated
`--export` options write focused DOT views without recompiling the project.
The CLI exits non-zero and writes nothing when extraction fails.
