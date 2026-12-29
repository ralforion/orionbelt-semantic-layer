"""Regex scans of a converted document's text that take linear time."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator


class ReferencePattern:
    """A reference regex whose scans take time proportional to the text.

    A plain regex reads from each opening to where the name ends. Where the
    reference then fails, every further opening inside that stretch is read to
    the same end and fails the same way, so repeated unclosed openings take
    quadratic time. *failed* matches that stretch, and the scan steps over it.
    It finds exactly what *pattern* alone finds.
    """

    def __init__(self, pattern: str, failed: str) -> None:
        self._pattern = re.compile(pattern)
        # The last group is set only where *pattern* did not match.
        self._scan = re.compile(f"{pattern}|({failed})")

    def finditer(self, text: str) -> Iterator[re.Match[str]]:
        return (m for m in self._scan.finditer(text) if m[m.re.groups] is None)

    def sub(self, repl: Callable[[re.Match[str]], str], text: str) -> str:
        return self._scan.sub(lambda m: repl(m) if m[m.re.groups] is None else m[0], text)


# ``{[Data Object].[Column]}`` and, in a metric formula, ``{[Measure]}``.
QUALIFIED_REF = ReferencePattern(r"\{\[([^\]]+)\]\.\[([^\]]+)\]\}", failed=r"\{\[[^\]]*+")
MEASURE_REF = ReferencePattern(r"\{\[([^\]]+)\]\}", failed=r"\{\[[^\]]*+")
# ``{Sibling}`` in a computed column: the name starts with a word character.
SIBLING_REF = ReferencePattern(r"\{(\w[^}]*)\}", failed=r"\{\w[^}]*+")
# ``[name]``, an identifier in brackets; the second holds no double quote.
BRACKETED = ReferencePattern(r"\[([^\]]+)\]", failed=r"\[[^\]]*+")
BRACKETED_WITHOUT_QUOTE = ReferencePattern(r"\[([^\]\"]+)\]", failed=r"\[[^\]\"]*+")
