import argparse
import json
import sys
from pathlib import Path

from . import __version__
from .extract import DOT_REPRESENTATIONS, ExtractError, extract, to_dot
from .functions import function_samples


def _export_spec(value: str) -> tuple[str, Path]:
    mode, separator, destination = value.partition("=")
    if not separator or not mode or not destination:
        raise argparse.ArgumentTypeError("export must be MODE=PATH")
    if mode.startswith("edge:"):
        if not mode.removeprefix("edge:"):
            raise argparse.ArgumentTypeError("edge export requires a label")
    elif mode not in DOT_REPRESENTATIONS:
        choices = ", ".join(sorted(DOT_REPRESENTATIONS))
        raise argparse.ArgumentTypeError(f"export mode must be one of {choices}, or edge:LABEL")
    return mode, Path(destination)


def main() -> None:
    parser = argparse.ArgumentParser(prog="spider", description="Extract a compiler-backed Solidity code property graph.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("source", type=Path, help="Solidity entry file or plain project directory")
    parser.add_argument("output", type=Path, help="NetworkX node-link JSON output")
    parser.add_argument("--export", action="append", default=[], type=_export_spec, metavar="MODE=PATH", help="Export a DOT view; repeat for multiple modes or use edge:LABEL=PATH")
    parser.add_argument("--functions", type=Path, metavar="PATH.jsonl", help="Also write one CGP-Tuning/Joern-style function-level CPG sample per line")
    parser.add_argument("--solc-remap", action="append", help="Solidity import remapping; repeat when a project omits vendored dependencies")
    parser.add_argument("--solc-version", help="Require this installed solc version instead of selecting from the source pragma")
    parser.add_argument("--first-section", action="store_true", help="Compile only the first pragma section of a source whose pragmas no installed solc satisfies together; record the rest as omitted_sections")
    parser.add_argument("--all-sections", action="store_true", help="Compile each pragma section of such a file with its own solc and merge the section graphs; record failed sections")
    parser.add_argument("--max-solc-tries", type=int, metavar="N", help="Try at most N distinct solc versions (default: SPIDER_MAX_SOLC_TRIES or 8)")
    parser.add_argument("--auto-install-solc", action="store_true", help="Install the newest solc release satisfying the pragmas through solc-select when none is installed")
    parser.add_argument("--timeout", type=float, metavar="SECONDS", help="Stop extraction (and its solc) after SECONDS; default: no limit")
    parser.add_argument("--auto-remap", action="store_true", help="Also use project remappings.txt/foundry.toml and unambiguous local dependency matches for unresolved imports")
    parser.add_argument("--strict", action="store_true", help="Fail instead of writing a graph when Slither logged errors or skipped a function's SlithIR")
    args = parser.parse_args()
    if args.max_solc_tries is not None and args.max_solc_tries < 1:
        parser.error("--max-solc-tries must be positive")
    if args.first_section and args.all_sections:
        parser.error("--first-section and --all-sections are exclusive")
    if args.all_sections and args.source.is_dir():
        parser.error("--all-sections supports single-file inputs only")
    if args.timeout is not None and args.timeout <= 0:
        parser.error("--timeout must be positive")

    destinations = [destination.resolve() for _, destination in args.export] + ([args.functions.resolve()] if args.functions else [])
    if len(destinations) != len(set(destinations)):
        parser.error("each export and --functions must use a distinct path")
    try:
        graph = extract(
            args.source,
            args.solc_remap,
            solc_version=args.solc_version,
            first_section=args.first_section,
            all_sections=args.all_sections,
            max_solc_tries=args.max_solc_tries,
            auto_install_solc=args.auto_install_solc,
            auto_remap=args.auto_remap,
            strict=args.strict,
            timeout=args.timeout,
        )
    except ExtractError as error:
        print(error, file=sys.stderr)
        raise SystemExit(1) from error
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(graph, indent=2) + "\n", encoding="utf-8")
    for mode, destination in args.export:
        destination.parent.mkdir(parents=True, exist_ok=True)
        edge_labels = {mode.removeprefix("edge:")} if mode.startswith("edge:") else None
        destination.write_text(to_dot(graph, edge_labels, None if edge_labels else mode), encoding="utf-8")
    if args.functions:
        samples = function_samples(graph)
        args.functions.parent.mkdir(parents=True, exist_ok=True)
        args.functions.write_text("".join(json.dumps(sample) + "\n" for sample in samples), encoding="utf-8")
    print(f"Spider: {len(graph['nodes'])} nodes, {len(graph['links'])} edges -> {args.output}")


if __name__ == "__main__":
    main()
