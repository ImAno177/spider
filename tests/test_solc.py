import importlib
from pathlib import Path

import pytest

import spider.solc as solc
from spider.errors import classify_compile_error
from spider.extract import ExtractError, extract
from spider.solc import compatible_versions, compile_segment, expand_candidates, pragma_conflict, pragma_expressions, pragma_from, solc_candidates, solidity_sources, split_sections

extract_module = importlib.import_module("spider.extract")


def test_compatible_versions() -> None:
    versions = [(0, 6, 12), (0, 8, 10), (0, 8, 20)]
    assert compatible_versions(["=0.8.10 >=0.8.0 <0.9.0"], versions) == ["0.8.10"]
    assert compatible_versions(["^0.8.10"], versions) == ["0.8.20", "0.8.10"]
    assert compatible_versions(["0.7.6"], versions) == []
    assert compatible_versions(["^0.8.10", ">=0.8.20 <0.9.0"], versions) == ["0.8.20"]
    assert compatible_versions(["^0.6.0 || ^0.8.0"], versions) == ["0.6.12", "0.8.20", "0.8.10"]
    broad = [(0, 4, 18), (0, 4, 26), (0, 5, 17), (0, 8, 25)]
    assert compatible_versions([">=0.4.18"], broad) == ["0.4.26", "0.4.18", "0.5.17", "0.8.25"]


def test_retry_order() -> None:
    # Constructor syntax needs >=0.4.22 even when the pragma admits older releases.
    assert expand_candidates(["^0.4.18"], [(0, 4, 18), (0, 4, 26)], True)[0] == "0.4.26"
    # Conflicting project pragmas still try each pragma's own family.
    versions = [(0, 4, 26), (0, 5, 17), (0, 6, 12)]
    union = expand_candidates(["^0.4.24", ">=0.5.0"], versions, False)
    assert {item[:3] for item in union} >= {"0.4", "0.5"}
    assert expand_candidates(["^0.8.10"], [(0, 6, 12), (0, 8, 10), (0, 8, 20)], False)[:2] == ["0.8.20", "0.8.10"]
    installed = [(0, 4, 24), (0, 4, 26), (0, 5, 17), (0, 8, 11), (0, 8, 20)]
    assert expand_candidates([], installed, False)[:5] == ["0.4.26", "0.5.17", "0.8.20", "0.4.24", "0.8.11"]


def test_pragma_scanning_ignores_comments_and_strings(tmp_path: Path) -> None:
    source = tmp_path / "Two.sol"
    text = (
        "// pragma solidity 0.8.7;\n"
        "pragma solidity ^0.5.17;\n"
        "/* pragma solidity 0.7.4; */\n"
        'contract C { string constant S = "pragma solidity 0.8.0;"; }\n'
        "pragma solidity >=0.5.0 <0.6.0;\n"
        "contract D {}\n"
    )
    source.write_text(text, encoding="utf-8")
    assert pragma_expressions(source) == ["^0.5.17", ">=0.5.0 <0.6.0"]
    assert pragma_from(source) == "^0.5.17"
    versions = [(0, 4, 26), (0, 5, 17), (0, 8, 20)]
    assert compile_segment(text, versions) == text
    concatenated = "pragma solidity ^0.4.24;\ncontract A {}\npragma solidity ^0.8.0;\ncontract B {}\n"
    assert compile_segment(concatenated, versions) == concatenated[: concatenated.index("pragma solidity ^0.8.0")]
    license_first = "pragma solidity ^0.4.11;\n// header\npragma solidity ^0.8.0;\ncontract B {}\n"
    assert compile_segment(license_first, versions) == license_first


def test_project_source_discovery(tmp_path: Path) -> None:
    (tmp_path / "contracts").mkdir()
    (tmp_path / "contracts" / "A.sol").write_text("pragma solidity 0.8.20; contract A {}", encoding="utf-8")
    (tmp_path / "node_modules" / "pkg").mkdir(parents=True)
    (tmp_path / "node_modules" / "pkg" / "Ignored.sol").write_text("contract Ignored {}", encoding="utf-8")
    assert solidity_sources(tmp_path) == [(tmp_path / "contracts" / "A.sol").resolve()]
    (tmp_path / "empty").mkdir()
    with pytest.raises(ValueError, match="No Solidity sources"):
        solidity_sources(tmp_path / "empty")


def test_installed_candidates() -> None:
    selected, binary = solc_candidates(Path(__file__).parent / "fixtures" / "Bank.sol")[0]
    assert selected.startswith("0.4.") and binary.is_file()
    with pytest.raises(ValueError, match="not installed"):
        solc_candidates(Path(__file__).parent / "fixtures" / "Bank.sol", "0.1.0")


def test_error_classes() -> None:
    assert classify_compile_error("file.sol:5:5: ParserError: Expected identifier, got 'LParen'\n    constructor() public {") == "constructor_lparen"
    assert classify_compile_error("Source file requires different compiler version") == "pragma_mismatch"
    assert classify_compile_error('Source "./A.sol" not found: File not found') == "missing_import"
    assert classify_compile_error("ParserError: Expected ';' but got 'Identifier'") == "parser"
    assert classify_compile_error("DeclarationError: Undeclared identifier.") == "undeclared"
    assert classify_compile_error("TimeoutExpired") == "timeout"
    excerpt = 'Error: Data location must be "memory".\n   --> A.sol:9:5:\n    |\n  9 |     uint timeout; // expected\n    |     ^^^^'
    assert classify_compile_error(excerpt) == "other"
    assert classify_compile_error(None) == "other"


def test_missing_import_stops_retry_ladder(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "Entry.sol"
    source.write_text('pragma solidity ^0.8.0;\nimport "./A.sol";\ncontract C {}\n', encoding="utf-8")
    calls: list[str] = []

    def failing_slither(*args, **kwargs):
        calls.append(kwargs["solc"])
        raise RuntimeError('Source "./A.sol" not found: File not found')

    monkeypatch.setattr(extract_module, "solc_candidates", lambda path, version=None, **_: [("0.8.20", Path("/solc-0.8.20")), ("0.8.10", Path("/solc-0.8.10"))])
    monkeypatch.setattr(extract_module, "Slither", failing_slither)
    with pytest.raises(ExtractError) as raised:
        extract(source)
    assert calls == ["/solc-0.8.20"]
    assert raised.value.attempts == [("0.8.20", "", "missing_import")]


def test_uninstalled_binaries_are_skipped(monkeypatch) -> None:
    monkeypatch.setattr(solc, "installed_versions", lambda: ["0.8.20", "0.8.99"])
    monkeypatch.setattr(solc, "artifact_path", lambda item: Path(__file__) if item == "0.8.20" else Path("/missing"))
    assert solc.installed_solc_versions() == [(0, 8, 20)]


def test_conflicting_sections_are_reported() -> None:
    versions = [(0, 4, 25), (0, 5, 17)]
    source = "pragma solidity 0.4.25;\ncontract A {}\n\npragma solidity ^0.5.0;\ncontract B {}\npragma solidity ^0.5.0;\ncontract C {}\n"
    segment, omitted = split_sections(source, versions)
    assert segment == source[: source.index("pragma solidity ^0.5.0")]
    assert omitted == [(4, 5, "^0.5.0"), (6, 7, "^0.5.0")]
    message = pragma_conflict("A.sol", source, versions)
    assert "(the pragmas conflict)" in message
    assert "\n  line 1: pragma solidity 0.4.25;\n  line 4: pragma solidity ^0.5.0;\n  line 6: pragma solidity ^0.5.0;" in message
    assert "lines 1-3" in message and classify_compile_error(message) == "pragma_mismatch"
    missing = "pragma solidity ^0.8.30;\ncontract A {}\npragma solidity ^0.8.30;\ncontract B {}\n"
    assert split_sections(missing, versions)[1] == [(3, 4, "^0.8.30")]
    assert "is not installed" in pragma_conflict("B.sol", missing, versions)
    assert split_sections(source.replace("^0.5.0", "0.4.25"), versions) == (source.replace("^0.5.0", "0.4.25"), [])


def _parser_failures(monkeypatch, count: int) -> list[str]:
    calls: list[str] = []

    def failing_slither(*args, **kwargs):
        calls.append(kwargs["solc"])
        raise RuntimeError("ParserError: Expected ';' but got 'Identifier'")

    candidates = [(f"0.8.{patch}", Path(f"/solc-0.8.{patch}")) for patch in range(count)]
    monkeypatch.setattr(extract_module, "solc_candidates", lambda path, version=None, **_: candidates)
    monkeypatch.setattr(extract_module, "Slither", failing_slither)
    return calls


def test_retry_cap_is_configurable_and_reported(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "Broken.sol"
    source.write_text("contract C { this is invalid }\n", encoding="utf-8")
    calls = _parser_failures(monkeypatch, 12)
    with pytest.raises(ExtractError, match=r"\[spider\] stopped after 8 of 12 candidate compilers; raise --max-solc-tries to try more$"):
        extract(source)
    assert len(calls) == 8
    calls.clear()
    with pytest.raises(ExtractError, match="stopped after 3 of 12 candidate"):
        extract(source, max_solc_tries=3)
    assert len(calls) == 3
    calls.clear()
    monkeypatch.setenv("SPIDER_MAX_SOLC_TRIES", "2")
    with pytest.raises(ExtractError, match="stopped after 2 of 12 candidate"):
        extract(source)
    calls.clear()
    with pytest.raises(ExtractError) as raised:
        extract(source, max_solc_tries=12)
    assert len(calls) == 12 and "stopped after" not in str(raised.value)
    with pytest.raises(ValueError, match="positive"):
        extract(source, max_solc_tries=0)


ONLY_04 = [(0, 4, patch) for patch in range(27)]
RELEASES = (*ONLY_04, (0, 5, 0), (0, 5, 17), (0, 6, 0), (0, 6, 12), (0, 8, 20))


def _only_04(monkeypatch, releases=RELEASES) -> list[str]:
    """Simulate only 0.4.x installed and a fixed release list; record installs instead of running them."""
    installs: list[str] = []
    monkeypatch.setattr(solc, "installed_solc_versions", lambda: list(ONLY_04))
    monkeypatch.setattr(solc, "known_releases", lambda: releases)
    monkeypatch.setattr(solc, "install_solc", lambda version: installs.append(version) or False)
    return installs


def test_missing_compiler_is_reported_not_substituted(tmp_path: Path, monkeypatch) -> None:
    installs = _only_04(monkeypatch)
    source = tmp_path / "New.sol"
    source.write_text("pragma solidity ^0.6.0;\ncontract C {}\n", encoding="utf-8")
    with pytest.raises(solc.SolcUnavailable) as raised:
        solc_candidates(source)
    message = str(raised.value)
    assert "'^0.6.0'" in message and "installed: 0.4.0-0.4.26" in message and "`solc-select install 0.6.12`" in message
    assert classify_compile_error(message) == "pragma_mismatch" and installs == []
    with pytest.raises(ExtractError) as extracted:
        extract(source)
    assert extracted.value.attempts == [] and classify_compile_error(str(extracted.value)) == "pragma_mismatch"


def test_missing_compiler_without_release_list(tmp_path: Path, monkeypatch) -> None:
    _only_04(monkeypatch, releases=None)
    source = tmp_path / "New.sol"
    source.write_text("pragma solidity ^0.6.0;\ncontract C {}\n", encoding="utf-8")
    with pytest.raises(solc.SolcUnavailable, match="release list is unavailable") as raised:
        solc_candidates(source)
    assert "installed: 0.4.0-0.4.26" in str(raised.value) and classify_compile_error(str(raised.value)) == "pragma_mismatch"


def test_impossible_and_conflicting_pragmas(tmp_path: Path, monkeypatch) -> None:
    _only_04(monkeypatch)
    impossible = tmp_path / "Impossible.sol"
    impossible.write_text("pragma solidity ^0.5.25;\ncontract C {}\n", encoding="utf-8")
    with pytest.raises(solc.SolcUnavailable, match="names no solc release") as raised:
        solc_candidates(impossible)
    assert classify_compile_error(str(raised.value)) == "impossible_pragma"
    # Pragmas that conflict with each other keep the per-pragma retry ladder.
    assert solc.diagnose_pragmas(["^0.4.24", "^0.6.0"], ONLY_04, RELEASES) is None
    assert solc.diagnose_pragmas([">=0.6.0 <0.5.0"], ONLY_04, None) is None
    # Syntax the scanner cannot parse is never declared impossible.
    assert solc.diagnose_pragmas(["0.4.x"], ONLY_04, RELEASES) is None
    assert solc.diagnose_pragmas(["^0.4.24"], ONLY_04, RELEASES) is None


def test_auto_install_installs_newest_matching_release(tmp_path: Path, monkeypatch) -> None:
    installed = list(ONLY_04)
    installs: list[str] = []
    monkeypatch.setattr(solc, "installed_solc_versions", lambda: list(installed))
    monkeypatch.setattr(solc, "known_releases", lambda: RELEASES)

    def fake_install(version: str) -> bool:
        installs.append(version)
        installed.append(tuple(map(int, version.split("."))))
        return True

    monkeypatch.setattr(solc, "install_solc", fake_install)
    source = tmp_path / "New.sol"
    source.write_text("pragma solidity ^0.6.0;\ncontract C {}\n", encoding="utf-8")
    assert [version for version, _ in solc_candidates(source, auto_install=True)] == ["0.6.12"]
    assert installs == ["0.6.12"]
    monkeypatch.setattr(solc, "artifact_path", lambda item: Path("/missing"))
    assert solc_candidates(source, "0.8.20", auto_install=True)[0][0] == "0.8.20" and installs[-1] == "0.8.20"


def test_install_solc_uses_solc_select(monkeypatch, tmp_path: Path) -> None:
    binary = tmp_path / "solc-0.6.12"
    calls: list[list[str]] = []
    monkeypatch.setattr(solc.tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(solc, "artifact_path", lambda item: binary)
    monkeypatch.setattr(solc, "install_artifacts", lambda versions, silent=False: calls.append(versions) or binary.write_text("") or True)
    assert solc.install_solc("0.6.12") and calls == [["0.6.12"]]
    assert solc.install_solc("0.6.12") and calls == [["0.6.12"]]


def test_preflight_counts(tmp_path: Path, monkeypatch) -> None:
    _only_04(monkeypatch)
    for name, text in {
        "Old.sol": "pragma solidity ^0.4.24; contract A {}",
        "New.sol": "pragma solidity ^0.6.0; contract B {}",
        "Bad.sol": "pragma solidity ^0.5.25; contract C {}",
        "Mixed.sol": "pragma solidity ^0.4.24; pragma solidity ^0.6.0; contract D {}",
        "None.sol": "contract E {}",
    }.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    report = solc.preflight(sorted(tmp_path.glob("*.sol")))
    assert report["needed"] == {"0.4.26": 1, "0.6.12": 1} and report["missing_versions"] == ["0.6.12"]
    assert report["install_command"] == "solc-select install 0.6.12"
    assert (report["installed"], report["missing"], report["impossible"], report["conflicting"], report["no_pragma"]) == (1, 1, 1, 1, 1)


def test_project_compilation_does_not_need_solc_on_path(monkeypatch) -> None:
    import shutil

    which = shutil.which
    monkeypatch.setattr(shutil, "which", lambda name, *args, **kwargs: None if Path(name).name == "solc" else which(name, *args, **kwargs))
    monkeypatch.setenv("PATH", "")
    graph = extract(Path(__file__).parent / "fixtures" / "project", solc_version="0.8.20")
    assert graph["graph"]["solc_version"] == "0.8.20" and graph["nodes"]
