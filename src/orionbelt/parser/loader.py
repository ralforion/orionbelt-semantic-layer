# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""YAML loader with position tracking for rich error reporting."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq
from ruamel.yaml.constructor import RoundTripConstructor
from ruamel.yaml.nodes import ScalarNode
from ruamel.yaml.scalarfloat import ScalarFloat

from orionbelt.models.errors import SourceSpan
from orionbelt.models.semantic import SOURCE_TEXT_ATTR, exact_decimal

# ---------------------------------------------------------------------------
# Safety limits
# ---------------------------------------------------------------------------

_MAX_DOCUMENT_SIZE = 5_000_000  # 5M characters
_MAX_NODE_COUNT = 50_000
_MAX_DEPTH = 20

# Regex to detect YAML anchor definitions (&name) on non-comment lines.
# Matches & at line start or after whitespace/sequence indicators, followed by
# an anchor name.
_ANCHOR_RE = re.compile(r"(?:^|[\s\-:])&(\w+)", re.MULTILINE)
# Lines starting with optional whitespace + # are full-line comments.
# Leading space on the comment's own line only: ``\s*`` would run over a block of
# blank lines once from each of them.
_COMMENT_LINE_RE = re.compile(r"^[^\S\n]*#.*$", re.MULTILINE)


class YAMLSafetyError(Exception):
    """Raised when YAML input violates safety constraints.

    Distinct from parse errors — these indicate potentially malicious input
    (e.g., billion-laughs anchors, excessive nesting, oversized documents).
    """


@dataclass
class SourceMap:
    """Maps YAML key paths to their source positions for error reporting."""

    _positions: dict[str, SourceSpan] = field(default_factory=dict)

    def add(self, path: str, span: SourceSpan) -> None:
        self._positions[path] = span

    def get(self, path: str) -> SourceSpan | None:
        return self._positions.get(path)

    @property
    def paths(self) -> list[str]:
        return list(self._positions.keys())


class _DigitKeepingConstructor(RoundTripConstructor):
    """Keeps the digits a float was written with on the float.

    The double is all YAML hands over, and it has already rounded
    ``1.0000000000000001`` to 1.0. A ``decimal`` filter value has to compare
    the number written, so the text is kept beside it.
    """

    def construct_yaml_float(self, node: ScalarNode) -> Any:
        value = super().construct_yaml_float(node)
        if isinstance(value, ScalarFloat):  # .inf and .nan come back plain
            setattr(value, SOURCE_TEXT_ATTR, node.value)
        return value


_DigitKeepingConstructor.add_constructor(
    "tag:yaml.org,2002:float", _DigitKeepingConstructor.construct_yaml_float
)


class TrackedLoader:
    """YAML loader that tracks source positions for error reporting.

    Uses ruamel.yaml which preserves line/column info on every parsed node.
    One loader may serve several threads at once (a session's model store
    does), so each load gets its own parser.
    """

    @staticmethod
    def _parser() -> YAML:
        """A new ruamel.yaml parser. A parser keeps the state of the document
        it is reading, so two loads sharing one corrupt each other's result."""
        parser = YAML()
        parser.preserve_quotes = True
        parser.Constructor = _DigitKeepingConstructor
        # Reject duplicate YAML keys (e.g. two columns with the same name).
        # Without this, ruamel.yaml silently keeps only the last value.
        parser.allow_duplicate_keys = False
        # Reject deeply nested structures (mitigates stack-based DoS).
        # ruamel.yaml raises an error when nesting exceeds this limit.
        parser.max_depth = _MAX_DEPTH
        return parser

    # -- safety checks -------------------------------------------------------

    @staticmethod
    def _check_yaml_safety(content: str) -> None:
        """Pre-parse safety checks on raw YAML text.

        Raises ``YAMLSafetyError`` if the content contains anchors/aliases
        (not used in OBML) or exceeds the maximum document size.
        """
        if len(content) > _MAX_DOCUMENT_SIZE:
            raise YAMLSafetyError(
                f"YAML document exceeds maximum size "
                f"({len(content):,} chars > {_MAX_DOCUMENT_SIZE:,} limit)"
            )
        # Strip full-line comments before scanning so that &name inside
        # comments (e.g. "# see R&D notes") does not cause a false positive.
        stripped = _COMMENT_LINE_RE.sub("", content)
        if _ANCHOR_RE.search(stripped):
            raise YAMLSafetyError("YAML anchors/aliases are not supported in OBML")

    @staticmethod
    def _check_node_count(data: Any, limit: int = _MAX_NODE_COUNT) -> None:
        """Post-parse defense-in-depth: reject documents with too many nodes."""
        count = 0
        stack: list[Any] = [data]
        while stack:
            node = stack.pop()
            count += 1
            if count > limit:
                raise YAMLSafetyError(f"YAML document exceeds maximum node count ({limit:,})")
            if isinstance(node, dict):
                stack.extend(node.values())
            elif isinstance(node, list):
                stack.extend(node)

    # -- public loading API --------------------------------------------------

    def load(self, path: Path) -> tuple[dict[str, Any], SourceMap]:
        """Load a YAML file and return parsed dict + source position map."""
        with path.open("r", encoding="utf-8") as handle:
            content = handle.read()
        self._check_yaml_safety(content)
        data = self._parser().load(content)
        if data is None:
            return {}, SourceMap()
        self._check_node_count(data)
        source_map = SourceMap()
        self._extract_positions(data, str(path), "", source_map)
        return self._to_plain_dict(data), source_map

    def load_string(
        self, content: str, filename: str = "<string>"
    ) -> tuple[dict[str, Any], SourceMap]:
        """Load YAML from a string."""
        self._check_yaml_safety(content)
        data = self._parser().load(content)
        if data is None:
            return {}, SourceMap()
        self._check_node_count(data)
        source_map = SourceMap()
        self._extract_positions(data, filename, "", source_map)
        return self._to_plain_dict(data), source_map

    def _extract_positions(
        self,
        data: Any,
        filename: str,
        prefix: str,
        source_map: SourceMap,
    ) -> None:
        """Recursively extract source positions from ruamel.yaml nodes."""
        if isinstance(data, CommentedMap):
            for key in data:
                key_path = f"{prefix}.{key}" if prefix else str(key)
                # Try to get position for this key from ruamel.yaml's lc object
                try:
                    lc = data.lc
                    # lc.key() returns a callable in newer ruamel.yaml
                    key_positions = lc.key(key)
                    if key_positions:
                        line, col = key_positions
                        source_map.add(
                            key_path,
                            SourceSpan(file=filename, line=line + 1, column=col + 1),
                        )
                except (AttributeError, KeyError, TypeError):
                    # Fallback: use the map's own position
                    try:
                        lc = data.lc
                        source_map.add(
                            key_path,
                            SourceSpan(file=filename, line=lc.line + 1, column=lc.col + 1),
                        )
                    except (AttributeError, TypeError):
                        pass
                self._extract_positions(data[key], filename, key_path, source_map)
        elif isinstance(data, CommentedSeq):
            for i, item in enumerate(data):
                item_path = f"{prefix}[{i}]"
                try:
                    lc = data.lc
                    item_pos = lc.item(i)
                    if item_pos:
                        line, col = item_pos
                        source_map.add(
                            item_path,
                            SourceSpan(file=filename, line=line + 1, column=col + 1),
                        )
                except (AttributeError, KeyError, TypeError):
                    pass
                self._extract_positions(item, filename, item_path, source_map)

    def load_value(self, content: str) -> Any:
        """Load YAML from a string as its plain value, whatever its root is.

        A mapping, a list or a scalar, and ``None`` for an empty document, where
        :meth:`load_string` makes every root that is not a mapping ``{}``. The
        same safety checks, without source positions.
        """
        self._check_yaml_safety(content)
        data = self._parser().load(content)
        self._check_node_count(data)
        return self._to_plain_value(data)

    def _to_plain_dict(self, data: Any) -> dict[str, Any]:
        """Convert ruamel.yaml CommentedMap/Seq to plain Python dict/list."""
        if isinstance(data, CommentedMap):
            return {str(k): self._to_plain_value(v) for k, v in data.items()}
        if isinstance(data, dict):
            return {str(k): self._to_plain_value(v) for k, v in data.items()}
        return {}

    def _to_plain_value(self, data: Any) -> Any:
        if isinstance(data, CommentedMap):
            return {str(k): self._to_plain_value(v) for k, v in data.items()}
        if isinstance(data, CommentedSeq):
            return [self._to_plain_value(item) for item in data]
        if isinstance(data, dict):
            return {str(k): self._to_plain_value(v) for k, v in data.items()}
        if isinstance(data, list):
            return [self._to_plain_value(item) for item in data]
        return data


def pin_decimal_digits(raw: Any) -> Any:
    """A plain copy of *raw* whose ``decimal`` filter values carry their digits as text.

    A float leaves this loader carrying the digits it was written with, and
    loses them at the first JSON or YAML writer, which writes the double:
    ``1.0000000000000001`` comes back 1.0. Before raw OBML is handed on (the
    OSI converter writes it into JSON metadata and SQL text), each ``decimal``
    ``valueFloat`` with known digits becomes ``valueString`` holding them,
    which every writer keeps. A value whose digits are unknown is left as it
    is, for the reader to refuse. Other floats come back as plain ``float``.
    """
    if isinstance(raw, dict):
        out = {key: pin_decimal_digits(value) for key, value in raw.items()}
        if raw.get("dataType") == "decimal" and raw.get("valueFloat") is not None:
            exact = exact_decimal(raw["valueFloat"])
            if exact is not None:
                del out["valueFloat"]
                out["valueString"] = format(exact, "f")
        return out
    if isinstance(raw, list):
        return [pin_decimal_digits(item) for item in raw]
    if isinstance(raw, float):
        return float(raw)
    return raw


class _WrittenFloat(float):
    """A float that can carry the digits it was written with."""


class _DigitKeepingSafeLoader(yaml.SafeLoader):
    """PyYAML's safe loader, keeping each float's written digits like
    :class:`_DigitKeepingConstructor` does for the tracked loader."""


def _construct_written_float(loader: yaml.SafeLoader, node: yaml.ScalarNode) -> float:
    value = _WrittenFloat(loader.construct_yaml_float(node))
    setattr(value, SOURCE_TEXT_ATTR, node.value)
    return value


_DigitKeepingSafeLoader.add_constructor("tag:yaml.org,2002:float", _construct_written_float)


def load_yaml_keeping_decimals(text: str) -> Any:
    """``yaml.safe_load`` for OBML on its way out (the OSI converter), with
    ``decimal`` filter values pinned to their written digits.

    See :func:`pin_decimal_digits`; the result holds only plain types.
    """
    return pin_decimal_digits(yaml.load(text, Loader=_DigitKeepingSafeLoader))
