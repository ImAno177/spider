import importlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from spider import __version__
from spider.batch import _extract_one

FIXTURES = Path(__file__).parent / "fixtures"


def _run(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", *args], check=check, capture_output=True, text=True)


def test_cli_writes_graph_and_views(tmp_path: Path) -> None:
    graph_path, calls_dot, xcfg_dot, functions = tmp_path / "bank.json", tmp_path / "calls.dot", tmp_path / "xcfg.dot", tmp_path / "bank.functions.jsonl"
    _run("spider", str(FIXTURES / "Bank.sol"), str(graph_path), "--solc-version", "0.4.25", "--strict", "--export", f"calls={calls_dot}", "--export", f"edge:XCFG_CALL={xcfg_dot}", "--functions", str(functions))
    assert [json.loads(line)["function"] for line in functions.read_text(encoding="utf-8").splitlines()] == ["onlyOwner()", "deposit()", "withdraw(uint256)"]
    assert json.loads(graph_path.read_text(encoding="utf-8"))["graph"]["solc_version"] == "0.4.25"
    assert "LOW_LEVEL_CALL" in calls_dot.read_text(encoding="utf-8")
    assert xcfg_dot.read_text(encoding="utf-8").startswith("digraph")


def test_cli_failure_is_visible(tmp_path: Path) -> None:
    broken = tmp_path / "Broken.sol"
    broken.write_text("pragma solidity 0.4.25;\ncontract C {", encoding="utf-8")
    result = _run("spider", str(broken), str(tmp_path / "out.json"), check=False)
    assert result.returncode == 1 and "[spider] tried:" in result.stderr
    assert not (tmp_path / "out.json").exists()


def test_batch_manifest(tmp_path: Path) -> None:
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    shutil.copy(FIXTURES / "Control.sol", corpus / "Control.sol")
    (corpus / "Bad.sol").write_text("pragma solidity 0.4.25; contract C {", encoding="utf-8")
    review = tmp_path / "review"
    _run("spider.batch", str(corpus), str(review), "--workers", "2", "--functions")
    records = {record["source"]: record for record in map(json.loads, (review / "manifest.jsonl").read_text(encoding="utf-8").splitlines())}
    summary = json.loads((review / "summary.json").read_text(encoding="utf-8"))
    graph = json.loads((review / "graphs" / "Control.json").read_text(encoding="utf-8"))
    assert list(records) == ["Bad.sol", "Control.sol"]
    assert records["Control.sol"]["status"] == "ok" and records["Control.sol"]["selected_solc"] == graph["graph"]["solc_version"]
    assert records["Bad.sol"]["status"] == "error" and records["Bad.sol"]["error_class"] == "parser"
    assert (summary["ok"], summary["error"], summary["error_classes"]) == (1, 1, {"parser": 1})
    assert summary["extractor_version"] == __version__

    samples = [json.loads(line) for line in (review / "functions.jsonl").read_text(encoding="utf-8").splitlines()]
    assert samples and summary["functions"] == records["Control.sol"]["functions"] == len(samples)
    assert {sample["source"] for sample in samples} == {"Control.sol"}
    node_index = json.loads((review / "node_type_to_index.json").read_text(encoding="utf-8"))
    edge_index = json.loads((review / "edge_type_to_index.json").read_text(encoding="utf-8"))
    assert list(node_index.values()) == list(range(len(node_index))) and list(node_index) == sorted(node_index)
    assert {node["label"] for sample in samples for node in sample["graph"]["nodes"]} == set(node_index)
    assert {edge["label"] for sample in samples for edge in sample["graph"]["links"]} == set(edge_index)

    timed = tmp_path / "timed"
    _run("spider.batch", str(corpus), str(timed), "--timeout", "0.001")
    assert all(json.loads(line)["error_class"] == "timeout" for line in (timed / "manifest.jsonl").read_text(encoding="utf-8").splitlines())


def test_cli_compiler_selection_options(tmp_path: Path) -> None:
    main = FIXTURES / "sections" / "Main.sol"
    refused = _run("spider", str(main), str(tmp_path / "main.json"), check=False)
    assert refused.returncode == 1 and "line 4: pragma solidity ^0.5.0;" in refused.stderr and "--first-section" in refused.stderr
    _run("spider", str(main), str(tmp_path / "main.json"), "--first-section", "--max-solc-tries", "1")
    assert json.loads((tmp_path / "main.json").read_text(encoding="utf-8"))["graph"]["omitted_sections"][0]["line_start"] == 4
    invalid = _run("spider", str(main), str(tmp_path / "x.json"), "--max-solc-tries", "0", check=False)
    assert invalid.returncode == 2 and "--max-solc-tries must be positive" in invalid.stderr

    for flags, expected in (([], {"Main.sol": ("error", None)}), (["--first-section"], {"Main.sol": ("ok", 1)})):
        review = tmp_path / ("review" + "".join(flags))
        _run("spider.batch", str(main.parent), str(review), "--workers", "1", "--max-solc-tries", "2", *flags)
        records = {record["source"]: record for record in map(json.loads, (review / "manifest.jsonl").read_text(encoding="utf-8").splitlines())}
        assert {source: (record["status"], record.get("omitted_sections")) for source, record in records.items()} == {"Flattened.sol": ("ok", None), "Helper.sol": ("ok", None), **expected}
        if not flags:
            assert records["Main.sol"]["error_class"] == "pragma_mismatch"


def test_batch_preflight_and_flags(tmp_path: Path) -> None:
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    shutil.copy(FIXTURES / "Control.sol", corpus / "Control.sol")
    # Every pragma is satisfied by an installed compiler, so no release lookup or install runs.
    result = _run("spider.batch", str(corpus), "--preflight")
    report = json.loads(result.stdout.splitlines()[-1])
    assert (report["files"], report["installed"], report["missing_versions"], report["install_command"]) == (1, 1, [], None)
    assert result.stdout.startswith("needed: 0.4.") and not (tmp_path / "review").exists()
    assert "output is required" in _run("spider.batch", str(corpus), check=False).stderr
    for module in ("spider", "spider.batch"):
        assert "--auto-install-solc" in _run(module, "--help").stdout


def _without_seconds(path: Path) -> list[dict]:
    return [{key: value for key, value in json.loads(line).items() if key != "seconds"} for line in path.read_text(encoding="utf-8").splitlines()]


def _snapshot(root: Path) -> dict[str, bytes]:
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in sorted(root.rglob("*")) if path.is_file() and path.name != "manifest.jsonl"}


def test_batch_resume_matches_fresh_run(tmp_path: Path) -> None:
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    for name in ("Bank.sol", "Control.sol", "TupleCall.sol", "ValueCall.sol"):
        shutil.copy(FIXTURES / name, corpus / name)
    (corpus / "Bad.sol").write_text("pragma solidity 0.4.25; contract C {", encoding="utf-8")
    fresh, resumed = tmp_path / "fresh", tmp_path / "resumed"
    _run("spider.batch", str(corpus), str(fresh), "--workers", "2", "--functions")
    records = _without_seconds(fresh / "manifest.jsonl")
    assert all(len(record["source_sha256"]) == 64 and len(record["settings_sha256"]) == 64 for record in records)
    summary = json.loads((fresh / "summary.json").read_text(encoding="utf-8"))
    assert summary["settings"]["timeout"] == 300 and summary["settings"]["functions"] is True

    rejected = _run("spider.batch", str(corpus), str(fresh), check=False)
    assert rejected.returncode == 2 and "output directory is not empty" in rejected.stderr

    # Simulate an interrupted run: lost manifest lines, a truncated last line, a missing graph, no end products.
    shutil.copytree(fresh, resumed)
    lines = (resumed / "manifest.jsonl").read_text(encoding="utf-8").splitlines(keepends=True)
    (resumed / "manifest.jsonl").write_text("".join(lines[::2]) + lines[1][:20], encoding="utf-8")
    (resumed / "graphs" / "Control.json").unlink()
    for name in ("summary.json", "functions.jsonl", "node_type_to_index.json", "edge_type_to_index.json"):
        (resumed / name).unlink()
    result = _run("spider.batch", str(corpus), str(resumed), "--workers", "2", "--functions", "--resume")
    assert result.stdout.startswith("resume: reusing 2 of 5 files")  # Bad.sol (error) and ValueCall.sol
    assert _snapshot(resumed) == _snapshot(fresh)
    assert _without_seconds(resumed / "manifest.jsonl") == records

    # A changed source or changed settings is re-extracted; --retry-errors re-runs error records.
    (corpus / "Bank.sol").write_bytes((corpus / "Bank.sol").read_bytes() + b"\n")
    assert _run("spider.batch", str(corpus), str(resumed), "--functions", "--resume").stdout.startswith("resume: reusing 4 of 5")
    assert _run("spider.batch", str(corpus), str(resumed), "--functions", "--resume", "--retry-errors").stdout.startswith("resume: reusing 4 of 5")
    assert _run("spider.batch", str(corpus), str(resumed), "--functions", "--resume", "--timeout", "0").stdout.startswith("resume: reusing 0 of 5")
    assert json.loads((resumed / "summary.json").read_text(encoding="utf-8"))["settings"]["timeout"] is None


def test_api_and_cli_timeout(tmp_path: Path) -> None:
    from spider import ExtractError, extract

    source = FIXTURES / "Bank.sol"
    assert json.dumps(extract(source, solc_version="0.4.25", timeout=120)) == json.dumps(extract(source, solc_version="0.4.25"))
    with pytest.raises(ExtractError, match=r"^TimeoutExpired: extraction exceeded 0.001 seconds$"):
        extract(source, timeout=0.001)
    broken = tmp_path / "Broken.sol"
    broken.write_text("pragma solidity 0.4.25;\ncontract C {", encoding="utf-8")
    with pytest.raises(ExtractError) as failure:
        extract(broken, timeout=120)
    assert failure.value.attempts and failure.value.attempts[0][2] == "parser"

    result = _run("spider", str(source), str(tmp_path / "out.json"), "--timeout", "0.001", check=False)
    assert result.returncode == 1 and "TimeoutExpired" in result.stderr and not (tmp_path / "out.json").exists()
    _run("spider", str(source), str(tmp_path / "out.json"), "--timeout", "120")
    assert (tmp_path / "out.json").exists()
def test_batch_records_incomplete_analysis(tmp_path: Path, monkeypatch) -> None:
    extract_module = importlib.import_module("spider.extract")
    monkeypatch.setattr(extract_module._slither_convert, "convert_to_push", extract_module._convert_to_push)
    task = {"source": str(FIXTURES / "PushResult.sol"), "destination": str(tmp_path / "push.json"), "solc_version": None, "solc_remap": None, "functions": False, "first_section": False, "max_solc_tries": None, "auto_install_solc": False, "auto_remap": False, "strict": False}
    fields, _ = _extract_one(task)
    assert (fields["status"], fields["slither_errors"], fields["incomplete_functions"]) == ("ok", 1, 1)
    fields, meta = _extract_one({**task, "strict": True, "destination": str(tmp_path / "strict.json")})
    assert (fields["status"], fields["error_class"], meta) == ("error", "incomplete", None)
    assert not (tmp_path / "strict.json").exists()
