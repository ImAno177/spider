# Repository instructions

These instructions apply to the entire Spider repository.

## Source of truth

| Path | Responsibility |
| --- | --- |
| `spider/extract.py` | Public extraction API, Slither shims, retry ladder, and project compilation. |
| `spider/_builder.py` | Build CPG semantics from a compiled Slither unit. |
| `spider/_graph.py` | Graph primitives, format identifier, metadata, canonicalization, and DOT rendering. |
| `spider/remap.py` | Record explicit remappings and discover opt-in local ones. |
| `spider/solc.py` | Scan pragmas and order compatible installed Solidity compilers. |
| `spider/errors.py` | Classify compiler failures. |
| `spider/functions.py` | Function-level samples in the CGP-Tuning/Joern node-link layout. |
| `spider/__main__.py` | `spider` extraction and multi-view export CLI. |
| `spider/batch.py` | Isolated, parallel corpus extraction. |
| `tests/test_cpg.py` | Graph content and structural regression gate. |
| `docs/SCHEMA.md` | Public graph contract. |

Executable code overrides prose only after the schema documentation and tests
are updated.

## Required checks

```bash
python -m pytest -q
python -m ruff check .
python -m compileall -q spider tests
python -c "from pathlib import Path; n = lambda g: sum(len(p.read_text().splitlines()) for p in Path().glob(g)); t, m = n('tests/*.py'), n('spider/*.py'); print(f'tests {t} / spider {m} lines'); assert 10 * t <= m, 'tests exceed 10% of spider/'"
python -m pip wheel . --no-deps --wheel-dir out/wheels
```

Run a representative `spider-batch` corpus gate when changing compiler
handling, graph semantics, imports, or interprocedural behavior.

## Graph invariants

- Preserve deterministic, contiguous canonical node order and IDs.
- Keep `graph.node_types` and `graph.edge_types` equal to labels present.
- Resolve declarations and calls by canonical source identity, not Python object
  identity alone.
- Keep temporary producers function-scoped and declared-variable flow based on
  CFG reaching definitions.
- Preserve ordered SlithIR evaluation, including empty CFG blocks.
- Pair each source-resolved `XCFG_CALL` with `XCFG_RETURN` to the exact
  evaluation continuation.
- Bind arguments and returns only by matching source-resolved positions.
- Keep index base/key and member base/field relations exact and unique.
- Keep state summaries coherent with direct and transitive source-resolved
  dependencies.
- Never encode a guessed callback, proxy implementation, runtime address, or
  dynamic target as a fact.

## Code rules

- Target Python 3.10 or newer.
- Prefer standard-library data structures and indexed lookups on hot paths.
- Fix semantic bugs at shared extraction points.
- Sort unordered Slither collections whenever they can affect output.
- Preserve source spans and Solidity-specific labels.
- Keep CLI failures visible and non-zero.
- Do not add frameworks, services, or abstractions without a demonstrated
  second consumer.

## Test rules

- Keep `tests/*.py` at or below 10% of the lines in `spider/*.py`; CI enforces
  it. Every test runs in CI; delete any test or script CI does not run.
- Add the smallest fixture that reproduces a semantic bug, and prefer an entry
  in `EXPECTED` in `tests/test_cpg.py` over a new test function.
- Assert graph content directly; every extracted fixture passes `checked()` in
  `tests/test_cpg.py`.
- Prove performance changes with byte-identical graphs before and after.
- Use Solidity 0.4.25 for existing fixtures unless a behavior requires another
  compiler.
- Never weaken source-anchor, CFG, call, modifier, or compiler assertions to
  make a test pass.

## Repository hygiene

- Do not commit `out/`, build products, wheels, caches, virtual environments,
  corpus graphs, or generated review artifacts.
- Keep `README.md` and `docs/` aligned with public behavior.
- Do not select or change the project license without owner approval.
