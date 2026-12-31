"""Extract every Solidity file in a corpus, one isolated process per file."""

import argparse
import json
import os
import subprocess
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from . import __version__
from .errors import classify_compile_error
from .functions import type_index
from .solc import pragma_from

_TOOL_KEYS = ("format", "extractor_version", "slither_version", "solc_select_version")


def _extract_one(source: Path, dataset: Path, output: Path, args: argparse.Namespace) -> tuple[dict[str, Any], dict[str, Any] | None]:
    started = time.monotonic()
    relative = source.relative_to(dataset)
    record: dict[str, Any] = {"source": relative.as_posix(), "pragma": pragma_from(source), "requested_solc": args.solc_version or "auto"}
    destination = output / "graphs" / relative.with_suffix(".json")
    command = [sys.executable, "-m", "spider", str(source), str(destination)]
    if args.solc_version:
        command += ["--solc-version", args.solc_version]
    for remapping in args.solc_remap or []:
        command += ["--solc-remap", remapping]
    if args.functions:
        command += ["--functions", str(destination.with_suffix(".functions.jsonl"))]
    meta = None
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=args.timeout)
        if result.returncode:
            raise RuntimeError((result.stderr or result.stdout).strip())
        graph = json.loads(destination.read_text(encoding="utf-8"))
        meta = graph["graph"]
        record.update(status="ok", selected_solc=meta["solc_version"], solc_args=meta["solc_args"], nodes=len(graph["nodes"]), edges=len(graph["links"]))
    except subprocess.TimeoutExpired as error:
        record.update(status="error", selected_solc=None, error=f"TimeoutExpired: {error}", error_class="timeout")
    except Exception as error:
        text = f"{type(error).__name__}: {error}"
        cause = text.split("\n[spider] tried:", 1)[0]
        record.update(status="error", selected_solc=None, error=text, error_class=classify_compile_error(cause))
    record["seconds"] = round(time.monotonic() - started, 3)
    return record, meta


def _write_function_corpus(output: Path, records: list[dict[str, Any]]) -> None:
    """Concatenate per-file samples in manifest order and write their type vocabularies."""
    node_labels: set[str] = set()
    edge_labels: set[str] = set()
    with (output / "functions.jsonl").open("w", encoding="utf-8") as corpus:
        for record in records:
            if record["status"] != "ok":
                continue
            path = output / "graphs" / Path(record["source"]).with_suffix(".functions.jsonl")
            for line in path.read_text(encoding="utf-8").splitlines():
                sample = json.loads(line)
                sample["source"] = record["source"]
                node_labels.update(node["label"] for node in sample["graph"]["nodes"])
                edge_labels.update(edge["label"] for edge in sample["graph"]["links"])
                corpus.write(json.dumps(sample) + "\n")
                record["functions"] = record.get("functions", 0) + 1
    (output / "node_type_to_index.json").write_text(json.dumps(type_index(node_labels), indent=4) + "\n", encoding="utf-8")
    (output / "edge_type_to_index.json").write_text(json.dumps(type_index(edge_labels), indent=4) + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(prog="spider-batch", description="Batch-extract a Solidity corpus and write a manifest.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("dataset", type=Path, help="Directory searched recursively for .sol files")
    parser.add_argument("output", type=Path, help="Empty output directory for graphs, manifest.jsonl, and summary.json")
    parser.add_argument("--solc-version", help="Require one installed solc version for every source; default selects from each pragma")
    parser.add_argument("--solc-remap", action="append", help="Solidity import remapping; repeat for multiple remappings")
    parser.add_argument("--timeout", type=float, help="Optional per-file extraction timeout in seconds")
    parser.add_argument("--functions", action="store_true", help="Also write functions.jsonl (one function-level CPG sample per line) and type vocabularies")
    parser.add_argument("--workers", type=int, default=os.cpu_count() or 1, help="Parallel extraction processes (default: CPU count)")
    args = parser.parse_args()
    if args.workers < 1:
        parser.error("--workers must be positive")
    dataset = args.dataset.resolve()
    output = args.output.resolve()
    if output.exists() and any(output.iterdir()):
        parser.error(f"output directory is not empty: {output}")
    output.mkdir(parents=True, exist_ok=True)
    files = sorted(dataset.rglob("*.sol"), key=Path.as_posix)

    records: list[dict[str, Any]] = []
    node_types: set[str] = set()
    edge_types: set[str] = set()
    tool_metadata: dict[str, Any] = {}
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        for record, meta in pool.map(lambda source: _extract_one(source, dataset, output, args), files):
            records.append(record)
            print(f"{record['status']:5} {record['source']}", flush=True)
            if meta is not None:
                node_types.update(meta["node_types"])
                edge_types.update(meta["edge_types"])
                tool_metadata = {key: meta[key] for key in _TOOL_KEYS}

    if args.functions:
        _write_function_corpus(output, records)
    (output / "manifest.jsonl").write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
    compilers = Counter(record["selected_solc"] for record in records if record["status"] == "ok")
    error_classes = Counter(record["error_class"] for record in records if record["status"] == "error")
    summary = {
        "files": len(records),
        "ok": sum(record["status"] == "ok" for record in records),
        "error": len(records) - sum(record["status"] == "ok" for record in records),
        "error_classes": dict(sorted(error_classes.items())),
        **({"functions": sum(record.get("functions", 0) for record in records)} if args.functions else {}),
        "compilers": dict(sorted(compilers.items())),
        "node_types": sorted(node_types),
        "edge_types": sorted(edge_types),
        **tool_metadata,
    }
    (output / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary))


if __name__ == "__main__":
    main()
