<p align="center">
  <img src="./logo.svg" alt="Spider Solidity CPG extractor" width="320">
</p>

<p align="center">
  <strong>Solidity code property graph extractor.</strong><br>
  Cross-contract control and data flow with deterministic JSON and DOT exports.
</p>

<p align="center">
  <a href="https://github.com/ImAno177/spider/actions/workflows/ci.yml"><img src="https://github.com/ImAno177/spider/actions/workflows/ci.yml/badge.svg" alt="CI status"></a>
  <a href="https://docs.python.org/3/"><img src="https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&amp;logoColor=white" alt="Python 3.10 or newer"></a>
  <a href="https://docs.soliditylang.org/"><img src="https://img.shields.io/badge/Solidity-multi--version-363636?logo=solidity&amp;logoColor=white" alt="Solidity multi-version analysis"></a>
  <a href="./docs/SCHEMA.md"><img src="https://img.shields.io/badge/CPG-spider--cpg%2F1.0-111111" alt="CPG schema spider-cpg/1.0"></a>
</p>

<p align="center">
  <a href="#quick-start">Quick start</a> ·
  <a href="#extracted-relations">Extracted relations</a> ·
  <a href="#usage">Usage</a> ·
  <a href="./docs/SCHEMA.md">Schema</a> ·
  <a href="./docs/ARCHITECTURE.md">Architecture</a>
</p>

Spider is a Solidity-native code property graph (CPG) extractor in the spirit
of Joern. It compiles a file or project with a compatible installed `solc`,
then uses Slither's AST, CFG, and SlithIR to build one typed graph that joins
syntax, control flow, data flow, and cross-contract calls. Output is
deterministic NetworkX node-link JSON plus optional DOT views.

## Quick start

Spider requires Python 3.10 or newer and a Solidity compiler managed by
`solc-select`. Graphviz is optional.

```bash
git clone https://github.com/ImAno177/spider.git
cd spider
python -m pip install .

solc-select install 0.8.20
spider path/to/dapp out/dapp.json --export calls=out/calls.dot
```

Install more compiler versions for projects with older pragmas, or pass
`--auto-install-solc` to let Spider install the newest release a pragma needs.
Spider calls the selected `solc-select` binary directly, so `solc` need not be
on `PATH`. It records the selected compiler and package versions in graph
metadata.

<details>
<summary>Install pinned runtime dependencies explicitly</summary>

```bash
python -m pip install \
  "crytic-compile==0.3.11" \
  "slither-analyzer==0.11.5" \
  "solc-select==1.2.0"
python -m pip install --no-deps .
```

</details>

## Extracted relations

```mermaid
flowchart LR
    A["Solidity file or project"] --> B["Compatible solc"]
    B --> C["Slither AST, CFG, and SlithIR"]
    C --> D["Typed CPG"]
    D --> F["NetworkX JSON"]
    D --> G["DOT views"]
```

| Area | Graph content |
| --- | --- |
| Declarations | Contracts, interfaces, libraries, functions, modifiers, parameters, returns, and variables |
| Program structure | AST containment, CFG, evaluation order, dominance, post-dominance, and control dependence |
| Data flow | Reads, writes, operands, references, state access, and reaching definitions |
| Storage access | Index base/key and member base/field provenance |
| Calls | Internal, external, low-level, delegate, Ether send, and Ether transfer operations |
| Interprocedural flow | Argument/parameter and return/caller bindings, cross-contract control flow, and state effects |
| Provenance | Compiler versions, source hashes, resolved files, and compiler-provided UTF-8 byte anchors |

Cross-contract edges require a compiler-resolved source target. Unresolved
dynamic calls remain call nodes without guessed callback, proxy, or
`delegatecall` targets.

## Usage

### Files and projects

A file input includes compiler-resolved imports. A directory input compiles its
discovered `.sol` files into one Slither unit, which allows relations to cross
source and contract boundaries.

```bash
# One source file and its imports
spider contracts/Vault.sol out/vault.json

# One project graph
spider path/to/dapp out/dapp.json

# Pin an installed compiler and add import remappings
spider path/to/dapp out/dapp.json \
  --solc-version 0.8.20 \
  --solc-remap '@openzeppelin/=node_modules/@openzeppelin/'
```

Directory extraction uses Solidity Standard JSON to preserve source paths and
byte anchors. Initial source discovery skips build output, version-control
metadata, virtual environments, generated artifacts, and `node_modules`.
Dependencies in skipped directories can still be included through remappings.
Spider does not flatten imports or invent remappings; pass `--solc-remap` when
a file imports a path that is not next to the entry source. A flattened file
with repeated compatible pragmas compiles whole. A concatenated dump whose
pragmas no installed compiler satisfies together fails with a list of every
pragma; pass `--first-section` to compile only the first pragma section, and
the dropped sections are listed in the graph's `omitted_sections`. Or pass
`--all-sections` (single files only) to compile every section with a compiler
for its own pragma and merge the section graphs into one; `sections` records
each section's compiler or error class, and sections that fail are also listed
in `omitted_sections`. Sections compile independently, so a section that uses
a contract from another section fails rather than gaining guessed edges.

`--auto-remap` (`extract(..., auto_remap=True)`, also on `spider-batch`) opts
into local remapping discovery within a bounded project scope: the input
directory (or the entry file's directory) and its ancestors up to the nearest
directory that holds `remappings.txt`, `foundry.toml`, `.git`, `lib/`, or
`node_modules/`. The walk never reaches the filesystem root or the home
directory; with no marker the scope is the input directory alone. Spider then:

1. reads `remappings.txt` and `[profile.default] remappings` from `foundry.toml`
   in that scope, with targets relative to the file that declares them;
2. searches each still-unresolved non-relative import in `node_modules/`,
   `lib/`, `lib/<name>/src/`, `contracts/`, and the directory itself, for every
   directory in scope, and remaps the package prefix (`name/` or `@scope/pkg/`)
   only when exactly one file matches. Several matches, or one prefix that
   would need two targets, fail with a `missing_import` error that lists them.

`--solc-remap` values always win: a discovered remapping under an explicit
prefix is dropped. Every graph records the remappings it compiled with in
`graph.solc_remappings`.

```bash
spider downloads/0xabc/Main.sol out/main.json --auto-remap
```

### DOT exports

Repeat `--export MODE=PATH` to write several views without recompiling:

```bash
spider contracts/Vault.sol out/vault.json \
  --export calls=out/vault-calls.dot \
  --export pdg=out/vault-pdg.dot

dot -Tpng out/vault-calls.dot -o out/vault-calls.png
```

Modes: `ast`, `cfg`, `cdg`, `ddg`, `pdg`, `calls`, and `cpg`.
`edge:LABEL=PATH` exports one relation, such as
`--export edge:XCFG_CALL=out/xcfg-call.dot`.

### Function-level samples for CGP-Tuning

`--functions PATH.jsonl` writes one intraprocedural CPG per function,
constructor, fallback, receive, modifier, and state initializer, in the layout that
[CGP-Tuning](https://github.com/ruijunfeng/CGP-tuning) reads from Joern:

```bash
spider contracts/Vault.sol out/vault.json --functions out/vault.functions.jsonl
spider-batch dataset/ out/corpus --functions
```

Each line holds `func` (the declaration's source), `graph` (node-link JSON
whose nodes carry exactly `id`, `label`, `CODE` and whose links carry exactly
`source`, `target`, `key`, `label`), and `kind`, `contract`, `function`,
`file`, `line_start`, `line_end` for joining your labels. Node ids are
`"0".."n-1"` with the declaration first, then canonical source order. The edge
list appears under both `links` and `edges`, so `node_link_graph` loads it on
every networkx release. `spider-batch --functions` concatenates every sample
into `functions.jsonl` (with its `source` path) and writes
`node_type_to_index.json` and `edge_type_to_index.json`, which replace the
Joern vocabularies in CGP-Tuning's `templates/`:

```python
sample = json.loads(line)
sample["target"] = label_for(sample["source"], sample["function"])
graph = from_networkx(nx.json_graph.node_link_graph(sample["graph"]))
graph.label = torch.tensor([node_type_to_index[t] for t in graph.label])
graph.edge_label = torch.tensor([edge_type_to_index[t] for t in graph.edge_label])
```

Set CGP-Tuning's `num_node_types` and `num_edge_types` to the lengths of those
vocabularies. Calls into other functions are cut at the sample boundary; use
the full graph for interprocedural context.

### Batch extraction

`spider-batch` runs `--workers` worker processes that each import Slither once
and extract files one at a time. A file that exceeds `--timeout` (default 300
seconds; `--timeout 0` disables the limit) or crashes its worker has that
worker's process group (its `solc` included) killed and a fresh worker started,
so one bad input never stops the corpus run. Workers are also recycled every
100 files.

```bash
spider-batch dataset/ out/corpus --timeout 30 --workers 8
spider-batch dataset/ out/corpus --timeout 30 --workers 8 --resume
```

Results are written to `graphs/`, `manifest.jsonl`, and `summary.json`.
Each manifest record is appended as its file finishes; when the run completes,
`manifest.jsonl` is rewritten sorted by source path, and `summary.json` (plus
`functions.jsonl` and the vocabularies with `--functions`) is written.
`--workers` defaults to the CPU count. Every record carries `source_sha256`
(the input bytes) and `settings_sha256`, the SHA-256 of the `settings` object
in `summary.json` (compiler options, `functions`, `timeout`, and tool versions).

The output directory must be empty unless `--resume` is given. A resumed run
reuses a previous record, graph, or error only when the input hash and settings
fingerprint match and, for successful records, the graph (and function samples
with `--functions`) still exists; everything else is extracted again, so the
final outputs equal those of a fresh run apart from `seconds`. `--retry-errors`
also re-extracts files whose previous record was an error.

Failed inputs remain explicit manifest records with an
`error_class` (`parser`, `undeclared`, `pragma_mismatch`, `impossible_pragma`,
`missing_import`, `constructor_lparen`, `type_error`, `timeout`, `crash`,
`incomplete`, or `other`), and `summary.json` counts them. An `ok` record also carries
`slither_errors` and `incomplete_functions` counts when Slither logged errors
or skipped a function's SlithIR; `--strict` records those inputs as
`incomplete` errors instead.

Check compiler coverage before a long run. `--preflight` compiles nothing and
needs no output directory. It prints the versions the corpus needs, the
installed versions, the `solc-select install` command for the missing ones, and
counts of files with conflicting, impossible, or unparsed pragmas. Add
`--auto-install-solc` to install the missing releases.

```bash
spider-batch dataset/ --preflight
```

### Compiler selection

Spider tries installed `solc` releases that satisfy every pragma (quoted
pragmas such as `pragma solidity "0.5.1";` included): the newest patch of each
minor family, earliest family first, then each family's oldest patch, then the
rest; sources using `constructor(` try 0.4.22+ first, and a source without a pragma tries the newest patch of each
minor family, oldest first. When no installed release satisfies the pragmas, Spider checks
`solc-select`'s release list before compiling. If a release satisfies them, it
fails with `pragma_mismatch`, the constraint, the installed versions, and a
`solc-select install X.Y.Z` command, or installs that release under
`--auto-install-solc`. If a pragma names no release (`^0.5.25`), it fails with
`impossible_pragma`. Offline, the error says the release list is unavailable.
Only pragmas that conflict with each other, or that Spider cannot parse, fall
back to per-pragma matches, the pinned minor family, and a fixed list.
Each compiler is tried plain, then with `--optimize` (and `--via-ir` from
0.8.13) for code-generation failures only. Source errors move to the next
compiler, and a missing import stops at once. Cap distinct versions with
`--max-solc-tries N` (`spider` and `spider-batch`), or `SPIDER_MAX_SOLC_TRIES`
(default 8). A total failure reports the first compiler's diagnostic and the
full attempt log, and says when the cap stopped before other candidates were
tried. `spider-batch --first-section` passes the option to every file and adds
an `omitted_sections` count to manifest records that dropped sections;
`spider-batch --all-sections` also adds each record's per-section `sections`.

## Python API

```python
from spider import extract

graph = extract("contracts/Vault.sol", solc_remaps=["@openzeppelin/=vendor/openzeppelin/"])
nodes = {node["id"]: node for node in graph["nodes"]}
calls = [(nodes[edge["source"]]["name"], nodes[edge["target"]]["name"]) for edge in graph["links"] if edge["label"] == "EXTERNAL_CALL"]
```

`extract` accepts a file or directory and returns a NetworkX node-link
dictionary (load it with `networkx.node_link_graph(graph, edges="links")` if you
use NetworkX); it raises `spider.ExtractError` with the attempt log when no
compiler succeeds, or, with `strict=True`, when Slither reported incomplete
analysis. The keyword-only `first_section`, `all_sections`, and `max_solc_tries`
arguments mirror `--first-section`, `--all-sections`, and `--max-solc-tries`. Pass `timeout=SECONDS` (or
`spider --timeout SECONDS`) to run the extraction in a child process that is
killed, with its `solc`, when the limit expires; it then raises
`ExtractError("TimeoutExpired: extraction exceeded N seconds")`.

## Graph output

Nodes have canonical IDs, contiguous canonical order, typed labels, and source
anchors where Slither supplies them. Graph metadata records the node/edge
vocabularies, source manifest, SHA-256 hashes, compiler fingerprint, and package
versions.

See the [graph schema](docs/SCHEMA.md) for fields, relation semantics, and
compatibility rules. The [architecture guide](docs/ARCHITECTURE.md) explains
compilation, extraction, and canonicalization.

## Limitations

- Inline assembly and Yul are opaque nodes; Spider does not expand their
  internal operations.
- The analysis is not path-sensitive and does not perform symbolic execution.
- Storage-slot aliases are not modeled.
- Modifier and state-effect summaries are context-insensitive.
- Runtime callbacks, proxies, and dynamic targets are not inferred without a
  compiler-resolved source target.
- Compiler, parser, and SlithIR failures stop extraction for the affected input
  after the retry ladder is exhausted. Failures that Slither only logs leave a
  graph whose `slither_errors` or `incomplete_functions` metadata is non-empty;
  pass `--strict` (or `strict=True`) to reject such graphs.

## Development

```bash
python -m pip install -e '.[dev]'
python -m pytest -q
python -m ruff check .
python -m compileall -q spider tests
python -m pip wheel . --no-deps --wheel-dir out/wheels
```

Contribution rules are in [CONTRIBUTING.md](CONTRIBUTING.md). Security reports
follow [SECURITY.md](SECURITY.md). Planned work is tracked in the
[roadmap](docs/ROADMAP.md).

## License

No project license has been selected. The source is publicly viewable, but no
additional permissions are granted unless a license is added.
