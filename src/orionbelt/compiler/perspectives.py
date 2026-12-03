# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Perspectives: a query in one names only what it lists.

A perspective (``SemanticModel.perspectives``) is a named subset of a model's
dimensions, measures, metrics and rules. A query that names one
(``QueryObject.perspective``) is refused for every dimension, measure or metric
it names outside it (``NOT_IN_PERSPECTIVE``), and for every column, which a
perspective has none of. The measures and metrics it lists still read what
they are built on: only the names the query writes are checked.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import TypeVar

from orionbelt.compiler.resolution import ResolutionError
from orionbelt.models.errors import SemanticError
from orionbelt.models.query import (
    CoalesceDimension,
    DimensionRef,
    QueryFilter,
    QueryFilterGroup,
    QueryFilterItem,
    QueryObject,
)
from orionbelt.models.semantic import Perspective, SemanticModel
from orionbelt.models.suggestions import artefact_kind, suggest_names

_T = TypeVar("_T")


def unknown_perspective(model: SemanticModel, name: str) -> SemanticError:
    """The error for a perspective *model* does not declare."""
    declared = sorted(model.perspectives)
    listed = ", ".join(f"'{p}'" for p in declared) if declared else "none"
    return SemanticError(
        code="UNKNOWN_PERSPECTIVE",
        message=f"Unknown perspective '{name}'. The model's perspectives: {listed}",
        path="perspective",
        suggestions=suggest_names(name, dict.fromkeys(declared, ())),
        context={"perspective": name, "perspectives": declared},
    )


def get_perspective(model: SemanticModel, name: str) -> Perspective:
    """The perspective *name* of *model*; :class:`ResolutionError` if it has none."""
    perspective = model.perspectives.get(name)
    if perspective is None:
        raise ResolutionError([unknown_perspective(model, name)])
    return perspective


def members(model: SemanticModel, perspective: Perspective, kind: str) -> dict[str, list[str]]:
    """The perspective's artefacts of *kind*, each with its synonyms."""
    if kind == "dimension":
        found: dict[str, object] = dict(model.dimensions)
    elif kind == "measure":
        found = dict(model.effective_measures)
    else:
        found = dict(model.metrics)
    return {
        name: list(getattr(found[name], "synonyms", []))
        for name in getattr(perspective, f"{kind}s")
        if name in found
    }


def check_query(query: QueryObject, model: SemanticModel) -> None:
    """Refuse *query* for every name outside its perspective, if it names one."""
    if query.perspective is None:
        return
    perspective = get_perspective(model, query.perspective)
    errors = [
        error
        for path, field in _named(query)
        if (error := _outside(model, query.perspective, perspective, path, field)) is not None
    ]
    if errors:
        raise ResolutionError(errors)


def scoped_suggestions(
    errors: list[SemanticError], model: SemanticModel, name: str
) -> list[SemanticError]:
    """*errors* suggesting no dimension, measure or metric outside perspective *name*.

    An unknown name is reported by the compiler with suggestions from the
    whole model; inside a perspective, one of its own is what is meant.
    """
    perspective = model.perspectives.get(name)
    if perspective is None:
        return errors
    scoped: list[SemanticError] = []
    for error in errors:
        kept = [s for s in error.suggestions if _suggestable(model, perspective, s)]
        scoped.append(
            error if kept == error.suggestions else error.model_copy(update={"suggestions": kept})
        )
    return scoped


def _suggestable(model: SemanticModel, perspective: Perspective, suggestion: str) -> bool:
    kind = artefact_kind(model, suggestion)
    return kind is None or perspective.has(kind, suggestion)


def _named(query: QueryObject) -> Iterator[tuple[str, str]]:
    """Every name *query* writes, with its path in the query."""
    select = query.select
    for i, dimension in enumerate(select.dimensions):
        if isinstance(dimension, CoalesceDimension):
            for j, member in enumerate(dimension.coalesce):
                yield f"select.dimensions[{i}].coalesce[{j}]", member
        else:
            yield f"select.dimensions[{i}]", dimension
    for i, measure in enumerate(select.measures):
        yield f"select.measures[{i}]", measure
    for i, field in enumerate(select.fields):
        yield f"select.fields[{i}]", field
    for clause in ("where", "having"):
        for i, item in enumerate(getattr(query, clause)):
            yield from _filter_names(item, f"{clause}[{i}]")
    for i, order in enumerate(query.order_by):
        yield f"orderBy[{i}]", order.field


def _filter_names(item: QueryFilterItem, path: str) -> Iterator[tuple[str, str]]:
    if isinstance(item, QueryFilterGroup):
        for i, child in enumerate(item.filters):
            yield from _filter_names(child, f"{path}.filters[{i}]")
        return
    assert isinstance(item, QueryFilter)
    yield path, item.field
    if item.subquery is not None:
        yield f"{path}.subquery", f"{item.subquery.data_object}."


def _outside(
    model: SemanticModel, name: str, perspective: Perspective, path: str, field: str
) -> SemanticError | None:
    """The error for *field* if it names an artefact outside the perspective."""
    reference = _reference(model, field)
    kind = artefact_kind(model, reference)
    if kind is not None:
        if perspective.has(kind, reference):
            return None
        return SemanticError(
            code="NOT_IN_PERSPECTIVE",
            message=f"The {kind} '{reference}' is not in perspective '{name}'",
            path=path,
            suggestions=suggest_names(reference, members(model, perspective, kind)),
            hint=f"Query it without the perspective, or add it to perspective '{name}'.",
            context={"perspective": name, kind: reference},
        )
    data_object = field.split(".", 1)[0].strip() if "." in field else None
    if data_object is not None and data_object in model.data_objects:
        return SemanticError(
            code="NOT_IN_PERSPECTIVE",
            message=(
                f"'{field.rstrip('.')}' reads data object '{data_object}', and perspective "
                f"'{name}' has only dimensions, measures and metrics"
            ),
            path=path,
            hint=f"Query it without the perspective, or use a dimension of perspective '{name}'.",
            context={"perspective": name, "dataObject": data_object},
        )
    # Not a name of the model: the compiler reports it.
    return None


def _reference(model: SemanticModel, field: str) -> str:
    """The artefact *field* names: a dimension at a grain (``'Order Date:month'``)
    names the dimension."""
    if field in model.dimensions or ":" not in field:
        return field
    try:
        return DimensionRef.parse(field).name
    except ValueError:
        return field


def perspective_view(model: SemanticModel, name: str) -> SemanticModel:
    """*model* as a listing in perspective *name* shows it.

    Its dimensions, measures (synthesized counts included), metrics and rules,
    in the model's order, the examples a query in it may run, and no data
    objects: a perspective has no columns. For listings only, never compiled.
    """
    perspective = get_perspective(model, name)
    measures = model.effective_measures

    def kept(declared: dict[str, _T], listed: list[str]) -> dict[str, _T]:
        return {n: item for n, item in declared.items() if n in listed}

    return model.model_copy(
        update={
            "data_objects": {},
            "dimensions": kept(model.dimensions, perspective.dimensions),
            "measures": kept(measures, perspective.measures),
            "metrics": kept(model.metrics, perspective.metrics),
            "rules": kept(model.rules, perspective.rules),
            "examples": [e for e in model.examples if _runs_in(e.query, model, name)],
            "expose_counts": False,
        }
    )


def _runs_in(query: dict[str, object], model: SemanticModel, name: str) -> bool:
    """Whether an example's *query* names only members of perspective *name*."""
    try:
        check_query(QueryObject.model_validate({**query, "perspective": name}), model)
    except (ResolutionError, ValueError):
        return False
    return True
