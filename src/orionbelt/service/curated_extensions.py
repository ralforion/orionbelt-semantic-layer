# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""What an agent may add on top of a curated model: measures and metrics only.

With ``MODEL_FILES`` (curated mode) and ``CURATED_EXTENSIONS_ENABLED=true``, a
session may load a fragment that ``inherits`` a curated model. The fragment
holds only ``measures`` and ``metrics``, every name in it is new to the model,
and it changes nothing else: no data object, dimension, filter, setting or
data source. The extended model belongs to the caller's session and expires
with it; the curated model is unchanged.

A model a caller uploaded (only possible without ``MODEL_FILES``) keeps full
``inherits``; none of these rules apply to it.
"""

from __future__ import annotations

from collections.abc import Mapping

from orionbelt.models.semantic import SemanticModel

#: The keys a fragment over a curated model may hold. ``version`` is the
#: OBML version line every model file starts with.
FRAGMENT_KEYS = frozenset({"version", "measures", "metrics"})
_SECTIONS = ("measures", "metrics")


class CuratedExtensionError(Exception):
    """A load the curated rules refuse, with a stable code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def check_fragment(fragment: object, base: SemanticModel) -> dict[str, object]:
    """``fragment`` as a mapping, when it only adds measures and metrics to ``base``.

    Raises :class:`CuratedExtensionError`. The fragment, and each section it
    names, must be a mapping, and it must add at least one measure or metric.
    A name ``base`` already has is refused whatever kind it is (dimension,
    measure, synthesized count or metric), compared without case as OBSQL
    compares names, so a fragment can never redefine what a curated name means.
    """
    if not isinstance(fragment, Mapping):
        raise CuratedExtensionError(
            "CURATED_FRAGMENT_SHAPE",
            "A fragment over a curated model is a mapping with 'measures' and 'metrics'; "
            f"this one is {_kind(fragment)}",
        )
    other_keys = sorted(str(key) for key in fragment if key not in FRAGMENT_KEYS)
    if other_keys:
        raise CuratedExtensionError(
            "CURATED_FRAGMENT_KEYS",
            "A fragment over a curated model may only add 'measures' and 'metrics'; "
            f"it also has {', '.join(repr(k) for k in other_keys)}",
        )
    for section in _SECTIONS:
        if section in fragment and not isinstance(fragment[section], Mapping):
            raise CuratedExtensionError(
                "CURATED_FRAGMENT_SHAPE",
                f"'{section}' in the fragment maps names to definitions; it is "
                f"{_kind(fragment[section])}",
            )
    added = [str(name) for section in _SECTIONS for name in fragment.get(section) or {}]
    if not added:
        raise CuratedExtensionError(
            "CURATED_FRAGMENT_SHAPE", "The fragment adds no measure and no metric"
        )
    # OBSQL reads "total revenue" as "Total Revenue" (sql_translator: name.lower()).
    taken = {
        name.lower(): name for name in (*base.dimensions, *base.effective_measures, *base.metrics)
    }
    clashes = [
        f"'{taken[name.lower()]}'" + ("" if taken[name.lower()] == name else f" (as '{name}')")
        for name in added
        if name.lower() in taken
    ]
    if clashes:
        raise CuratedExtensionError(
            "CURATED_NAME_TAKEN",
            f"The curated model already has {', '.join(clashes)}: a fragment can only add "
            "new names, compared without case",
        )
    return dict(fragment)


def _kind(value: object) -> str:
    if value is None:
        return "empty"
    if isinstance(value, list):
        return "a list"
    return f"a {type(value).__name__}"
