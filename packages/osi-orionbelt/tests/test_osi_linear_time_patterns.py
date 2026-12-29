"""Expressions of a converted document are scanned in time proportional to their length."""

from __future__ import annotations

import random
import re
import time

import pytest

from osi_orionbelt import _scan
from osi_orionbelt._field_expressions import _TOKEN, _calls, _tokens, substitute_outside_strings

SIZE = 200_000
PLAIN = {
    _scan.QUALIFIED_REF: r"\{\[([^\]]+)\]\.\[([^\]]+)\]\}",
    _scan.MEASURE_REF: r"\{\[([^\]]+)\]\}",
    _scan.SIBLING_REF: r"\{(\w[^}]*)\}",
    _scan.BRACKETED: r"\[([^\]]+)\]",
    _scan.BRACKETED_WITHOUT_QUOTE: r"\[([^\]\"]+)\]",
}


@pytest.mark.parametrize("unit", ["{", "{[", "{a", "{[a].[", "[", "'a", "(", "f("])
@pytest.mark.parametrize("end", ["!", "]!", "}!", '"!'])
def test_scan_is_linear(unit: str, end: str) -> None:
    text = unit * (SIZE // len(unit)) + end
    started = time.perf_counter()
    for pattern in PLAIN:
        substitute_outside_strings(text, pattern, lambda m: m.group(0))
    _calls(text)
    assert time.perf_counter() - started < 5.0


def test_stepping_over_failed_openings_finds_the_same() -> None:
    rng = random.Random(1)
    parts = ["{", "[", "]", "}", ".", "a", " ", '"', "'", "{[", "]}", "].[", "{a", "{[a].[b]}"]
    for _ in range(20_000):
        text = "".join(rng.choices(parts, k=rng.randint(1, 14)))
        for pattern, plain in PLAIN.items():
            assert pattern.sub(lambda m: f"<{m[1]}>", text) == re.sub(plain, r"<\1>", text), text
        assert _tokens(text) == _TOKEN.findall(text), text


def test_calls_read_references_whole() -> None:
    assert _calls("coalesce({[Sales].[Net, Amount]}, {Other (x)}, 'a, b')") == [
        ("coalesce", ["{[Sales].[Net, Amount]}", "{Other (x)}", "'a, b'"])
    ]
