import hashlib
import importlib
import logging
import random
from copy import deepcopy
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace

import pytest
from slither.core.expressions.literal import Literal
from slither.core.solidity_types import ArrayType, ElementaryType

from spider import extract
from spider._builder import _operation_anchor
from spider._graph import GRAPH_FORMAT, _canonicalize_graph, _source_manifest
from spider.errors import classify_compile_error
from spider.extract import ExtractError, _error_text, _recover_import_alias, _solidity_import_aliases, to_dot
from spider.functions import function_samples, type_index

FIXTURES = Path(__file__).parent / "fixtures"
extract_module = importlib.import_module("spider.extract")


def checked(graph: dict) -> dict:
    """Assert the structural contract every CPG must satisfy, then return it."""
    nodes, links, meta = graph["nodes"], graph["links"], graph["graph"]
    ids = {node["id"] for node in nodes}
    assert len(ids) == len(nodes)
    assert [node["order"] for node in nodes] == list(range(len(nodes)))
    assert all(edge["source"] in ids and edge["target"] in ids for edge in links)
    assert all(edge["callsite"] in ids for edge in links if "callsite" in edge)
    assert meta["node_types"] == sorted({node["label"] for node in nodes})
    assert meta["edge_types"] == sorted({edge["label"] for edge in links})
    assert all(set(entry) == {"remapping", "origin"} for entry in meta["solc_remappings"])
    assert not any(" object at 0x" in node["name"] for node in nodes)
    assert isinstance(meta["omitted_sections"], list)
    assert all(set(entry) == {"logger", "message"} for entry in meta["slither_errors"])
    assert meta["incomplete_functions"] == sorted(set(meta["incomplete_functions"]))
    for node in nodes:
        if node["file"] is None:
            assert node["file_id"] is None
        else:
            manifest = meta["source_files"][node["file_id"]]
            assert 0 <= node["byte_start"] <= node["byte_end"] <= manifest["byte_length"]
    return graph


@lru_cache(maxsize=None)
def _cached(*parts: str) -> dict:
    remaps = [part for part in parts if "=" in part]
    path = FIXTURES.joinpath(*(part for part in parts if "=" not in part))
    return checked(extract(path, remaps or None))


def cpg(*parts: str) -> dict:
    return deepcopy(_cached(*parts))


def test_bank() -> None:
    graph = cpg("Bank.sol")
    labels = {node["label"] for node in graph["nodes"]}
    edge_labels = {edge["label"] for edge in graph["links"]}
    assert {"CONTRACT", "FUNCTION", "SOLIDITY_MODIFIER", "STATE_VARIABLE", "FUNCTION_EXIT", "BASIC_BLOCK", "INDEX_ACCESS", "BINARY_OPERATION"} <= labels
    assert {"AST", "CFG", "EVAL_ORDER", "REACHING_DEF", "STATE_READ", "STATE_WRITE", "LOW_LEVEL_CALL", "GUARD", "DOMINATE", "POST_DOMINATE"} <= edge_labels
    assert all(node["line_start"] is not None for node in graph["nodes"] if node["code"])
    assert graph["graph"]["format"] == GRAPH_FORMAT
    assert graph["graph"]["tool"] == "Spider"
    assert graph["graph"]["attribute_schema"] == "spider-attributes/1"
    assert graph["graph"]["source_anchor_schema"] == "spider-source-anchor/1"
    assert graph["graph"]["source_anchor_unit"] == "utf-8-bytes-half-open"
    assert graph["graph"]["source_files"]
    for node in graph["nodes"]:
        assert "char_start" not in node and "char_end" not in node
        if node["file"] is None:
            assert node["file_id"] is None
        else:
            manifest = graph["graph"]["source_files"][node["file_id"]]
            assert manifest["sha256"] == hashlib.sha256(Path(node["file"]).read_bytes()).hexdigest()
            assert 0 <= node["byte_start"] <= node["byte_end"] <= manifest["byte_length"]
    assert graph["graph"]["node_types"] == sorted(labels)
    assert graph["graph"]["edge_types"] == sorted(edge_labels)

    # Canonical node ranks are the positional-encoding input.  Five raw-ID and
    # input-order permutations must serialize to the exact same canonical graph.
    canonical_graph = deepcopy(graph)
    for seed in range(177, 182):
        rng = random.Random(seed)
        permuted = deepcopy(graph)
        remap = {node["id"]: f"raw_{index}_{seed}" for index, node in enumerate(permuted["nodes"])}
        for node in permuted["nodes"]:
            node["id"] = remap[node["id"]]
        for edge in permuted["links"]:
            edge["source"] = remap[edge["source"]]
            edge["target"] = remap[edge["target"]]
            if edge.get("callsite") in remap:
                edge["callsite"] = remap[edge["callsite"]]
        rng.shuffle(permuted["nodes"])
        rng.shuffle(permuted["links"])
        _canonicalize_graph(permuted)
        assert permuted == canonical_graph


def test_cross_contract_project() -> None:
    project = cpg("cross", "Vault.sol")
    assert project["graph"]["scope"] == "project"
    project_nodes = {node["id"]: node for node in project["nodes"]}
    project_edges = project["links"]
    assert {"EXTERNAL_CALL", "XCFG_CALL", "XCFG_RETURN", "ARGUMENT_TO_PARAMETER", "RETURN_VALUE", "RETURN_TO_CALLER", "CALL_READS_STATE", "CALL_WRITES_STATE"} <= {edge["label"] for edge in project_edges}
    assert all(
        project_nodes[edge["source"]].get("contract_name") == "Vault"
        and project_nodes[edge["target"]].get("contract_name") == "Treasury"
        for edge in project_edges
        if edge["label"] in {"EXTERNAL_CALL", "CALL_READS_STATE", "CALL_WRITES_STATE"}
    )
    assert any(
        edge["label"] == "RETURN_TO_CALLER"
        and project_nodes[edge["source"]].get("contract_name") == "Treasury"
        and project_nodes[edge["target"]].get("contract_name") == "Vault"
        for edge in project_edges
    )
    assert len({node["file"] for node in project["nodes"] if node["file"]}) == 2
    assert len(project["graph"]["source_files"]) == 2


def test_directory_project() -> None:
    directory = FIXTURES / "project"
    directory_graph = cpg("project")
    assert directory_graph["graph"]["input_kind"] == "directory"
    assert directory_graph["graph"]["scope"] == "project"
    assert directory_graph["graph"]["source"] == directory.resolve().as_posix()
    assert directory_graph["graph"]["input_sources"] == sorted(directory_graph["graph"]["input_sources"])
    assert len(directory_graph["graph"]["input_sources"]) == 4
    assert len(directory_graph["graph"]["source_files"]) == 4
    directory_nodes = {node["id"]: node for node in directory_graph["nodes"]}
    assert {"Ledger", "Vault", "Standalone"} <= {node["name"] for node in directory_nodes.values() if node["label"] == "CONTRACT"}
    assert any(
        edge["label"] == "EXTERNAL_CALL"
        and directory_nodes[edge["source"]].get("contract_name") == "Vault"
        and directory_nodes[edge["target"]].get("contract_name") == "Ledger"
        for edge in directory_graph["links"]
    )
    assert any(edge["label"] == "XCFG_CALL" for edge in directory_graph["links"])
    assert any(
        edge["label"] == "LIBRARY_CALL"
        and directory_nodes[edge["source"]].get("contract_name") == "UsesStaticLibrary"
        and directory_nodes[edge["target"]].get("contract_name") == "StaticLibrary"
        for edge in directory_graph["links"]
    )
    assert directory_graph == checked(extract(directory))


def test_duplicate_names() -> None:
    duplicate_graph = cpg("duplicate")
    shared = [node for node in duplicate_graph["nodes"] if node["label"] in {"CONTRACT", "INTERFACE"} and node["name"] == "Shared"]
    assert len(shared) == 2
    assert {node["has_inline_assembly"] for node in shared} == {False, True}


def test_remapped_project() -> None:
    remapped_graph = cpg("remapped_project", "@dep/=node_modules/@dep/")
    assert len(remapped_graph["graph"]["input_sources"]) == 1
    assert len(remapped_graph["graph"]["source_files"]) == 2
    target = (FIXTURES / "remapped_project" / "node_modules" / "@dep").resolve().as_posix()
    assert remapped_graph["graph"]["solc_remappings"] == [{"remapping": f"@dep/={target}/", "origin": "cli"}]
    assert cpg("Bank.sol")["graph"]["solc_remappings"] == []
    assert {node["name"] for node in remapped_graph["nodes"] if node["label"] in {"CONTRACT", "LIBRARY"}} == {"App", "Math"}


def test_windows_path() -> None:
    windows_path = cpg("WindowsPath.sol")
    assert windows_path["graph"]["solc_version"] == "0.8.11"



def _contract_names(graph: dict) -> set[str]:
    return {node["name"] for node in graph["nodes"] if node["label"] == "CONTRACT"}


def test_repeated_compatible_pragmas_compile_whole() -> None:
    graph = cpg("sections", "Flattened.sol")
    assert _contract_names(graph) == {"Safe", "Later"}
    assert graph["graph"]["omitted_sections"] == []


def test_conflicting_pragmas_fail_unless_first_section() -> None:
    main = FIXTURES / "sections" / "Main.sol"
    with pytest.raises(ExtractError, match=r"\(the pragmas conflict\):\n  line 1: pragma solidity 0\.4\.25;\n  line 4: pragma solidity \^0\.5\.0;") as raised:
        extract(main)
    assert raised.value.attempts == []
    graph = checked(extract(main, first_section=True))
    # The first section still resolves its relative import from the original directory.
    assert _contract_names(graph) == {"Helper", "Main"}
    assert [entry["path"] for entry in graph["graph"]["source_files"]] == [main.with_name("Helper.sol").as_posix(), main.as_posix()]
    assert graph["graph"]["omitted_sections"] == [{"file": main.as_posix(), "line_start": 4, "line_end": 7, "pragma": "^0.5.0"}]
    main_node = next(node for node in graph["nodes"] if node["label"] == "CONTRACT" and node["name"] == "Main")
    assert main_node["file"] == main.as_posix() and main_node["line_start"] == 3


def test_delegate() -> None:
    delegate = cpg("Delegate.sol")
    assert "DELEGATECALL" in {edge["label"] for edge in delegate["links"]}
    assert "DYNAMIC_DELEGATECALL" in {edge["label"] for edge in delegate["links"]}


def test_callback() -> None:
    callback = cpg("Callback.sol")
    callback_nodes = {node["id"]: node["label"] for node in callback["nodes"]}
    callback_edges = callback["links"]
    assert sum(edge["label"] == "XCFG_CALL" for edge in callback_edges) == 2
    assert all(callback_nodes[edge["source"]] == "CALL" and callback_nodes[edge["target"]] == "FUNCTION_ENTRY" and edge.get("callsite") == edge["source"] for edge in callback_edges if edge["label"] == "XCFG_CALL")
    assert all(callback_nodes[edge["source"]] == "FUNCTION_EXIT" and edge.get("callsite") for edge in callback_edges if edge["label"] == "XCFG_RETURN")
    assert any(edge["label"] == "CALL_WRITES_STATE" and edge.get("transitive") is True for edge in callback_edges)


def test_bank_modifier_overlay() -> None:
    graph = cpg("Bank.sol")
    bank_modifier_edges = [edge for edge in graph["links"] if edge["label"] in {"MODIFIER_ENTER", "MODIFIER_BODY", "MODIFIER_EXIT", "MODIFIER_RETURN"}]
    assert {edge["label"] for edge in bank_modifier_edges} == {"MODIFIER_ENTER", "MODIFIER_BODY", "MODIFIER_EXIT", "MODIFIER_RETURN"}


def test_two_modifiers() -> None:
    two_modifiers = cpg("TwoModifiers.sol")
    two_modifier_nodes = {node["id"]: node for node in two_modifiers["nodes"]}
    assert not any(edge["label"].startswith("XCFG_") and two_modifier_nodes[edge["source"]]["label"] == "MODIFIER_INVOCATION" for edge in two_modifiers["links"])


def test_constant_flow() -> None:
    constant_flow = cpg("ConstantFlow.sol")
    assert sum(node["label"] == "ENUM_MEMBER" for node in constant_flow["nodes"]) == 2
    assert "CONSTANT_VALUE" not in {edge["label"] for edge in constant_flow["links"]}


def test_value_call() -> None:
    value_call = cpg("ValueCall.sol")
    assert "CALL_VALUE" in {edge["label"] for edge in value_call["links"]}


def test_control() -> None:
    control = cpg("Control.sol")
    control_edges = [edge for edge in control["links"] if edge["label"] == "REACHING_DEF"]
    assert "CDG" in {edge["label"] for edge in control["links"]}
    assert {"TRUE_BRANCH", "FALSE_BRANCH"} <= {edge["label"] for edge in control["links"]}
    assert control_edges and all(edge.get("variable") for edge in control_edges)
    assert "OPERATION" not in {node["label"] for node in control["nodes"]}
    empty_blocks = {
        node["id"]
        for node in control["nodes"]
        if node["label"] in {"BASIC_BLOCK", "CONTROL_STRUCTURE", "MODIFIER_PLACEHOLDER"}
        and not any(edge["label"] == "AST" and edge["source"] == node["id"] for edge in control["links"])
    }
    assert empty_blocks and all(any(edge["label"] == "EVAL_ORDER" and edge["source"] == block for edge in control["links"]) for block in empty_blocks)
    assert control == checked(extract(FIXTURES / "Control.sol"))


def test_semantics() -> None:
    semantics = cpg("SoliditySemantics.sol")
    semantics_nodes = {node["id"]: node for node in semantics["nodes"]}
    semantics_edges = semantics["links"]
    semantics_edge_labels = {edge["label"] for edge in semantics_edges}
    assert {"APPLIES_MODIFIER", "MODIFIER_CALL", "ARGUMENT_TO_PARAMETER", "ETHER_SEND", "ETHER_TRANSFER", "STATE_WRITE", "MEMBER_ACCESS"} <= semantics_edge_labels | {node["label"] for node in semantics["nodes"]}
    assert sum(edge["label"] == "ARGUMENT_TO_PARAMETER" for edge in semantics_edges) == 2
    assert sum(edge["label"] in {"ETHER_SEND", "ETHER_TRANSFER"} for edge in semantics_edges) == 2
    assert sum(edge["label"] == "CALL_VALUE" for edge in semantics_edges) >= 2
    assert {"INDEX_BASE", "INDEX_KEY", "MEMBER_BASE", "MEMBER_FIELD", "VALUE_TO_ARGUMENT"} <= semantics_edge_labels
    member_access = next(node_id for node_id, node in semantics_nodes.items() if node["label"] == "MEMBER_ACCESS")
    member_base = next(edge["target"] for edge in semantics_edges if edge["label"] == "MEMBER_BASE" and edge["source"] == member_access)
    assert semantics_nodes[member_base]["label"] == "INDEX_ACCESS"
    assert all(
        semantics_nodes[edge["source"]].get("operation_type") is not None
        for edge in semantics_edges
        if edge["label"] == "VALUE_TO_ARGUMENT"
    )
    assert "INDEX_BASE" in to_dot(semantics, representation="ddg")
    assert "MEMBER_BASE" not in to_dot(semantics, representation="cfg")
    assert "XCFG_CALL" in to_dot(semantics, representation="calls")
    assert not any(edge["label"] == "CONSTANT_VALUE" for edge in semantics_edges)
    internal_call = next(edge["source"] for edge in semantics_edges if edge["label"] == "INTERNAL_CALL" and semantics_nodes[edge["target"]]["name"].startswith("positive("))
    callee = next(edge["target"] for edge in semantics_edges if edge["label"] == "INTERNAL_CALL" and edge["source"] == internal_call)
    callee_exit = next(edge["target"] for edge in semantics_edges if edge["label"] == "CONTAINS" and edge["source"] == callee and semantics_nodes[edge["target"]]["label"] == "FUNCTION_EXIT")
    continuation = {edge["target"] for edge in semantics_edges if edge["label"] == "EVAL_ORDER" and edge["source"] == internal_call}
    assert continuation == {edge["target"] for edge in semantics_edges if edge["label"] == "XCFG_RETURN" and edge["source"] == callee_exit and edge.get("callsite") == internal_call}


def test_multiple_placeholders() -> None:
    multiple_placeholders = cpg("UnusedMultiPlaceholder.sol")
    multiple_nodes = {node["id"]: node for node in multiple_placeholders["nodes"]}
    touched = next(node_id for node_id, node in multiple_nodes.items() if node["label"] == "FUNCTION" and node["name"].startswith("touched("))
    multiple_overlay = [edge for edge in multiple_placeholders["links"] if edge.get("callsite") == touched]
    assert sum(edge["label"] == "MODIFIER_BODY" for edge in multiple_overlay) == 2
    assert sum(edge["label"] == "MODIFIER_EXIT" for edge in multiple_overlay) == 2


def test_checked_low_level() -> None:
    checked_call = cpg("CheckedLowLevel.sol")
    checked_nodes = {node["id"]: node for node in checked_call["nodes"]}
    checks = [edge for edge in checked_call["links"] if edge["label"] == "CHECKS_RETURN"]
    assert {(edge.get("via"), edge.get("branch")) for edge in checks} == {("guard", None), ("branch", "TRUE_BRANCH")}
    assert all("unguarded" not in checked_nodes[edge["source"]].get("function_name", "") for edge in checks)


def test_try_and_assembly() -> None:
    try_assembly = cpg("TryAssembly.sol")
    try_nodes = {node["id"]: node for node in try_assembly["nodes"]}
    assert {"TRY", "CATCH"} <= {node["label"] for node in try_nodes.values()}
    assert sum(edge["label"] == "TRY_FAILURE" for edge in try_assembly["links"]) == 2
    assert sum(edge["label"] == "TRY_SUCCESS" for edge in try_assembly["links"]) == 1
    assert try_assembly["graph"]["has_inline_assembly"]
    assert next(node for node in try_nodes.values() if node["label"] == "FUNCTION" and node.get("function_name") == "rawCall")["has_inline_assembly"]
    assert not next(node for node in try_nodes.values() if node["label"] == "FUNCTION" and node.get("function_name") == "checkedTry")["has_inline_assembly"]


def test_tuple_call() -> None:
    tuple_call = cpg("TupleCall.sol")
    tuple_nodes = {node["id"]: node for node in tuple_call["nodes"]}
    assert any(edge["label"] == "LOW_LEVEL_CALL" for edge in tuple_call["links"])
    assert any(edge["label"] == "CHECKS_RETURN" for edge in tuple_call["links"])
    assert any(node["label"] == "ASSIGNMENT" and "success(bool)" in node["name"] for node in tuple_nodes.values())
    assert tuple_call["graph"]["slither_version"] == "0.11.5"
    assert tuple_call["graph"]["solc_select_version"] == "1.2.0"


def test_attributes() -> None:
    attributes = cpg("Attributes.sol")
    attribute_nodes = attributes["nodes"]
    limit = next(node for node in attribute_nodes if node["label"] == "STATE_VARIABLE" and node["name"] == "LIMIT")
    owner = next(node for node in attribute_nodes if node["label"] == "STATE_VARIABLE" and node["name"] == "owner")
    queues = next(node for node in attribute_nodes if node["label"] == "STATE_VARIABLE" and node["name"] == "queues")
    assert (limit["type_family"], limit["type_signedness"], limit["type_bit_width"], limit["is_constant"]) == ("integer", "unsigned", 128, True)
    assert (owner["type_family"], owner["type_bit_width"], owner["is_immutable"]) == ("address", 160, True)
    assert (queues["type_family"], queues["data_location"], queues["container_depth"]) == ("mapping", "storage", 2)
    base_update = next(node for node in attribute_nodes if node["label"] == "FUNCTION" and node["contract_name"] == "AttributeBase")
    child_update = next(node for node in attribute_nodes if node["label"] == "FUNCTION" and node["contract_name"] == "Attributes" and node["function_name"] == "update")
    assert base_update["visibility"] == "external" and child_update["visibility"] == "external"
    assert "visibility" in attributes["graph"]["learnable_attribute_keys"]
    assert base_update["is_virtual"] and not base_update["is_override"]
    assert child_update["is_override"] and not child_update["is_virtual"]
    values = [node for node in attribute_nodes if node["label"] == "PARAMETER" and node["name"] == "values"]
    assert values and all(node["data_location"] == "calldata" for node in values)
    arithmetic = [node for node in attribute_nodes if node["label"] == "BINARY_OPERATION" and node.get("operator_symbol") == "+"]
    assert {node["arithmetic_regime"] for node in arithmetic} == {"checked", "unchecked"}

def test_source_manifest_preserves_case_distinct_units(tmp_path: Path) -> None:
    files = {str(tmp_path / "DODO.sol"): b"contract DODO {}", str(tmp_path / "dodo.sol"): b"contract dodo {}"}
    manifest = _source_manifest(files)
    assert [Path(item["path"]).name for item in manifest] == ["DODO.sol", "dodo.sol"]


def test_solc_numeric_import_alias_recovery_uses_source_tokens(tmp_path: Path) -> None:
    source_path = tmp_path / "App.sol"
    source_path.write_text(
        'string constant TEXT = "import {Fake as Bad} from \'fake.sol\';";\n'
        "/* import {Wrong as AlsoWrong} from 'wrong.sol'; */\n"
        "import {\n  Foo as Bar,\n  Baz\n} from \"./dep.sol\";\n",
        encoding="utf-8",
    )
    assert _solidity_import_aliases(source_path.read_text(encoding="utf-8")) == [("./dep.sol", [("Foo", "Bar"), ("Baz", "Baz")])]
    scope = SimpleNamespace(filename=SimpleNamespace(absolute=source_path, used="contracts/App.sol"))
    directive = SimpleNamespace(_filename=Path("contracts/dep.sol"))
    assert _recover_import_alias("Bar", directive, scope) == "Foo"


def test_numeric_import_alias_without_local_name_is_left_unresolved(monkeypatch) -> None:
    captured = []
    monkeypatch.setattr(extract_module, "_slither_import_aliases", lambda aliases, directive, scope: captured.append(aliases))
    extract_module._handle_import_aliases_with_recovery(
        [{"foreign": 12, "local": None}],
        SimpleNamespace(),
        SimpleNamespace(),
    )
    assert captured == [[{"foreign": 12, "local": None}]]


def test_fixed_array_storage_size_accepts_hex_literal() -> None:
    array_type = ArrayType(ElementaryType("uint256"), Literal("0x100", ElementaryType("uint256")))
    assert array_type.storage_size == (32 * 256, True)


def test_constant_state_initializer_ternary_is_folded(tmp_path: Path) -> None:
    source = tmp_path / "ConstantTernary.sol"
    source.write_text(
        """pragma solidity 0.6.12;
contract ConstantTernary {
    enum Network { Mainnet, Kovan }
    Network constant NETWORK = Network.Mainnet;
    bool constant ENABLED = true;
    uint256 constant ENABLED_VALUE = ENABLED ? 1 : 2;
    address constant TOKEN = NETWORK == Network.Mainnet
        ? 0x1111111111111111111111111111111111111111
        : 0x2222222222222222222222222222222222222222;
    address constant KOVAN_TOKEN = NETWORK == Network.Kovan
        ? 0x3333333333333333333333333333333333333333
        : 0x4444444444444444444444444444444444444444;

    function token() external pure returns (address) {
        return TOKEN;
    }
}
""",
        encoding="utf-8",
    )
    graph = checked(extract(source))
    assert any(node["label"] == "STATE_INITIALIZER" for node in graph["nodes"])
    assert any(node["label"] == "ASSIGNMENT" and "TOKEN" in node["name"] for node in graph["nodes"])
    expected = str(int("44" * 20, 16))
    assert any(node["label"] == "LITERAL" and node.get("value") == expected for node in graph["nodes"])
    assert any(node["label"] == "LITERAL" and node.get("value") == "1" for node in graph["nodes"])


def test_operation_anchor_uses_expression_span_when_cfg_span_is_missing() -> None:
    mapping = SimpleNamespace(filename=SimpleNamespace(absolute="legacy.sol"), start=0)
    expression = SimpleNamespace(source_mapping=mapping)
    operation = SimpleNamespace(source_mapping=None, expression=expression)
    node = SimpleNamespace(source_mapping=None)

    assert _operation_anchor(operation, node) == (expression, "expression_fallback")



def test_function_samples_match_cgp_tuning_layout() -> None:
    samples = function_samples(cpg("Bank.sol"))
    assert [(sample["kind"], sample["function"]) for sample in samples] == [("SOLIDITY_MODIFIER", "onlyOwner()"), ("FUNCTION", "deposit()"), ("FUNCTION", "withdraw(uint256)")]
    for sample in samples:
        graph = sample["graph"]
        nodes, links = graph["nodes"], graph["links"]
        assert graph["directed"] and graph["multigraph"] and graph["edges"] is links
        assert [node["id"] for node in nodes] == [str(index) for index in range(len(nodes))]
        assert all(set(node) == {"id", "label", "CODE"} for node in nodes)
        assert all(set(edge) == {"source", "target", "key", "label"} for edge in links)
        assert nodes[0]["label"] == sample["kind"] and sample["func"] == nodes[0]["CODE"]
        assert {edge["source"] for edge in links} | {edge["target"] for edge in links} <= {node["id"] for node in nodes}
        pairs: dict = {}
        for edge in links:
            assert edge["key"] == pairs.get((edge["source"], edge["target"]), 0)
            pairs[edge["source"], edge["target"]] = edge["key"] + 1
    withdraw = samples[2]["graph"]
    labels = {node["label"] for node in withdraw["nodes"]}
    assert {"FUNCTION", "PARAMETER", "CALL", "STATE_VARIABLE", "BUILTIN_VARIABLE", "MODIFIER_INVOCATION"} <= labels
    assert not labels & {"CONTRACT", "SOLIDITY_MODIFIER"}
    assert {"AST", "CFG", "REACHING_DEF", "LOW_LEVEL_CALL", "STATE_WRITE"} <= {edge["label"] for edge in withdraw["links"]}
    assert "msg.sender" in {node["CODE"] for node in withdraw["nodes"] if node["label"] == "BUILTIN_VARIABLE"}


def test_function_samples_drop_interprocedural_edges() -> None:
    samples = {sample["function"]: sample for sample in function_samples(cpg("cross", "Vault.sol"))}
    assert set(samples) == {"constructor(Treasury)", "forward(uint256)", "record(uint256)"}
    forward = {edge["label"] for edge in samples["forward(uint256)"]["graph"]["links"]}
    assert "EXTERNAL_CALL" not in forward and "XCFG_CALL" not in forward
    assert type_index(["CFG", "AST", "CFG"]) == {"AST": 0, "CFG": 1}



def test_function_samples_cover_every_solidity_function_kind() -> None:
    graph = cpg("FunctionKinds.sol")
    samples = function_samples(graph)
    kinds = {(sample["kind"], sample["contract"], sample["function"]) for sample in samples}
    assert {
        ("FUNCTION", None, "add(Amount,Amount)"),
        ("FUNCTION", None, "freeHelper(uint256)"),
        ("FUNCTION", "IKinds", "external_()"),
        ("FUNCTION", "MathLib", "twice(uint256)"),
        ("FUNCTION", "Base", "hook()"),
        ("SOLIDITY_MODIFIER", "Base", "guarded()"),
        ("SOLIDITY_MODIFIER", "FunctionKinds", "guarded()"),
        ("CONSTRUCTOR", "FunctionKinds", "constructor()"),
        ("RECEIVE", "FunctionKinds", "receive()"),
        ("FALLBACK", "FunctionKinds", "fallback()"),
        ("FUNCTION", "FunctionKinds", "overloaded(uint256)"),
        ("FUNCTION", "FunctionKinds", "overloaded(uint256,uint256)"),
        ("FUNCTION", "FunctionKinds", "viewer()"),
        ("FUNCTION", "FunctionKinds", "guardedCall(IKinds)"),
        ("STATE_INITIALIZER", "FunctionKinds", "slitherConstructorVariables()"),
    } <= kinds
    assert all(sample["line_start"] and sample["func"] for sample in samples)
    nodes = {node["id"]: node for node in graph["nodes"]}
    free_calls = {nodes[edge["target"]]["name"] for edge in graph["links"] if edge["label"] == "INTERNAL_CALL" and nodes[edge["target"]].get("contract_name") is None}
    assert free_calls == {"add(Amount,Amount)", "freeHelper(uint256)"}


def test_legacy_solc_keeps_source_anchors() -> None:
    graph = cpg("LegacyFunctionKinds.sol")
    assert graph["graph"]["solc_version"] == "0.4.9"
    assert "missing" not in graph["graph"]["source_mapping_coverage"]
    samples = function_samples(graph)
    assert [(sample["kind"], sample["line_start"]) for sample in samples if sample["kind"] != "STATE_INITIALIZER"] == [
        ("CONSTRUCTOR", 7), ("SOLIDITY_MODIFIER", 11), ("FALLBACK", 16), ("FUNCTION", 20), ("FUNCTION", 24)
    ]


def test_address_balance_read_has_a_stable_type() -> None:
    names = {node["name"] for node in cpg("AddressBalance.sol")["nodes"] if node["label"] == "BINARY_OPERATION"}
    assert names == {"TMP_0(uint256) = REF_0 - reserved"}


def test_array_length_constant_arithmetic_is_folded() -> None:
    graph = cpg("ArrayLengthArithmetic.sol")
    assert graph["graph"]["solc_version"] == "0.4.25"
    assert [(node["name"], node["solidity_type"]) for node in graph["nodes"] if node["label"] == "STATE_VARIABLE"] == [("rules", "uint256[21]")]
    assert graph["graph"]["slither_errors"] == [] and graph["graph"]["incomplete_functions"] == []


def test_unfoldable_array_length_failure_names_the_expression(monkeypatch) -> None:
    # Without the literal-type shim, Slither cannot fold the length; the error must still say why.
    monkeypatch.setattr(extract_module._slither_expression_parsing, "parse_expression", extract_module._parse_expression)
    with pytest.raises(ExtractError) as raised:
        extract(FIXTURES / "ArrayLengthArithmetic.sol")
    message = str(raised.value)
    assert message.startswith("NotConstant: array length `20 + 1` is not a compile-time constant at ")
    assert "ArrayLengthArithmetic.sol#4" in message.splitlines()[0]


def test_error_text_names_exceptions_without_message() -> None:
    try:
        raise RuntimeError()
    except RuntimeError as error:
        text = _error_text(error)
    assert text.startswith("RuntimeError (no message) raised at ") and "test_error_text_names_exceptions_without_message" in text
    assert _error_text(ValueError("bad length")) == "ValueError: bad length"


def test_push_result_feeds_using_for_call() -> None:
    graph = cpg("PushResult.sol")
    assert graph["graph"]["slither_errors"] == [] and graph["graph"]["incomplete_functions"] == []
    nodes = {node["id"]: node for node in graph["nodes"]}
    push_nodes = [node for node in graph["nodes"] if node.get("function_name") == "push" and node.get("contract_name") == "EggStorage"]
    calls = [node for node in push_nodes if node["label"] == "CALL"]
    assert [node["name"].split(", arguments")[0] for node in calls] == ["TMP_3(uint256) = LIBRARY_CALL, dest:SafeMath, function:SafeMath.sub(uint256,uint256)"]
    (result,) = [node for node in push_nodes if node["label"] == "ASSIGNMENT" and node["name"] == "TMP_2(uint256) := TMP_5(uint256)"]
    assert {(edge["label"], nodes[edge["source"]]["name"]) for edge in graph["links"] if edge["target"] == result["id"] and edge["label"] == "REACHING_DEF"} == {("REACHING_DEF", "TMP_5(uint256) = TMP_4 + 1")}
    assert any(edge["label"] == "REACHING_DEF" and edge["source"] == result["id"] and edge["target"] == calls[0]["id"] for edge in graph["links"])
    assert any(edge["label"] == "LIBRARY_CALL" and edge["source"] == calls[0]["id"] and nodes[edge["target"]]["name"] == "sub(uint256,uint256)" for edge in graph["links"])


def test_slither_ir_failure_is_reported_and_strict_rejects_it(monkeypatch) -> None:
    # Restore Slither's push lowering to reproduce its logged-and-skipped IR failure.
    monkeypatch.setattr(extract_module._slither_convert, "convert_to_push", extract_module._convert_to_push)
    handlers = list(logging.getLogger().handlers)
    graph = checked(extract(FIXTURES / "PushResult.sol"))
    assert logging.getLogger().handlers == handlers
    meta = graph["graph"]
    assert meta["incomplete_functions"] == ["EggStorage.push(uint256[2],uint8)"]
    source = meta["source_files"][0]["path"]
    assert meta["slither_errors"] == [
        {
            "logger": "ContractSolcParsing",
            "message": f"Impossible to generate IR for EggStorage.push ({source}#19-22):\n 'NoneType' object has no attribute 'parameters'",
        }
    ]
    assert not [node for node in graph["nodes"] if node["label"] == "CALL" and node.get("function_name") == "push"]
    with pytest.raises(ExtractError) as raised:
        extract(FIXTURES / "PushResult.sol", strict=True)
    assert raised.value.attempts[-1] == ("0.4.25", "", "incomplete")
    assert classify_compile_error(str(raised.value)) == "incomplete"
    assert "EggStorage.push(uint256[2],uint8)" in str(raised.value)


def test_constant_initializer_calling_a_function_is_parsed() -> None:
    graph = cpg("ConstantCallInitializer.sol")
    assert graph["graph"]["slither_errors"] == [] and graph["graph"]["incomplete_functions"] == []
    nodes = {node["id"]: node for node in graph["nodes"]}
    initializer = [node for node in graph["nodes"] if node.get("contract_name") == "Token" and node.get("function_name") == "slitherConstructorConstantVariables"]
    assert {node["label"] for node in initializer} >= {"STATE_INITIALIZER", "CALL", "ASSIGNMENT"}
    (call,) = [node for node in initializer if node["label"] == "CALL"]
    assert any(edge["label"] == "INTERNAL_CALL" and edge["source"] == call["id"] and nodes[edge["target"]]["name"] == "decimals()" for edge in graph["links"])
    assert any(node["label"] == "ASSIGNMENT" and node["name"].startswith("INITIAL_SUPPLY(uint256) := ") for node in initializer)
