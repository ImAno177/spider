"""Extract every Solidity file in a corpus with isolated, reusable worker processes."""

import argparse
import json
import multiprocessing
import os
import signal
import time
from collections import Counter
from multiprocessing.connection import Connection, wait
from pathlib import Path
from typing import Any

from . import __version__
from .errors import classify_compile_error
from .functions import function_samples, type_index
from .solc import install_solc, pragma_from, preflight

_TOOL_KEYS = ("format", "extractor_version", "slither_version", "solc_select_version")
_TASKS_PER_WORKER = 100


def _extract_one(task: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Extract one source and write its graph (and samples); return manifest fields and graph metadata."""
    from .extract import extract

    destination = Path(task["destination"])
    try:
        graph = extract(
            task["source"],
            task["solc_remap"],
            solc_version=task["solc_version"],
            first_section=task["first_section"],
            max_solc_tries=task["max_solc_tries"],
            auto_install_solc=task["auto_install_solc"],
        )
    except Exception as error:
        text = f"{type(error).__name__}: {error}"
        return {"status": "error", "selected_solc": None, "error": text, "error_class": classify_compile_error(text.split("\n[spider] tried:", 1)[0])}, None
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(graph, indent=2) + "\n", encoding="utf-8")
    if task["functions"]:
        samples = function_samples(graph)
        destination.with_suffix(".functions.jsonl").write_text("".join(json.dumps(sample) + "\n" for sample in samples), encoding="utf-8")
    meta = graph["graph"]
    fields = {"status": "ok", "selected_solc": meta["solc_version"], "solc_args": meta["solc_args"], "nodes": len(graph["nodes"]), "edges": len(graph["links"])}
    if meta["omitted_sections"]:
        fields["omitted_sections"] = len(meta["omitted_sections"])
    return fields, {key: meta[key] for key in ("node_types", "edge_types", *_TOOL_KEYS)}


def _serve(connection: Connection) -> None:
    if hasattr(os, "setsid"):
        os.setsid()  # one process group per worker, so a timeout also stops its solc child
    while (task := connection.recv()) is not None:
        connection.send(_extract_one(task))


class _Worker:
    def __init__(self, context: Any) -> None:
        self.connection, child = context.Pipe()
        self.process = context.Process(target=_serve, args=(child,), daemon=True)
        self.process.start()
        child.close()
        self.task: dict[str, Any] | None = None
        self.started = 0.0
        self.served = 0

    def submit(self, task: dict[str, Any]) -> None:
        self.task, self.started, self.served = task, time.monotonic(), self.served + 1
        self.connection.send(task)

    def stop(self, kill: bool = False) -> None:
        if kill:
            try:
                if hasattr(os, "killpg"):
                    os.killpg(self.process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass  # the worker has not called setsid yet; kill the process itself below
            self.process.kill()
        else:
            try:
                self.connection.send(None)
            except (BrokenPipeError, OSError):
                pass
        self.process.join(timeout=None if kill else 5)
        if self.process.is_alive():
            self.process.kill()
            self.process.join()
        self.connection.close()


def _run_pool(tasks: list[dict[str, Any]], workers: int, timeout: float | None):
    """Yield (task, fields, meta) as extractions finish; a hung or crashed worker is replaced."""
    methods = multiprocessing.get_all_start_methods()
    context = multiprocessing.get_context("fork" if "fork" in methods else "spawn")
    if context.get_start_method() == "fork":
        import spider.extract  # noqa: F401  (import Slither once; forked workers inherit it)
    pending = list(reversed(tasks))
    pool = [_Worker(context) for _ in range(min(workers, len(tasks)))]
    try:
        for worker in pool:
            if pending:
                worker.submit(pending.pop())
        while any(worker.task for worker in pool):
            busy = [worker for worker in pool if worker.task]
            wait_for = None
            if timeout is not None:
                wait_for = max(0.0, min(worker.started + timeout for worker in busy) - time.monotonic())
            ready = set(wait([worker.connection for worker in busy], wait_for))
            now = time.monotonic()
            for index, worker in enumerate(pool):
                if worker.task is None:
                    continue
                task, replace = worker.task, False
                if worker.connection in ready:
                    try:
                        fields, meta = worker.connection.recv()
                    except (EOFError, OSError):
                        fields, meta, replace = {"status": "error", "selected_solc": None, "error": f"worker exited with code {worker.process.exitcode}", "error_class": "crash"}, None, True
                elif timeout is not None and now - worker.started >= timeout:
                    fields, meta, replace = {"status": "error", "selected_solc": None, "error": f"TimeoutExpired: extraction exceeded {timeout} seconds", "error_class": "timeout"}, None, True
                else:
                    continue
                fields["seconds"] = round(now - worker.started, 3)
                worker.task = None
                yield task, fields, meta
                if replace or worker.served >= _TASKS_PER_WORKER:
                    worker.stop(kill=replace)
                    worker = pool[index] = _Worker(context)
                if pending:
                    worker.submit(pending.pop())
    finally:
        for worker in pool:
            worker.stop(kill=worker.task is not None)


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
    parser.add_argument("output", type=Path, nargs="?", help="Empty output directory for graphs, manifest.jsonl, and summary.json (omit with --preflight)")
    parser.add_argument("--solc-version", help="Require one installed solc version for every source; default selects from each pragma")
    parser.add_argument("--solc-remap", action="append", help="Solidity import remapping; repeat for multiple remappings")
    parser.add_argument("--timeout", type=float, help="Optional per-file extraction timeout in seconds")
    parser.add_argument("--functions", action="store_true", help="Also write functions.jsonl (one function-level CPG sample per line) and type vocabularies")
    parser.add_argument("--first-section", action="store_true", help="Compile only the first pragma section of a source whose pragmas no installed solc satisfies together; record the rest as omitted_sections")
    parser.add_argument("--max-solc-tries", type=int, metavar="N", help="Try at most N distinct solc versions (default: SPIDER_MAX_SOLC_TRIES or 8)")
    parser.add_argument("--workers", type=int, default=os.cpu_count() or 1, help="Parallel worker processes (default: CPU count)")
    parser.add_argument("--auto-install-solc", action="store_true", help="Install the newest solc release satisfying each pragma through solc-select when none is installed")
    parser.add_argument("--preflight", action="store_true", help="Report the compilers the dataset needs, which are installed, and how to install the rest, without compiling")
    args = parser.parse_args()
    if args.workers < 1:
        parser.error("--workers must be positive")
    if args.max_solc_tries is not None and args.max_solc_tries < 1:
        parser.error("--max-solc-tries must be positive")
    dataset = args.dataset.resolve()
    if args.preflight:
        report = preflight(sorted(dataset.rglob("*.sol"), key=Path.as_posix))
        if args.auto_install_solc:
            report["installed_now"] = [version for version in report["missing_versions"] if install_solc(version)]
        print(f"needed: {', '.join(f'{version} ({count})' for version, count in report['needed'].items()) or 'none'}")
        print(f"installed: {report['installed_versions']}")
        print(f"missing: {', '.join(report['missing_versions']) or 'none'}" + ("" if report["release_list"] else " (solc release list unavailable)"))
        if report["install_command"]:
            print(f"install: {report['install_command']}")
        print(json.dumps(report))
        return
    if args.output is None:
        parser.error("output is required unless --preflight is given")
    output = args.output.resolve()
    if output.exists() and any(output.iterdir()):
        parser.error(f"output directory is not empty: {output}")
    output.mkdir(parents=True, exist_ok=True)
    files = sorted(dataset.rglob("*.sol"), key=Path.as_posix)

    tasks = [
        {
            "source": str(source),
            "relative": source.relative_to(dataset).as_posix(),
            "destination": str(output / "graphs" / source.relative_to(dataset).with_suffix(".json")),
            "solc_version": args.solc_version,
            "solc_remap": args.solc_remap,
            "functions": args.functions,
            "first_section": args.first_section,
            "max_solc_tries": args.max_solc_tries,
            "auto_install_solc": args.auto_install_solc,
        }
        for source in files
    ]
    records_by_source: dict[str, dict[str, Any]] = {}
    node_types: set[str] = set()
    edge_types: set[str] = set()
    tool_metadata: dict[str, Any] = {}
    for task, fields, meta in _run_pool(tasks, args.workers, args.timeout):
        record = {"source": task["relative"], "pragma": pragma_from(Path(task["source"])), "requested_solc": args.solc_version or "auto", **fields}
        records_by_source[task["relative"]] = record
        print(f"{record['status']:5} {record['source']}", flush=True)
        if meta is not None:
            node_types.update(meta["node_types"])
            edge_types.update(meta["edge_types"])
            tool_metadata = {key: meta[key] for key in _TOOL_KEYS}
    records = [records_by_source[task["relative"]] for task in tasks]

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
