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


class CuratedExtensionError(Exception):
    """A load the curated rules refuse, with a stable code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def check_fragment(fragment: Mapping[str, object], base: SemanticModel) -> None:
    """Refuse a fragment that does more than add measures and metrics to ``base``.

    Raises :class:`CuratedExtensionError`. A name already in ``base`` is
    refused whatever kind it is (dimension, measure, synthesized count or
    metric), so a fragment can never redefine what a curated name means.
    """
    other_keys = sorted(str(key) for key in fragment if key not in FRAGMENT_KEYS)
    if other_keys:
        raise CuratedExtensionError(
            "CURATED_FRAGMENT_KEYS",
            "A fragment over a curated model may only add 'measures' and 'metrics'; "
            f"it also has {', '.join(repr(k) for k in other_keys)}",
        )
    taken = {*base.dimensions, *base.effective_measures, *base.metrics}
    for section in ("measures", "metrics"):
        entries = fragment.get(section) or {}
        if not isinstance(entries, Mapping):
            raise CuratedExtensionError(
                "CURATED_FRAGMENT_KEYS", f"'{section}' in the fragment must be a mapping"
            )
        clashes = sorted(str(name) for name in entries if name in taken)
        if clashes:
            raise CuratedExtensionError(
                "CURATED_NAME_TAKEN",
                f"The curated model already has {', '.join(repr(n) for n in clashes)}: "
                "a fragment can only add new names",
            )
