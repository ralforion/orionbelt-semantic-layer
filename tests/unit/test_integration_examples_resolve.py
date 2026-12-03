# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Every shipped query payload must resolve against the bundled model.

Two sources, same failure mode. The ``integrations/`` examples are what a user
copies first, and they referenced ``Country`` and ``Revenue``, names no bundled
model has ever exposed, so the first request of each quickstart answered
``UNKNOWN_SELECT_ITEM``. The ``tests/docker`` and ``tests/cloudrun`` suites hold
payloads too, and those are worse off: they need a running container or a live
deployment, so CI never runs them and a stale name there sits green until
somebody runs the suite by hand.

Nothing compiled any of it, because it lives in an OpenAPI spec, an n8n
workflow's JSON string body, fenced Markdown blocks, and curl bodies inside
shell scripts. Three rounds of correcting these by grep each missed instances,
which is the argument for extracting them mechanically.
"""

from __future__ import annotations

import contextlib
import functools
import json
import re
from pathlib import Path
from typing import Any

import pytest
from ruamel.yaml import YAML

from orionbelt.compiler.pipeline import CompilationPipeline
from orionbelt.compiler.resolution import ResolutionError
from orionbelt.models.query import QueryObject
from orionbelt.models.semantic import SemanticModel
from orionbelt.parser.loader import TrackedLoader
from orionbelt.parser.resolver import ReferenceResolver

_REPO = Path(__file__).resolve().parents[2]
_INTEGRATIONS = _REPO / "integrations"
_SHELL_SUITES = (_REPO / "tests" / "docker", _REPO / "tests" / "cloudrun")
_MODEL = _REPO / "examples" / "orionbelt_1_commerce.yaml"
_DEFAULT_TARGET: tuple[str, tuple[Path, ...]] = ("postgres", (_MODEL,))
#: A shell suite that runs models of its own sends its payloads to those, so they
#: are checked against them, in the dialect the models are written for. A
#: payload must resolve against one of the suite's models.
_SUITE_TARGETS: dict[str, tuple[str, tuple[Path, ...]]] = {
    "test_compose.sh": (
        "duckdb",
        tuple(sorted((_REPO / "tests" / "docker" / "compose_models").glob("*.yaml"))),
    ),
}


def _looks_like_a_query(obj: Any) -> bool:
    """A query object is a mapping with a ``select`` carrying dims or measures."""
    if not isinstance(obj, dict):
        return False
    select = obj.get("select")
    return isinstance(select, dict) and bool(
        select.get("dimensions") or select.get("measures") or select.get("fields")
    )


def _walk(node: Any) -> list[dict]:
    """Every query-shaped mapping anywhere inside a parsed document."""
    found: list[dict] = []
    if _looks_like_a_query(node):
        found.append(node)
    if isinstance(node, dict):
        for value in node.values():
            found.extend(_walk(value))
        # n8n embeds the request body as a JSON *string*.
        body = node.get("jsonBody")
        if isinstance(body, str):
            with contextlib.suppress(json.JSONDecodeError):
                found.extend(_walk(json.loads(body)))
    elif isinstance(node, list):
        for value in node:
            found.extend(_walk(value))
    return found


def _json_objects_in_shell(text: str) -> list[dict]:
    """Every JSON object containing a ``select`` embedded in a shell script.

    The payloads sit in curl bodies, sometimes escaped (``\\"measures\\"``) where
    the script nests them inside a larger JSON string. Brace-matching from each
    ``{`` that opens an object mentioning ``"select"`` is enough, and anything
    that does not parse is skipped rather than guessed at.
    """
    plain = text.replace('\\"', '"')
    found: list[dict] = []
    for start in (m.start() for m in re.finditer(r"\{", plain)):
        depth = 0
        for end, ch in enumerate(plain[start:], start):
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    blob = plain[start : end + 1]
                    if '"select"' in blob:
                        with contextlib.suppress(json.JSONDecodeError):
                            parsed = json.loads(blob)
                            if _looks_like_a_query(parsed):
                                found.append(parsed)
                    break
    return found


Example = tuple[str, dict, str, tuple[Path, ...]]


def _collect() -> list[Example]:
    """(source label, query, dialect, models) for every shipped example."""
    out: list[Example] = []
    yaml = YAML(typ="safe")
    for path in sorted(_INTEGRATIONS.rglob("*")):
        if path.suffix in {".json", ".yaml", ".yml"}:
            try:
                doc = (
                    json.loads(path.read_text())
                    if path.suffix == ".json"
                    else yaml.load(path.read_text())
                )
            except Exception:  # noqa: BLE001 - a malformed doc is another test's problem
                continue
            for i, q in enumerate(_walk(doc)):
                out.append((f"{path.relative_to(_REPO)}#{i}", q, *_DEFAULT_TARGET))
        elif path.suffix == ".md":
            for i, block in enumerate(
                re.findall(r"```(?:json)?\n(.*?)```", path.read_text(), re.S)
            ):
                try:
                    doc = json.loads(block)
                except json.JSONDecodeError:
                    continue
                for j, q in enumerate(_walk(doc)):
                    out.append((f"{path.relative_to(_REPO)}#{i}.{j}", q, *_DEFAULT_TARGET))
    for suite in _SHELL_SUITES:
        for path in sorted(suite.glob("*.sh")):
            target = _SUITE_TARGETS.get(path.name, _DEFAULT_TARGET)
            for i, q in enumerate(_json_objects_in_shell(path.read_text())):
                out.append((f"{path.relative_to(_REPO)}#{i}", q, *target))
    return out


_EXAMPLES = _collect()

# The shell suites deliberately send unresolvable names to assert a 4xx. Those
# payloads are held to the opposite expectation rather than skipped.
_SENTINELS = ("NonExistent", "Fake Measure")


def _is_deliberately_invalid(query: dict) -> bool:
    return any(s in json.dumps(query) for s in _SENTINELS)


_POSITIVE = [e for e in _EXAMPLES if not _is_deliberately_invalid(e[1])]
_NEGATIVE = [e for e in _EXAMPLES if _is_deliberately_invalid(e[1])]
_ARGS = ("label", "query", "dialect", "models")


@functools.cache
def _load(path: Path) -> SemanticModel:
    raw, src = TrackedLoader().load(path)
    resolved, result = ReferenceResolver().resolve(raw, src)
    assert resolved is not None, result.errors
    return resolved


def _resolution_error(query: dict, dialect: str, path: Path) -> ResolutionError | None:
    """The error compiling ``query`` against the model at ``path`` raises, if any."""
    try:
        CompilationPipeline().compile(QueryObject(**query), _load(path), dialect)
    except ResolutionError as exc:
        return exc
    return None


def test_examples_were_actually_found() -> None:
    """Guard the guard: a broken extractor would make every case below vacuous."""
    assert len(_EXAMPLES) >= 3, f"expected to find query examples, got {len(_EXAMPLES)}"
    assert _NEGATIVE, "the deliberately-invalid payloads disappeared from the shell suites"
    for suite, (_, models) in _SUITE_TARGETS.items():
        assert models, f"the models {suite} runs were not found"


@pytest.mark.parametrize(_ARGS, _POSITIVE, ids=[e[0] for e in _POSITIVE])
def test_a_shipped_example_resolves(
    label: str, query: dict, dialect: str, models: tuple[Path, ...]
) -> None:
    """The names in it must exist in the model the payload is sent to: the one the
    quickstart tells you to load, or the suite's own."""
    errors = {path.name: _resolution_error(query, dialect, path) for path in models}
    assert None in errors.values(), errors


@pytest.mark.parametrize(_ARGS, _NEGATIVE, ids=[e[0] for e in _NEGATIVE])
def test_a_deliberately_invalid_payload_still_fails(
    label: str, query: dict, dialect: str, models: tuple[Path, ...]
) -> None:
    """The shell suites assert a 4xx for these, so they must stay unresolvable.

    Checked rather than merely excluded: if one of these names ever became real,
    the suite's error-handling case would pass for the wrong reason.
    """
    for path in models:
        assert _resolution_error(query, dialect, path) is not None, path.name


# Names the bundled model does not expose, which nonetheless kept turning up in
# prose. The compile tests above cannot catch these: a tool *description* is not
# a query, so nothing parses it - but it is prompt metadata handed to an LLM,
# and an example field name in it steers the calls the agent generates. The
# sentinels stay allowed; the suites need them to assert a 4xx.
_RETIRED_NAMES = (
    "Country",
    "Revenue",
    "Order Count",
    "Order Date",
    "Order ID",
    "Average Price",
    "Total Sales Qty",
    "Total Purchase Qty",
    "Running Total Sales",
    "Rolling 3m Sales",
)
_PROSE_FILES = sorted(
    p
    for p in _INTEGRATIONS.rglob("*")
    if p.suffix in {".md", ".json", ".yaml", ".yml", ".py", ".ts"}
)


@pytest.mark.parametrize("path", _PROSE_FILES, ids=lambda p: str(p.relative_to(_REPO)))
def test_no_retired_name_survives_anywhere(path: Path) -> None:
    """Including in prose, where a stale example name misleads an agent."""
    text = path.read_text()
    offenders: list[str] = []
    for name in _RETIRED_NAMES:
        # Whole-word, and not merely the prefix of a name that IS real
        # ("Country" must not match "Country Name", "Revenue" is retired outright).
        for m in re.finditer(rf"\b{re.escape(name)}\b", text):
            tail = text[m.end() : m.end() + 6]
            if name == "Country" and tail.startswith(" Name"):
                continue
            line = text[: m.start()].count("\n") + 1
            offenders.append(f"{name!r} at line {line}")
    assert not offenders, (
        f"{path.relative_to(_REPO)} names dimensions/measures the bundled model "
        f"does not expose: {offenders}"
    )
