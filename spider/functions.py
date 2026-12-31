"""Function-level CPG samples in the CGP-Tuning / Joern node-link layout."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

# Declarations that own a body; each becomes one sample.
SAMPLE_ROOTS = frozenset({"FUNCTION", "CONSTRUCTOR", "FALLBACK", "RECEIVE", "SOLIDITY_MODIFIER", "STATE_INITIALIZER"})
# Declarations a sample never expands into: other bodies, containers, and storage.
_DECLARATIONS = SAMPLE_ROOTS | {"CONTRACT", "INTERFACE", "LIBRARY", "STATE_VARIABLE", "ENUM_MEMBER"}
# Nodes shared across bodies. A sample includes those its own nodes touch, as leaves.
_SHARED = frozenset({"STATE_VARIABLE", "BUILTIN_VARIABLE", "CALL_TARGET", "IDENTIFIER", "LITERAL", "MEMBER_NAME", "ENUM_MEMBER"})
_OWNERSHIP = frozenset({"CONTAINS", "AST"})


def function_samples(graph: dict[str, Any]) -> list[dict[str, Any]]:
    """Split a Spider CPG into one intraprocedural sample per function-like body.

    Each sample's ``graph`` is NetworkX node-link JSON whose nodes carry exactly
    ``id``, ``label`` (node type), and ``CODE``, and whose links carry exactly
    ``source``, ``target``, ``key``, and ``label`` (edge type), matching Joern
    exports consumed by CGP-Tuning. The edge list is stored under both
    ``links`` and ``edges`` so every networkx release loads it unchanged. Node ids are ``"0".."n-1"`` in Spider's
    canonical order, so positional embeddings are deterministic. Edges whose
    endpoints leave the sample (calls into other functions) are dropped.
    """
    nodes = graph["nodes"]
    by_id = {node["id"]: node for node in nodes}
    rank = {node["id"]: node["order"] for node in nodes}
    children: dict[str, list[str]] = defaultdict(list)
    neighbors: dict[str, list[str]] = defaultdict(list)
    outgoing: dict[str, list[tuple[int, dict[str, Any]]]] = defaultdict(list)
    for position, edge in enumerate(graph["links"]):
        outgoing[edge["source"]].append((position, edge))
        if edge["label"] in _OWNERSHIP:
            children[edge["source"]].append(edge["target"])
        neighbors[edge["source"]].append(edge["target"])
        neighbors[edge["target"]].append(edge["source"])

    samples = []
    for root in (node for node in nodes if node["label"] in SAMPLE_ROOTS):
        owned = {root["id"]}
        stack = [root["id"]]
        while stack:
            for child in children[stack.pop()]:
                label = by_id[child]["label"]
                if child in owned or label in _DECLARATIONS:
                    continue
                owned.add(child)
                if label not in _SHARED:
                    stack.append(child)
        members = owned | {other for node_id in owned for other in neighbors[node_id] if by_id[other]["label"] in _SHARED}
        # Root first (Joern emits METHOD first), then Spider's canonical order.
        ordered = sorted(members, key=lambda node_id: (node_id != root["id"], rank[node_id]))
        local = {node_id: str(index) for index, node_id in enumerate(ordered)}
        keys: dict[tuple[str, str], int] = defaultdict(int)
        links = []
        internal = sorted((item for node_id in ordered for item in outgoing[node_id] if item[1]["target"] in local), key=lambda item: item[0])
        for _, edge in internal:
            source, target = local[edge["source"]], local[edge["target"]]
            links.append({"source": source, "target": target, "key": keys[source, target], "label": edge["label"]})
            keys[source, target] += 1
        samples.append(
            {
                "func": root["code"],
                "kind": root["label"],
                "contract": root.get("contract_name"),
                "function": root["name"],
                "file": root["file"],
                "line_start": root["line_start"],
                "line_end": root["line_end"],
                "graph": {
                    "directed": True,
                    "multigraph": True,
                    "graph": {"name": root["name"]},
                    "nodes": [{"id": local[node_id], "label": by_id[node_id]["label"], "CODE": _code(by_id[node_id])} for node_id in ordered],
                    # networkx < 3.6 reads "links", >= 3.6 reads "edges"; carry both.
                    "links": links,
                    "edges": links,
                },
            }
        )
    return samples


def _code(node: dict[str, Any]) -> str:
    # Shared nodes are anchored to their first use; their own text is the name.
    if node["label"] in _SHARED:
        return node["name"] or node["code"]
    return node["code"] or node["name"]


def type_index(labels: set[str] | list[str]) -> dict[str, int]:
    """Return a sorted, contiguous label-to-index vocabulary."""
    return {label: index for index, label in enumerate(sorted(set(labels)))}
