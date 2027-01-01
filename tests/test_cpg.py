import importlib
import random
from collections import Counter
from copy import deepcopy
from functools import lru_cache
from pathlib import Path

import pytest

from spider import extract
from spider._graph import GRAPH_FORMAT, _canonicalize_graph
from spider.errors import classify_compile_error
from spider.extract import ExtractError
from spider.functions import function_samples

FIXTURES = Path(__file__).parent / "fixtures"
extract_module = importlib.import_module("spider.extract")


def checked(graph: dict) -> dict:
    """Assert the structural contract every CPG must satisfy, then return it."""
    nodes, links, meta = graph["nodes"], graph["links"], graph["graph"]
    ids = {node["id"] for node in nodes}
    assert len(ids) == len(nodes) and [node["order"] for node in nodes] == list(range(len(nodes)))
    assert all(edge["source"] in ids and edge["target"] in ids and edge.get("callsite", edge["source"]) in ids for edge in links)
    assert meta["node_types"] == sorted({node["label"] for node in nodes}) and meta["edge_types"] == sorted({edge["label"] for edge in links})
    assert meta["format"] == GRAPH_FORMAT and isinstance(meta["omitted_sections"], list) and "missing" not in meta["source_mapping_coverage"]
    assert all(set(entry) == {"remapping", "origin"} for entry in meta["solc_remappings"]) and all(set(entry) == {"logger", "message"} for entry in meta["slither_errors"])
    assert not any(" object at 0x" in node["name"] for node in nodes)
    assert all(0 <= node["byte_start"] <= node["byte_end"] <= meta["source_files"][node["file_id"]]["byte_length"] for node in nodes if node["file"] is not None)
    return graph


@lru_cache(maxsize=None)
def cpg(*parts: str) -> dict:
    """Extract a fixture once per session; callers must not mutate the result."""
    remaps = [part for part in parts if "=" in part]
    return checked(extract(FIXTURES.joinpath(*(part for part in parts if "=" not in part)), remaps or None))


# Per fixture: labels present (nodes or edges), labels absent, exact label counts, (label, name) nodes, metadata.
EXPECTED = {
    ("Bank.sol",): {
        "has": {"SOLIDITY_MODIFIER", "INDEX_ACCESS", "EVAL_ORDER", "REACHING_DEF", "STATE_READ", "STATE_WRITE", "LOW_LEVEL_CALL", "GUARD", "DOMINATE", "POST_DOMINATE", "MODIFIER_ENTER", "MODIFIER_BODY", "MODIFIER_EXIT", "MODIFIER_RETURN"},
        "meta": {"tool": "Spider", "source_anchor_unit": "utf-8-bytes-half-open", "solc_remappings": [], "slither_errors": [], "incomplete_functions": []},
    },
    ("Delegate.sol",): {"has": {"DELEGATECALL", "DYNAMIC_DELEGATECALL"}},
    ("Callback.sol",): {"count": {"XCFG_CALL": 2}},
    ("ConstantFlow.sol",): {"absent": {"CONSTANT_VALUE"}, "count": {"ENUM_MEMBER": 2}},
    ("ValueCall.sol",): {"has": {"CALL_VALUE"}},
    ("Control.sol",): {"has": {"CDG", "TRUE_BRANCH", "FALSE_BRANCH"}, "absent": {"OPERATION"}},
    ("SoliditySemantics.sol",): {
        "has": {"APPLIES_MODIFIER", "MODIFIER_CALL", "MEMBER_ACCESS", "INDEX_BASE", "INDEX_KEY", "MEMBER_BASE", "MEMBER_FIELD", "VALUE_TO_ARGUMENT"},
        "absent": {"CONSTANT_VALUE"},
        "count": {"ARGUMENT_TO_PARAMETER": 2, "ETHER_SEND": 1, "ETHER_TRANSFER": 1},
    },
    ("TryAssembly.sol",): {"has": {"TRY", "CATCH"}, "count": {"TRY_FAILURE": 2, "TRY_SUCCESS": 1}, "meta": {"has_inline_assembly": True}},
    ("TupleCall.sol",): {"has": {"LOW_LEVEL_CALL", "CHECKS_RETURN"}, "meta": {"slither_version": "0.11.5", "solc_select_version": "1.2.0"}},
    ("WindowsPath.sol",): {"meta": {"solc_version": "0.8.11"}},
    ("AddressBalance.sol",): {"names": {("BINARY_OPERATION", "TMP_0(uint256) = REF_0 - reserved")}},
    ("ArrayLengthArithmetic.sol",): {"names": {("STATE_VARIABLE", "rules")}, "meta": {"solc_version": "0.4.25", "incomplete_functions": []}},
    ("PushResult.sol",): {"names": {("ASSIGNMENT", "TMP_2(uint256) := TMP_5(uint256)")}, "meta": {"slither_errors": [], "incomplete_functions": []}},
    ("LegacyFunctionKinds.sol",): {"meta": {"solc_version": "0.4.9"}},
    ("ConstantCallInitializer.sol",): {"has": {"INTERNAL_CALL"}, "count": {"STATE_INITIALIZER": 1}},
    ("duplicate",): {"count": {"CONTRACT": 1, "INTERFACE": 1}},
    ("sections", "Flattened.sol"): {"names": {("CONTRACT", "Safe"), ("CONTRACT", "Later")}, "meta": {"omitted_sections": []}},
    ("cross", "Vault.sol"): {"has": {"EXTERNAL_CALL", "XCFG_CALL", "XCFG_RETURN", "RETURN_VALUE", "RETURN_TO_CALLER", "CALL_READS_STATE", "CALL_WRITES_STATE"}, "meta": {"scope": "project"}},
    ("project",): {"has": {"EXTERNAL_CALL", "XCFG_CALL", "LIBRARY_CALL"}, "names": {("CONTRACT", "Ledger"), ("CONTRACT", "Standalone")}, "meta": {"input_kind": "directory"}},
    ("remapped_project", "@dep/=node_modules/@dep/"): {"names": {("CONTRACT", "App"), ("LIBRARY", "Math")}},
}


@pytest.mark.parametrize("parts", EXPECTED, ids="/".join)
def test_fixture_content(parts: tuple[str, ...]) -> None:
    graph, expected = cpg(*parts), EXPECTED[parts]
    labels = Counter(node["label"] for node in graph["nodes"]) + Counter(edge["label"] for edge in graph["links"])
    assert expected.get("has", set()) <= set(labels) and not expected.get("absent", set()) & set(labels)
    assert {label: labels[label] for label in expected.get("count", {})} == expected.get("count", {})
    assert expected.get("names", set()) <= {(node["label"], node["name"]) for node in graph["nodes"]}
    assert {key: graph["graph"][key] for key in expected.get("meta", {})} == expected.get("meta", {})


def _index(graph: dict) -> tuple[dict, list]:
    return {node["id"]: node for node in graph["nodes"]}, graph["links"]


def test_canonical_order_ignores_input_order() -> None:
    graph = cpg("Bank.sol")
    for seed in range(3):
        rng, permuted = random.Random(seed), deepcopy(graph)
        remap = {node["id"]: f"raw_{index}_{seed}" for index, node in enumerate(permuted["nodes"])}
        for node in permuted["nodes"]:
            node["id"] = remap[node["id"]]
        for edge in permuted["links"]:
            edge.update({key: remap[edge[key]] for key in ("source", "target", "callsite") if key in edge})
        rng.shuffle(permuted["nodes"]), rng.shuffle(permuted["links"])
        _canonicalize_graph(permuted)
        assert permuted == graph
    assert graph == checked(extract(FIXTURES / "Bank.sol"))


def test_calls_return_to_their_evaluation_continuation() -> None:
    graph = cpg("SoliditySemantics.sol")
    nodes, links = _index(graph)
    call = next(edge["source"] for edge in links if edge["label"] == "INTERNAL_CALL" and nodes[edge["target"]]["name"].startswith("positive("))
    callee = next(edge["target"] for edge in links if edge["label"] == "INTERNAL_CALL" and edge["source"] == call)
    exit_ = next(edge["target"] for edge in links if edge["label"] == "CONTAINS" and edge["source"] == callee and nodes[edge["target"]]["label"] == "FUNCTION_EXIT")
    continuation = {edge["target"] for edge in links if edge["label"] == "EVAL_ORDER" and edge["source"] == call}
    assert continuation == {edge["target"] for edge in links if edge["label"] == "XCFG_RETURN" and edge["source"] == exit_ and edge.get("callsite") == call}
    member = next(node_id for node_id, node in nodes.items() if node["label"] == "MEMBER_ACCESS")
    assert nodes[next(edge["target"] for edge in links if edge["label"] == "MEMBER_BASE" and edge["source"] == member)]["label"] == "INDEX_ACCESS"
    nodes, links = _index(cpg("Callback.sol"))
    assert all(nodes[edge["source"]]["label"] == "CALL" and edge["callsite"] == edge["source"] for edge in links if edge["label"] == "XCFG_CALL")


def test_control_flow_modifiers_and_attributes() -> None:
    graph = cpg("Control.sol")
    nodes, links = _index(graph)
    assert all(edge.get("variable") for edge in links if edge["label"] == "REACHING_DEF")
    empty = {node_id for node_id, node in nodes.items() if node["label"] in {"BASIC_BLOCK", "CONTROL_STRUCTURE"} and not any(edge["label"] == "AST" and edge["source"] == node_id for edge in links)}
    assert empty and all(any(edge["label"] == "EVAL_ORDER" and edge["source"] == block for edge in links) for block in empty)
    nodes, links = _index(cpg("UnusedMultiPlaceholder.sol"))
    touched = next(node_id for node_id, node in nodes.items() if node["label"] == "FUNCTION" and node["name"].startswith("touched("))
    assert Counter(edge["label"] for edge in links if edge.get("callsite") == touched)["MODIFIER_BODY"] == 2
    nodes, links = _index(cpg("TwoModifiers.sol"))
    assert not any(edge["label"].startswith("XCFG_") and nodes[edge["source"]]["label"] == "MODIFIER_INVOCATION" for edge in links)
    nodes, links = _index(cpg("CheckedLowLevel.sol"))
    checks = [edge for edge in links if edge["label"] == "CHECKS_RETURN"]
    assert {(edge.get("via"), edge.get("branch")) for edge in checks} == {("guard", None), ("branch", "TRUE_BRANCH")}
    nodes = cpg("Attributes.sol")["nodes"]
    state = {node["name"]: node for node in nodes if node["label"] == "STATE_VARIABLE"}
    assert [state[name][key] for name, key in (("LIMIT", "type_bit_width"), ("LIMIT", "is_constant"), ("owner", "is_immutable"), ("queues", "container_depth"))] == [128, True, True, 2]
    update = {node["contract_name"]: node for node in nodes if node["label"] == "FUNCTION" and node.get("function_name") == "update"}
    assert (update["AttributeBase"]["is_virtual"], update["Attributes"]["is_override"]) == (True, True)
    assert {node["arithmetic_regime"] for node in nodes if node.get("operator_symbol") == "+"} == {"checked", "unchecked"}


def test_function_samples_match_cgp_tuning_layout() -> None:
    samples = function_samples(cpg("Bank.sol"))
    assert [(sample["kind"], sample["function"]) for sample in samples] == [("SOLIDITY_MODIFIER", "onlyOwner()"), ("FUNCTION", "deposit()"), ("FUNCTION", "withdraw(uint256)")]
    for sample in samples:
        nodes, links = sample["graph"]["nodes"], sample["graph"]["links"]
        assert sample["graph"]["edges"] is links and [node["id"] for node in nodes] == [str(index) for index in range(len(nodes))]
        assert all(set(node) == {"id", "label", "CODE"} for node in nodes) and all(set(edge) == {"source", "target", "key", "label"} for edge in links)
        assert nodes[0]["label"] == sample["kind"] and sample["func"] == nodes[0]["CODE"]
    withdraw = samples[2]["graph"]
    assert not {node["label"] for node in withdraw["nodes"]} & {"CONTRACT", "SOLIDITY_MODIFIER"}
    assert {"REACHING_DEF", "LOW_LEVEL_CALL", "STATE_WRITE"} <= {edge["label"] for edge in withdraw["links"]}
    forward = next(sample for sample in function_samples(cpg("cross", "Vault.sol")) if sample["function"] == "forward(uint256)")
    assert not {"EXTERNAL_CALL", "XCFG_CALL"} & {edge["label"] for edge in forward["graph"]["links"]}
    kinds = {(sample["kind"], sample["contract"], sample["function"]) for sample in function_samples(cpg("FunctionKinds.sol"))}
    expected = {("FUNCTION", None, "freeHelper(uint256)"), ("FUNCTION", "IKinds", "external_()"), ("FUNCTION", "MathLib", "twice(uint256)"), ("FUNCTION", "FunctionKinds", "overloaded(uint256,uint256)")}
    expected |= {(kind, "FunctionKinds", name) for kind, name in (("SOLIDITY_MODIFIER", "guarded()"), ("CONSTRUCTOR", "constructor()"), ("RECEIVE", "receive()"), ("FALLBACK", "fallback()"), ("STATE_INITIALIZER", "slitherConstructorVariables()"))}
    assert expected <= kinds
    legacy = [(sample["kind"], sample["line_start"]) for sample in function_samples(cpg("LegacyFunctionKinds.sol")) if sample["kind"] != "STATE_INITIALIZER"]
    assert legacy == [("CONSTRUCTOR", 7), ("SOLIDITY_MODIFIER", 11), ("FALLBACK", 16), ("FUNCTION", 20), ("FUNCTION", 24)]


def test_pragma_sections_and_incomplete_analysis(monkeypatch) -> None:
    main = FIXTURES / "sections" / "Main.sol"
    with pytest.raises(ExtractError, match=r"\(the pragmas conflict\):\n  line 1: pragma solidity 0\.4\.25;\n  line 4: pragma solidity \^0\.5\.0;"):
        extract(main)
    graph = checked(extract(main, first_section=True))
    assert [entry["path"] for entry in graph["graph"]["source_files"]] == [main.with_name("Helper.sol").as_posix(), main.as_posix()]
    assert graph["graph"]["omitted_sections"] == [{"file": main.as_posix(), "line_start": 4, "line_end": 7, "pragma": "^0.5.0"}]
    merged = checked(extract(main.with_name("Mixed.sol"), all_sections=True))
    assert {node["code"][:12] for node in merged["nodes"] if node["label"] == "CONTRACT"} == {"contract Old", "contract New"} and merged["graph"]["compiler_semantic_regime"] == "mixed"
    assert [(entry["line_start"], entry["status"], entry["error_class"]) for entry in merged["graph"]["sections"]] == [(1, "ok", None), (4, "ok", None), (6, "error", "undeclared")]
    assert [entry["line_start"] for entry in merged["graph"]["omitted_sections"]] == [6] and cpg("Bank.sol")["graph"]["sections"] == []
    # Slither's own push lowering drops the call result and skips the function's SlithIR.
    monkeypatch.setattr(extract_module._slither_convert, "convert_to_push", extract_module._convert_to_push)
    meta = checked(extract(FIXTURES / "PushResult.sol"))["graph"]
    assert meta["incomplete_functions"] == ["EggStorage.push(uint256[2],uint8)"]
    assert meta["slither_errors"][0]["message"].startswith(f"Impossible to generate IR for EggStorage.push ({meta['source_files'][0]['path']}#19-22)")
    with pytest.raises(ExtractError) as raised:
        extract(FIXTURES / "PushResult.sol", strict=True)
    assert raised.value.attempts[-1] == ("0.4.25", "", "incomplete") and classify_compile_error(str(raised.value)) == "incomplete"
    monkeypatch.setattr(extract_module._slither_expression_parsing, "parse_expression", extract_module._parse_expression)
    with pytest.raises(ExtractError, match=r"^NotConstant: array length `20 \+ 1` is not a compile-time constant at .*ArrayLengthArithmetic.sol#4"):
        extract(FIXTURES / "ArrayLengthArithmetic.sol")
