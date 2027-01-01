# Contributing to Spider

Contributions must preserve compiler-derived Solidity semantics, deterministic
output, and test coverage of graph content.

## Development setup

```bash
git clone https://github.com/ImAno177/spider.git
cd spider
python -m pip install -e '.[dev]'
```

Install the Solidity compiler versions required by the fixtures:

```bash
solc-select install 0.4.9 0.4.25 0.6.12 0.8.11 0.8.20
```

## Required checks

Run all local gates:

```bash
python -m pytest -q
python -m ruff check .
python -m compileall -q spider tests
python -c "from pathlib import Path; n = lambda g: sum(len(p.read_text().splitlines()) for p in Path().glob(g)); t, m = n('tests/*.py'), n('spider/*.py'); print(f'tests {t} / spider {m} lines'); assert 10 * t <= m, 'tests exceed 10% of spider/'"
python -m pip wheel . --no-deps --wheel-dir out/wheels
```

If a change affects compiler handling, graph semantics, imports, or
cross-contract behavior, also run `spider-batch` on a representative corpus.

## Automated issue fixes

`.github/workflows/claude-issue.yml` runs Claude Code on every new issue from a
user with write access. It pushes a `claude/issue-N` branch, runs the required
checks, and links a pull request in its tracking comment. Add the `claude`
label or comment `@claude ...` on the issue to run it again. It needs a
`CLAUDE_CODE_OAUTH_TOKEN` (from `claude setup-token`) or `ANTHROPIC_API_KEY`
repository secret and the Claude GitHub App on the repository.

## Change guidelines

- Add the smallest fixture that reproduces a semantic bug, preferably as an
  `EXPECTED` entry in `tests/test_cpg.py`. Test code stays within 10% of
  `spider/` lines.
- Keep source-resolved facts separate from heuristics. Never encode a guessed
  callback, proxy implementation, or runtime target as a fact.
- Preserve source spans and deterministic ordering.
- Update `README.md` and `docs/SCHEMA.md` when the public graph or CLI changes.
- Prove performance changes with byte-identical graphs before and after.
- Keep generated graphs, wheels, caches, and corpus outputs out of commits.

## Pull request description

Include:

- the problem and its root cause
- the resulting semantic or interface change
- tests and corpus checks run
- graph-format or downstream compatibility impact

Keep unrelated refactors out of the same pull request.
