import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from test_cpg import checked

from spider import ExtractError, extract
from spider.errors import classify_compile_error
from spider.remap import _toml_remappings_fallback, foundry_remappings, project_scope

FIXTURES = Path(__file__).parent / "fixtures" / "auto_remap"
LIB = "@example/pkg/contracts/Lib.sol"


def _run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", *args], capture_output=True, text=True)


def test_default_does_not_invent_remappings() -> None:
    with pytest.raises(ExtractError) as error:
        extract(FIXTURES / "issue" / "Main.sol", solc_version="0.4.25")
    assert classify_compile_error(str(error.value)) == "missing_import"


@pytest.mark.parametrize("entry", ["Main.sol", ""])
def test_auto_remap_resolves_local_package(entry: str) -> None:
    project = (FIXTURES / "issue").resolve()
    graph = checked(extract(project / entry if entry else project, solc_version="0.4.25", auto_remap=True))
    assert graph["graph"]["solc_remappings"] == [{"remapping": f"@example/pkg/={project.as_posix()}/lib/@example/pkg/", "origin": "auto"}]
    assert (project / "lib" / LIB).as_posix() in {entry["path"] for entry in graph["graph"]["source_files"]}
    assert {node["name"] for node in graph["nodes"] if node["label"] == "CONTRACT"} == {"Main", "Lib"}


def test_auto_remap_reads_remappings_txt() -> None:
    project = (FIXTURES / "remappings_txt").resolve()
    with pytest.raises(ExtractError):
        extract(project / "Main.sol", solc_version="0.4.25")
    graph = checked(extract(project / "Main.sol", solc_version="0.4.25", auto_remap=True))
    origin = f"remappings.txt:{(project / 'remappings.txt').as_posix()}"
    assert graph["graph"]["solc_remappings"] == [{"remapping": f"math/={project.as_posix()}/vendor/math/", "origin": origin}]
    assert "Math" in {node["name"] for node in graph["nodes"] if node["label"] == "LIBRARY"}


def test_explicit_remapping_wins(tmp_path: Path) -> None:
    project = tmp_path / "project"
    shutil.copytree(FIXTURES / "remappings_txt", project)
    (project / "remappings.txt").write_text("math/=missing/\n", encoding="utf-8")
    graph = extract(project / "Main.sol", ["math/=" + (project / "vendor" / "math").as_posix() + "/"], solc_version="0.4.25", auto_remap=True)
    assert [entry["origin"] for entry in graph["graph"]["solc_remappings"]] == ["cli"]


def test_auto_remap_refuses_ambiguous_candidates() -> None:
    project = (FIXTURES / "ambiguous").resolve()
    with pytest.raises(ExtractError) as error:
        extract(project / "Main.sol", solc_version="0.4.25", auto_remap=True)
    message = str(error.value)
    assert (project / "lib" / LIB).as_posix() in message and (project / "node_modules" / LIB).as_posix() in message
    assert classify_compile_error(message) == "missing_import"


def test_project_scope_stops_at_nearest_marker(tmp_path: Path) -> None:
    (tmp_path / "root" / "lib").mkdir(parents=True)
    nested = tmp_path / "root" / "src" / "deep"
    nested.mkdir(parents=True)
    (nested / "A.sol").write_text("", encoding="utf-8")
    assert project_scope(nested / "A.sol") == [nested, nested.parent, tmp_path / "root"]
    lone = tmp_path / "lone"
    lone.mkdir()
    assert project_scope(lone)[-1] == lone


def test_foundry_remappings_with_and_without_tomllib() -> None:
    text = '[profile.default]\nsrc = "src"\nremappings = [\n  "a/=lib/a/src/", # comment\n  \'ctx:b/=lib/b/\',\n]\n[profile.ci]\nremappings = ["c/=c/"]\n'
    assert foundry_remappings(text) == _toml_remappings_fallback(text) == ["a/=lib/a/src/", "ctx:b/=lib/b/"]


def test_auto_remap_cli_and_batch(tmp_path: Path) -> None:
    out = tmp_path / "out.json"
    assert _run("spider", str(FIXTURES / "issue" / "Main.sol"), str(out), "--solc-version", "0.4.25").returncode == 1
    result = _run("spider", str(FIXTURES / "issue" / "Main.sol"), str(out), "--solc-version", "0.4.25", "--auto-remap")
    assert result.returncode == 0, result.stderr
    assert [entry["origin"] for entry in json.loads(out.read_text(encoding="utf-8"))["graph"]["solc_remappings"]] == ["auto"]

    corpus = tmp_path / "corpus"
    shutil.copytree(FIXTURES / "issue", corpus)
    for flags, status in (((), "error"), (("--auto-remap",), "ok")):
        review = tmp_path / f"review{len(flags)}"
        assert _run("spider.batch", str(corpus), str(review), "--workers", "1", "--solc-version", "0.4.25", *flags).returncode == 0
        records = {record["source"]: record for record in map(json.loads, (review / "manifest.jsonl").read_text(encoding="utf-8").splitlines())}
        assert records["Main.sol"]["status"] == status
        if status == "error":
            assert records["Main.sol"]["error_class"] == "missing_import"
