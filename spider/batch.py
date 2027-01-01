"""Extract every Solidity file in a corpus with isolated, reusable worker processes."""

import argparse
import hashlib
import json
import multiprocessing
import os
import pickle
import signal
import time
from collections import Counter
from collections.abc import Callable
from multiprocessing.connection import Connection, wait
from pathlib import Path
from typing import Any

from . import __version__
from ._graph import _DISTRIBUTION, GRAPH_FORMAT, _package_version
from .errors import classify_compile_error
from .functions import function_samples, type_index
from .solc import install_solc, pragma_from, preflight

_TOOL_KEYS = ("format", "extractor_version", "slither_version", "solc_select_version")
_TASKS_PER_WORKER = 100
_DEFAULT_TIMEOUT = 300.0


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
            all_sections=task.get("all_sections", False),
            max_solc_tries=task["max_solc_tries"],
            auto_install_solc=task["auto_install_solc"],
            auto_remap=task["auto_remap"],
            strict=task["strict"],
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
    if meta["sections"]:
        fields["sections"] = [{key: entry[key] for key in ("line_start", "pragma", "status", "solc_version", "error_class")} for entry in meta["sections"]]
    for key in ("slither_errors", "incomplete_functions"):
        if meta[key]:
            fields[key] = len(meta[key])
    return fields, {key: meta[key] for key in ("node_types", "edge_types", *_TOOL_KEYS)}


def _serve(connection: Connection, handler: Callable[[Any], Any]) -> None:
    if hasattr(os, "setsid"):
        os.setsid()  # one process group per worker, so a timeout also stops its solc child
    while (task := connection.recv()) is not None:
        connection.send(handler(task))


def _context() -> Any:
    methods = multiprocessing.get_all_start_methods()
    return multiprocessing.get_context("fork" if "fork" in methods else "spawn")


class _Worker:
    """One killable child process that runs ``handler`` on each submitted task."""

    def __init__(self, context: Any, handler: Callable[[Any], Any] = _extract_one) -> None:
        self.connection, child = context.Pipe()
        self.process = context.Process(target=_serve, args=(child, handler), daemon=True)
        self.process.start()
        child.close()
        self.task: Any = None
        self.started = 0.0
        self.served = 0

    def submit(self, task: Any) -> None:
        self.task, self.started, self.served = task, time.monotonic(), self.served + 1
        self.connection.send(task)

    def stop(self, kill: bool = False) -> None:
        if kill:
            if hasattr(os, "killpg"):
                try:
                    os.killpg(self.process.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
            # Also kill the worker itself: a worker killed before its setsid() has no group yet.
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
    context = _context()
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


def _extract_call(request: tuple[str, list[str] | None, dict[str, Any]]) -> tuple[Any, ...]:
    from .extract import ExtractError, extract

    path, solc_remaps, options = request
    try:
        return "ok", extract(path, solc_remaps, **options)
    except ExtractError as error:
        return "extract_error", str(error), error.attempts
    except Exception as error:
        try:
            pickle.dumps(error)
        except Exception:
            error = RuntimeError(f"{type(error).__name__}: {error}")
        return "raise", error


def extract_with_timeout(path: str | Path, solc_remaps: list[str] | None, options: dict[str, Any], timeout: float) -> dict[str, Any]:
    """Run ``extract`` in a killable child process; raise ``ExtractError`` when it exceeds ``timeout`` seconds."""
    from .extract import ExtractError

    worker = _Worker(_context(), _extract_call)
    reply: tuple[Any, ...] | None = None
    try:
        worker.submit((str(path), solc_remaps, options))
        if worker.connection.poll(timeout):
            try:
                reply = worker.connection.recv()
            except (EOFError, OSError):
                raise ExtractError(f"worker exited with code {worker.process.exitcode}", []) from None
    finally:
        worker.stop(kill=reply is None)
    if reply is None:
        raise ExtractError(f"TimeoutExpired: extraction exceeded {timeout} seconds", [])
    if reply[0] == "ok":
        return reply[1]
    if reply[0] == "extract_error":
        raise ExtractError(reply[1], reply[2])
    raise reply[1]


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


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _manifest_line(record: dict[str, Any]) -> str:
    return json.dumps(record) + "\n"


def _read_manifest(path: Path) -> dict[str, dict[str, Any]]:
    """Return the last record per source; skip a line an interrupted run left truncated."""
    records: dict[str, dict[str, Any]] = {}
    if not path.is_file():
        return records
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict) and isinstance(record.get("source"), str):
            records[record["source"]] = record
    return records


def _reusable(record: dict[str, Any] | None, task: dict[str, Any], retry_errors: bool) -> dict[str, Any] | None:
    """Return graph metadata (or {} for an error record) when a previous result is still valid."""
    if record is None or record.get("source_sha256") != task["source_sha256"] or record.get("settings_sha256") != task["settings_sha256"]:
        return None
    if record.get("status") == "error":
        return None if retry_errors else {}
    if record.get("status") != "ok":
        return None
    destination = Path(task["destination"])
    if task["functions"] and not destination.with_suffix(".functions.jsonl").is_file():
        return None
    try:
        meta = json.loads(destination.read_text(encoding="utf-8"))["graph"]
        return {key: meta[key] for key in ("node_types", "edge_types", *_TOOL_KEYS)}
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _discard_outputs(destination: Path) -> None:
    for stale in (destination, destination.with_suffix(".functions.jsonl")):
        stale.unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser(prog="spider-batch", description="Batch-extract a Solidity corpus and write a manifest.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("dataset", type=Path, help="Directory searched recursively for .sol files")
    parser.add_argument("output", type=Path, nargs="?", help="Output directory for graphs, manifest.jsonl, and summary.json; must be empty unless --resume (omit with --preflight)")
    parser.add_argument("--solc-version", help="Require one installed solc version for every source; default selects from each pragma")
    parser.add_argument("--solc-remap", action="append", help="Solidity import remapping; repeat for multiple remappings")
    parser.add_argument("--auto-remap", action="store_true", help="Discover project remappings and unambiguous local dependencies for each source")
    parser.add_argument("--timeout", type=float, default=_DEFAULT_TIMEOUT, help=f"Per-file extraction timeout in seconds (default: {_DEFAULT_TIMEOUT:g}; 0 disables it)")
    parser.add_argument("--functions", action="store_true", help="Also write functions.jsonl (one function-level CPG sample per line) and type vocabularies")
    parser.add_argument("--first-section", action="store_true", help="Compile only the first pragma section of a source whose pragmas no installed solc satisfies together; record the rest as omitted_sections")
    parser.add_argument("--all-sections", action="store_true", help="Compile each pragma section of such a file with its own solc and merge the section graphs; record failed sections")
    parser.add_argument("--max-solc-tries", type=int, metavar="N", help="Try at most N distinct solc versions (default: SPIDER_MAX_SOLC_TRIES or 8)")
    parser.add_argument("--strict", action="store_true", help="Record a source as an incomplete error when Slither logged errors or skipped a function's SlithIR")
    parser.add_argument("--workers", type=int, default=os.cpu_count() or 1, help="Parallel worker processes (default: CPU count)")
    parser.add_argument("--auto-install-solc", action="store_true", help="Install the newest solc release satisfying each pragma through solc-select when none is installed")
    parser.add_argument("--preflight", action="store_true", help="Report the compilers the dataset needs, which are installed, and how to install the rest, without compiling")
    parser.add_argument("--resume", action="store_true", help="Continue in a non-empty output directory, reusing results whose source and settings are unchanged")
    parser.add_argument("--retry-errors", action="store_true", help="With --resume, re-extract files whose previous result was an error")
    args = parser.parse_args()
    if args.workers < 1:
        parser.error("--workers must be positive")
    if args.first_section and args.all_sections:
        parser.error("--first-section and --all-sections are exclusive")
    if args.max_solc_tries is not None and args.max_solc_tries < 1:
        parser.error("--max-solc-tries must be positive")
    if args.timeout < 0:
        parser.error("--timeout must be zero or positive")
    if args.retry_errors and not args.resume:
        parser.error("--retry-errors requires --resume")
    timeout = args.timeout or None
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
    if not args.resume and output.exists() and any(output.iterdir()):
        parser.error(f"output directory is not empty: {output} (use --resume to continue a run)")
    output.mkdir(parents=True, exist_ok=True)
    files = sorted(dataset.rglob("*.sol"), key=Path.as_posix)

    # Every key shared by all tasks is an extraction setting and enters the fingerprint.
    common = {
        "solc_version": args.solc_version,
        "solc_remap": args.solc_remap,
        "auto_remap": args.auto_remap,
        "functions": args.functions,
        "strict": args.strict,
        "first_section": args.first_section,
        "max_solc_tries": args.max_solc_tries,
        "auto_install_solc": args.auto_install_solc,
        # Added only when set, so earlier runs keep their settings fingerprint.
        **({"all_sections": True} if args.all_sections else {}),
    }
    settings = {
        **common,
        "timeout": timeout,
        "format": GRAPH_FORMAT,
        "extractor_version": _package_version(_DISTRIBUTION),
        "slither_version": _package_version("slither-analyzer"),
        "crytic_compile_version": _package_version("crytic-compile"),
        "solc_select_version": _package_version("solc-select"),
    }
    settings_sha256 = hashlib.sha256(json.dumps(settings, sort_keys=True).encode("utf-8")).hexdigest()
    tasks = [
        {
            "source": str(source),
            "relative": source.relative_to(dataset).as_posix(),
            "destination": str(output / "graphs" / source.relative_to(dataset).with_suffix(".json")),
            "source_sha256": _sha256(source),
            "settings_sha256": settings_sha256,
            **common,
        }
        for source in files
    ]
    records_by_source: dict[str, dict[str, Any]] = {}
    manifest_path = output / "manifest.jsonl"
    node_types: set[str] = set()
    edge_types: set[str] = set()
    tool_metadata: dict[str, Any] = {}

    def collect(meta: dict[str, Any]) -> None:
        nonlocal tool_metadata
        node_types.update(meta["node_types"])
        edge_types.update(meta["edge_types"])
        tool_metadata = {key: meta[key] for key in _TOOL_KEYS}

    pending = tasks
    if args.resume:
        previous = _read_manifest(manifest_path)
        pending = []
        for task in tasks:
            record = previous.pop(task["relative"], None)
            meta = _reusable(record, task, args.retry_errors)
            if record is None or meta is None:
                _discard_outputs(Path(task["destination"]))
                pending.append(task)
                continue
            record.pop("functions", None)  # recounted when functions.jsonl is rebuilt
            records_by_source[task["relative"]] = record
            if meta:
                collect(meta)
        for record in previous.values():  # sources no longer in the dataset
            _discard_outputs(output / "graphs" / Path(record["source"]).with_suffix(".json"))
        (output / "summary.json").unlink(missing_ok=True)
        print(f"resume: reusing {len(records_by_source)} of {len(tasks)} files", flush=True)
    # Keep only reused records, then append each new record as its file completes.
    manifest_path.write_text("".join(_manifest_line(records_by_source[task["relative"]]) for task in tasks if task["relative"] in records_by_source), encoding="utf-8")
    with manifest_path.open("a", encoding="utf-8") as manifest:
        for task, fields, meta in _run_pool(pending, args.workers, timeout):
            record = {
                "source": task["relative"],
                "source_sha256": task["source_sha256"],
                "pragma": pragma_from(Path(task["source"])),
                "requested_solc": args.solc_version or "auto",
                "settings_sha256": task["settings_sha256"],
                **fields,
            }
            records_by_source[task["relative"]] = record
            manifest.write(_manifest_line(record))
            manifest.flush()
            print(f"{record['status']:5} {record['source']}", flush=True)
            if meta is not None:
                collect(meta)
    records = [records_by_source[task["relative"]] for task in tasks]

    if args.functions:
        _write_function_corpus(output, records)
    manifest_path.write_text("".join(map(_manifest_line, records)), encoding="utf-8")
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
        "settings": settings,
    }
    (output / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary))


if __name__ == "__main__":
    main()
