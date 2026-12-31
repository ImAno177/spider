"""Classify compiler failures for retry decisions and batch manifests."""

from __future__ import annotations

import re

_EXCERPT = re.compile(r"\s*\d*\s*\|")


def classify_compile_error(text: str | None) -> str:
    """Return the first matching failure class (compiler or strict-mode ``incomplete``), or other."""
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
    if "expected identifier" in lowered and ("lparen" in lowered or "constructor" in lowered):
        return "constructor_lparen"
    if "names no solc release" in lowered:
        return "impossible_pragma"
    if (
        "source file requires different compiler version" in lowered
        or "no installed solc satisfies" in lowered
        or "is not installed" in lowered
        or "parsererror: source file requires" in lowered
    ):
        return "pragma_mismatch"
    if (
        ('source "' in lowered and "not found" in lowered)
        or "file not found" in lowered
        or "file outside of allowed directories" in lowered
        or "source not found" in lowered
    ):
        return "missing_import"
    if "undeclared identifier" in lowered or "declarationerror" in lowered or "identifier not found or not unique" in lowered:
        return "undeclared"
    if "parsererror" in lowered or "expected" in lowered or "syntaxerror" in lowered:
        return "parser"
    return "other"
