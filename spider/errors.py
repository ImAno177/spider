"""Classify compiler failures for retry decisions and batch manifests."""

from __future__ import annotations

import re

_EXCERPT = re.compile(r"\s*\d*\s*\|")
# A solc diagnostic header: `file:4:28: Error: ...`, `ParserError: ...`, `Warning: ...`.
_HEADER = re.compile(r"(?:^|:\d+:\d+: )(\w*error|warning|info): ")
# solc 0.4 reports parse errors as `Error: Expected token ...` or `... declaration expected.`;
# type errors such as `convertible to expected type address` are not parse errors.
_PARSER = re.compile(r"\b(?:parsererror|syntaxerror)\b|\berror: expected\b|\bexpected\.$")


def _diagnostics(text: str) -> list[str]:
    """Split text into diagnostic blocks, each a header with its excerpt, dropping warnings."""
    blocks: list[list[str]] = [[]]
    for line in text.splitlines():
        if _HEADER.search(line):
            blocks.append([])
        blocks[-1].append(line)
    return ["\n".join(block) for block in blocks if block and not _is_note(block[0])]


def _is_note(line: str) -> bool:
    match = _HEADER.search(line)
    return match is not None and match.group(1) in ("warning", "info")


def _classify(block: str) -> str:
    header = block.split("\n", 1)[0]
    if "expected identifier" in header and ("lparen" in header or "constructor" in block):
        return "constructor_lparen"
    if "names no solc release" in block:
        return "impossible_pragma"
    if (
        "source file requires different compiler version" in block
        or "no installed solc satisfies" in block
        or "is not installed" in block
        or "parsererror: source file requires" in block
    ):
        return "pragma_mismatch"
    if ('source "' in block and "not found" in block) or "file not found" in block or "file outside of allowed directories" in block or "source not found" in block:
        return "missing_import"
    if "undeclared identifier" in header or "declarationerror" in header or "identifier not found or not unique" in header:
        return "undeclared"
    if _PARSER.search(header):
        return "parser"
    return "other"


def classify_compile_error(text: str | None) -> str:
    """Return the class of the first classifiable error (or strict-mode ``incomplete``), else other.

    Warnings and source excerpts never pick a class: only error headers name
    parser and declaration failures, so `expected type address` is not a parser error.
    """
    if not text:
        return "other"
    # Drop the source excerpts solc >=0.6 prints (`276 |     code`): identifiers
    # such as `timeout` or `expected` in the user's code must not pick a class.
    lowered = "\n".join(line for line in text.lower().splitlines() if not _EXCERPT.match(line))
    # Strict mode embeds Slither's own messages; their words must not pick a class.
    if "[spider] strict: slither analysis is incomplete" in lowered:
        return "incomplete"
    if "timeoutexpired" in lowered:
        return "timeout"
    return next((found for block in _diagnostics(lowered) if (found := _classify(block)) != "other"), "other")
