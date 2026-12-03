# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Artefacts Composability Resolution (ACR) endpoints.

Given an anchor (a whole in-progress query, or one or more named artefacts),
return the artefacts that can still be added to the query and yield a valid,
fanout-free result. See ``design/PLAN_graph_reasoning.md``.

Session-scoped routes under /sessions/{session_id}/models/{model_id}/.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query

from orionbelt.api.deps import get_session_manager
from orionbelt.api.routers.model_api import PerspectiveParam, _scope
from orionbelt.api.schemas import ComposablesResponse
from orionbelt.compiler.composability import (
    ComposablesResult,
    resolve_composables_for_anchors,
    resolve_composables_for_query,
)
from orionbelt.compiler.perspectives import perspective_view
from orionbelt.models.query import QueryObject
from orionbelt.models.semantic import SemanticModel
from orionbelt.service.session_manager import SessionManager

router = APIRouter()


def _to_response(result: ComposablesResult) -> ComposablesResponse:
    return ComposablesResponse(
        anchorObjects=result.anchor_objects,
        dimensions=result.dimensions,
        measures=result.measures,
        metrics=result.metrics,
        cflMeasures=result.cfl_measures,
        cflMetrics=result.cfl_metrics,
    )


def build_composables(
    model: SemanticModel,
    *,
    query: QueryObject | None = None,
    anchors: list[str] | None = None,
    anchor_type: str | None = None,
    perspective: str | None = None,
) -> ComposablesResponse:
    """Resolve composables from either a query body or named anchors.

    In a *perspective*, only its members are listed; what composes is judged
    on the whole model.
    """
    if query is not None:
        response = _to_response(resolve_composables_for_query(model, query))
    else:
        response = _to_response(resolve_composables_for_anchors(model, anchors or [], anchor_type))
    if perspective is None:
        return response
    view = perspective_view(model, perspective)
    return response.model_copy(
        update={
            "dimensions": [n for n in response.dimensions if n in view.dimensions],
            "measures": [n for n in response.measures if n in view.measures],
            "metrics": [n for n in response.metrics if n in view.metrics],
            "cfl_measures": [n for n in response.cfl_measures if n in view.measures],
            "cfl_metrics": [n for n in response.cfl_metrics if n in view.metrics],
        }
    )


@router.post(
    "/{session_id}/models/{model_id}/composables",
    response_model=ComposablesResponse,
    tags=["model-discovery"],
)
async def composables_for_query(
    session_id: str,
    model_id: str,
    query: QueryObject,
    mgr: SessionManager = Depends(get_session_manager),  # noqa: B008
) -> ComposablesResponse:
    """Resolve artefacts composable with an in-progress query (query-as-anchor).

    In the query's perspective, else the session's.
    """
    model, perspective = _scope(session_id, model_id, query.perspective, mgr)
    return build_composables(model, query=query, perspective=perspective)


@router.get(
    "/{session_id}/models/{model_id}/composables",
    response_model=ComposablesResponse,
    tags=["model-discovery"],
)
async def composables_for_anchors(
    session_id: str,
    model_id: str,
    anchor: Annotated[list[str], Query()] = [],  # noqa: B006 — FastAPI query list
    anchor_type: Annotated[str | None, Query(alias="anchorType")] = None,
    perspective: PerspectiveParam = None,
    mgr: SessionManager = Depends(get_session_manager),  # noqa: B008
) -> ComposablesResponse:
    """Resolve artefacts composable with one or more named anchors."""
    model, scope = _scope(session_id, model_id, perspective, mgr)
    return build_composables(model, anchors=anchor, anchor_type=anchor_type, perspective=scope)
