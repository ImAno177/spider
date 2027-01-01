import importlib
import shutil
from pathlib import Path

import pytest

import spider.solc as solc
from spider.errors import classify_compile_error
from spider.extract import ExtractError, extract
from spider.solc import compatible_versions, expand_candidates, pragma_conflict, pragma_expressions, solc_candidates, solidity_sources, split_sections

extract_module = importlib.import_module("spider.extract")
ONLY_04 = [(0, 4, patch) for patch in range(27)]


def test_version_ranges_sections_and_error_classes(tmp_path: Path, monkeypatch) -> None:
    versions = [(0, 6, 12), (0, 8, 10), (0, 8, 20)]
    assert compatible_versions(["=0.8.10 >=0.8.0 <0.9.0"], versions) == ["0.8.10"]
    assert compatible_versions(["^0.6.0 || ^0.8.0"], versions) == ["0.6.12", "0.8.20", "0.8.10"]
    # Constructor syntax needs >=0.4.22; pragma-less sources try the newest patch of each minor first.
    assert expand_candidates(["^0.4.18"], [(0, 4, 18), (0, 4, 20), (0, 4, 22), (0, 4, 26)], True) == ["0.4.26", "0.4.22", "0.4.18", "0.4.20"]
    assert compatible_versions([">0.5.0 <0.8.0"], [(0, 5, 1), (0, 5, 2), (0, 5, 17), (0, 6, 12), (0, 7, 0), (0, 7, 6)]) == ["0.5.17", "0.6.12", "0.7.6", "0.5.1", "0.7.0", "0.5.2"]
    assert expand_candidates([], [(0, 4, 24), (0, 4, 26), (0, 5, 17), (0, 8, 11), (0, 8, 20)], False)[:4] == ["0.4.26", "0.5.17", "0.8.20", "0.4.24"]
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "Ignored.sol").write_text("contract I {}", encoding="utf-8")
    (tmp_path / "A.sol").write_text("// pragma solidity 0.8.7;\npragma solidity '^0.5.17';\n/* pragma solidity 0.7.4; */\ncontract A { string s = 'pragma solidity 0.6.0;'; }\n", encoding="utf-8")
    assert solidity_sources(tmp_path) == [(tmp_path / "A.sol").resolve()] and pragma_expressions(tmp_path / "A.sol") == ["^0.5.17"]
    source = "pragma solidity 0.4.25;\ncontract A {}\n\npragma solidity ^0.5.0;\ncontract B {}\npragma solidity ^0.5.0;\ncontract C {}\n"
    assert split_sections(source, [(0, 4, 25), (0, 5, 17)])[1] == [(4, 5, "^0.5.0"), (6, 7, "^0.5.0")]
    assert split_sections(source.replace("^0.5.0", "^0.4.24"), [(0, 4, 25)])[1] == []
    assert "lines 1-3" in pragma_conflict("A.sol", source, [(0, 4, 25), (0, 5, 17)])
    cases = {"A.sol:5:5: ParserError: Expected identifier, got 'LParen'\n    constructor() public {": "constructor_lparen", "No installed solc satisfies '^0.6.0'": "pragma_mismatch"}
    cases |= {'Source "./A.sol" not found: File not found': "missing_import", "ParserError: Expected ';'": "parser", "DeclarationError: Undeclared identifier.": "undeclared"}
    cases |= {"a:1:1: Warning: x\na:4:2: Error: Type literal_string is not implicitly convertible to expected type address.": "type_error", "a:1:1: Warning: x\nb\na:9:9: DeclarationError: Undeclared identifier.": "undeclared"}
    cases |= {"TimeoutExpired": "timeout", 'Error: Data location must be "memory".\n  9 |     uint timeout; // expected\n    |     ^^^^': "type_error", "CompilerError: Stack too deep.": "other", "Error: Stack too deep. Try compiling with `--via-ir`": "other"}
    cases |= {"Invalid solc compilation Warning: declaration expected.\nError: Only one fallback function is allowed.": "type_error"}
    assert {text: classify_compile_error(text) for text in cases} == cases
    # Directory input runs the selected solc-select binary, not `solc` from PATH.
    which = shutil.which
    monkeypatch.setattr(shutil, "which", lambda name, *args, **kwargs: None if Path(name).name == "solc" else which(name, *args, **kwargs))
    monkeypatch.setenv("PATH", "")
    assert extract(Path(__file__).parent / "fixtures" / "project", solc_version="0.8.20")["graph"]["solc_version"] == "0.8.20"


def test_missing_compilers_retry_ladder_and_cap(tmp_path: Path, monkeypatch) -> None:
    installed, installs = list(ONLY_04), []
    monkeypatch.setattr(solc, "installed_solc_versions", lambda: list(installed))
    monkeypatch.setattr(solc, "known_releases", lambda: (*ONLY_04, (0, 5, 17), (0, 6, 12)))
    monkeypatch.setattr(solc, "install_solc", lambda version: installs.append(version) or installed.append(tuple(map(int, version.split(".")))) or True)
    for name, text in {"New.sol": "pragma solidity ^0.6.0; contract B {}", "Bad.sol": "pragma solidity ^0.5.25; contract C {}", "Old.sol": "pragma solidity ^0.4.24; contract A {}"}.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    report = solc.preflight(sorted(tmp_path.glob("*.sol")))
    assert (report["missing_versions"], report["install_command"], report["impossible"]) == (["0.6.12"], "solc-select install 0.6.12", 1)
    with pytest.raises(ExtractError, match="names no solc release") as raised:
        extract(tmp_path / "Bad.sol")
    assert classify_compile_error(str(raised.value)) == "impossible_pragma"
    with pytest.raises(ExtractError, match=r"installed: 0\.4\.0-0\.4\.26.*`solc-select install 0\.6\.12`"):
        extract(tmp_path / "New.sol")
    assert installs == [] and [version for version, _ in solc_candidates(tmp_path / "New.sol", auto_install=True)] == ["0.6.12"] and installs == ["0.6.12"]
    # The ladder stops at a missing import and at the candidate cap.
    calls, errors = [], iter(['Source "./A.sol" not found: File not found'] + ["ParserError: Expected ';'"] * 99)
    monkeypatch.setattr(extract_module, "solc_candidates", lambda *args, **kwargs: [(f"0.8.{patch}", Path(f"/solc-0.8.{patch}")) for patch in range(12)])
    monkeypatch.setattr(extract_module, "Slither", lambda *args, **kwargs: calls.append(kwargs["solc"]) or (_ for _ in ()).throw(RuntimeError(next(errors))))
    with pytest.raises(ExtractError) as raised:
        extract(source := tmp_path / "Old.sol")
    assert calls == ["/solc-0.8.0"] and raised.value.attempts == [("0.8.0", "", "missing_import")]
    calls.clear()
    with pytest.raises(ExtractError, match=r"stopped after 3 of 12 candidate compilers; raise --max-solc-tries to try more$"):
        extract(source, max_solc_tries=3)
    assert len(calls) == 3
