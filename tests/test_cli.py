import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from spider import ExtractError, __version__, extract
from spider.errors import classify_compile_error
from spider.remap import _toml_remappings_fallback, foundry_remappings

FIXTURES = Path(__file__).parent / "fixtures"
REMAP = FIXTURES / "auto_remap"


def _run(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", *args], check=check, capture_output=True, text=True)


def _lines(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_cli_outputs_and_failures(tmp_path: Path) -> None:
    graph, calls, samples = tmp_path / "bank.json", tmp_path / "calls.dot", tmp_path / "bank.jsonl"
    _run("spider", str(FIXTURES / "Bank.sol"), str(graph), "--strict", "--timeout", "120", "--export", f"calls={calls}", "--functions", str(samples))
    assert [sample["function"] for sample in _lines(samples)] == ["onlyOwner()", "deposit()", "withdraw(uint256)"]
    assert json.loads(graph.read_text(encoding="utf-8"))["graph"]["solc_version"] == "0.4.25" and "LOW_LEVEL_CALL" in calls.read_text(encoding="utf-8")
    broken = tmp_path / "Broken.sol"
    broken.write_text("pragma solidity 0.4.25;\ncontract C {", encoding="utf-8")
    for source, flags, message in ((broken, [], "[spider] tried:"), (FIXTURES / "Bank.sol", ["--timeout", "0.001"], "TimeoutExpired"), (FIXTURES / "sections" / "Main.sol", [], "--first-section")):
        result = _run("spider", str(source), str(tmp_path / "out.json"), *flags, check=False)
        assert result.returncode == 1 and message in result.stderr and not (tmp_path / "out.json").exists()
    with pytest.raises(ExtractError) as failure:
        extract(broken, timeout=120)
    assert failure.value.attempts[0][2] == "parser"


def test_batch_manifest_resume_and_preflight(tmp_path: Path) -> None:
    corpus, fresh, resumed = tmp_path / "corpus", tmp_path / "fresh", tmp_path / "resumed"
    corpus.mkdir()
    for name in ("Bank.sol", "Control.sol", "ValueCall.sol"):
        shutil.copy(FIXTURES / name, corpus / name)
    (corpus / "Bad.sol").write_text("pragma solidity 0.4.25; contract C {", encoding="utf-8")
    _run("spider.batch", str(corpus), str(fresh), "--workers", "2", "--functions")
    records = {record["source"]: record for record in _lines(fresh / "manifest.jsonl")}
    summary = json.loads((fresh / "summary.json").read_text(encoding="utf-8"))
    assert list(records) == ["Bad.sol", "Bank.sol", "Control.sol", "ValueCall.sol"] and records["Bad.sol"]["error_class"] == "parser"
    assert (summary["ok"], summary["error"], summary["extractor_version"], summary["settings"]["timeout"]) == (3, 1, __version__, 300)
    samples, node_index = _lines(fresh / "functions.jsonl"), json.loads((fresh / "node_type_to_index.json").read_text(encoding="utf-8"))
    assert summary["functions"] == len(samples) and list(node_index.values()) == list(range(len(node_index)))
    assert {node["label"] for sample in samples for node in sample["graph"]["nodes"]} == set(node_index)
    assert "output directory is not empty" in _run("spider.batch", str(corpus), str(fresh), check=False).stderr

    # An interrupted run: lost and truncated manifest lines, a missing graph, no end products.
    shutil.copytree(fresh, resumed)
    lines = (resumed / "manifest.jsonl").read_text(encoding="utf-8").splitlines(keepends=True)
    (resumed / "manifest.jsonl").write_text("".join(lines[::2]) + lines[1][:20], encoding="utf-8")
    for name in ("graphs/Control.json", "summary.json", "functions.jsonl"):
        (resumed / name).unlink()
    assert _run("spider.batch", str(corpus), str(resumed), "--functions", "--resume").stdout.startswith("resume: reusing 1 of 4 files")
    assert (resumed / "functions.jsonl").read_bytes() == (fresh / "functions.jsonl").read_bytes()
    strip = lambda path: [{key: value for key, value in record.items() if key != "seconds"} for record in _lines(path)]  # noqa: E731
    assert strip(resumed / "manifest.jsonl") == strip(fresh / "manifest.jsonl")
    assert _run("spider.batch", str(corpus), str(resumed), "--resume", "--retry-errors", "--functions").stdout.startswith("resume: reusing 3 of 4")
    _run("spider.batch", str(corpus), str(tmp_path / "timed"), "--timeout", "0.001")
    assert {record["error_class"] for record in _lines(tmp_path / "timed" / "manifest.jsonl")} == {"timeout"}
    assert json.loads(_run("spider.batch", str(corpus), "--preflight").stdout.splitlines()[-1])["missing_versions"] == []


def test_auto_remap(tmp_path: Path) -> None:
    project = (REMAP / "issue").resolve()
    with pytest.raises(ExtractError) as error:
        extract(project / "Main.sol")
    assert classify_compile_error(str(error.value)) == "missing_import"
    for target in (project / "Main.sol", project):
        graph = extract(target, auto_remap=True)
        assert graph["graph"]["solc_remappings"] == [{"remapping": f"@example/pkg/={project.as_posix()}/lib/@example/pkg/", "origin": "auto"}]
    listed = (REMAP / "remappings_txt").resolve()
    origins = [entry["origin"] for entry in extract(listed / "Main.sol", auto_remap=True)["graph"]["solc_remappings"]]
    assert origins == [f"remappings.txt:{(listed / 'remappings.txt').as_posix()}"]
    explicit = ["math/=" + (listed / "vendor" / "math").as_posix() + "/"]
    assert [entry["origin"] for entry in extract(listed / "Main.sol", explicit, auto_remap=True)["graph"]["solc_remappings"]] == ["cli"]
    ambiguous = (REMAP / "ambiguous").resolve()
    with pytest.raises(ExtractError, match="matched 2 distinct files") as error:
        extract(ambiguous / "Main.sol", auto_remap=True)
    assert (ambiguous / "lib").as_posix() in str(error.value) and (ambiguous / "node_modules").as_posix() in str(error.value)
    text = '[profile.default]\nremappings = [\n  "a/=lib/a/src/", # comment\n  \'ctx:b/=lib/b/\',\n]\n[profile.ci]\nremappings = ["c/=c/"]\n'
    assert foundry_remappings(text) == _toml_remappings_fallback(text) == ["a/=lib/a/src/", "ctx:b/=lib/b/"]
    corpus = tmp_path / "corpus"
    shutil.copytree(project, corpus)
    _run("spider.batch", str(corpus), str(tmp_path / "review"), "--auto-remap")
    assert {record["status"] for record in _lines(tmp_path / "review" / "manifest.jsonl")} == {"ok"}
