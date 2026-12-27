"""Expressions of a converted document are scanned in time proportional to their length."""

from __future__ import annotations

import re
import time

import pytest

from osi_orionbelt import _portable
from osi_orionbelt._common import _COLUMN_REF_RE
from osi_orionbelt._field_expressions import (
    MEASURE_REF,
    QUALIFIED_REF,
    SIBLING_REF,
    _calls,
    substitute_outside_strings,
)
from osi_orionbelt.obml_to_osi import _QUALIFIED_PARTS

SIZE = 200_000


@pytest.mark.parametrize("unit", ["{", "{[", "{a", "{[a].[", "[", "'a", "(", "f("])
def test_scan_is_linear(unit: str) -> None:
    text = unit * (SIZE // len(unit)) + "!"
    patterns: list[re.Pattern[str]] = [
        SIBLING_REF,
        QUALIFIED_REF,
        MEASURE_REF,
        _QUALIFIED_PARTS,
        _COLUMN_REF_RE,
        _portable._MEASURE_REF,
        _portable._COLUMN_REF,
    ]
    started = time.perf_counter()
    for pattern in patterns:
        substitute_outside_strings(text, pattern, lambda m: m.group(0))
    _calls(text)
    assert time.perf_counter() - started < 5.0


def test_calls_read_references_whole() -> None:
    assert _calls("coalesce({[Sales].[Net, Amount]}, {Other (x)}, 'a, b')") == [
        ("coalesce", ["{[Sales].[Net, Amount]}", "{Other (x)}", "'a, b'"])
    ]
