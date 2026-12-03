# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Model-loading helpers extracted from the session router."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException

from orionbelt.api.deps import (
    are_curated_extensions_enabled,
    get_curated_model_yaml,
    get_db_vendor,
    is_query_execute_enabled,
)
from orionbelt.api.warnings_adapter import (
    error_info_to_detail,
    error_info_to_warning,
    health_summary_to_response,
)
from orionbelt.models.semantic import SemanticModel
from orionbelt.parser.loader import TrackedLoader, YAMLSafetyError
from orionbelt.service.curated_extensions import CuratedExtensionError, check_fragment
from orionbelt.service.model_store import (
    ErrorInfo,
    LoadResult,
    ModelCapacityError,
    ModelStore,
    ModelValidationError,
)
from orionbelt.service.session_manager import SessionManager

#: What curated mode allows a session to load, said in every refusal of a load.
CURATED_LOAD_RULE = (
    "a session may only load a fragment with measures and metrics that inherits a "
    "curated model (inherits, or inherits_curated with its name)"
)


def _load_obml(store: ModelStore, yaml_str: str | None = None, **kwargs: Any) -> LoadResult:
    """Load OBML into the store, mapping store errors to HTTP responses.

    Shared by the plain OBML upload and the OSI-converted upload so both
    surface capacity (429) and validation (422) failures identically. Where
    queries execute, a data source the model names must be configured.
    """
    execution_dialect = get_db_vendor() if is_query_execute_enabled() else None
    try:
        return store.load_model(yaml_str, execution_dialect=execution_dialect, **kwargs)
    except ModelCapacityError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from None
    except ModelValidationError as exc:
        raise model_validation_http_error(exc) from None


def model_validation_http_error(exc: ModelValidationError) -> HTTPException:
    """The 422 for a model that fails validation, keeping each error's repair.

    ``hint``, ``suggestions`` and ``context`` reach the caller in ``errors``
    (the validation endpoint's shape), and the one-line ``message`` carries
    them too for clients that only print it.
    """
    error_lines = "; ".join(e.as_text() for e in exc.errors)
    return HTTPException(
        status_code=422,
        detail={
            "message": f"Invalid OBML model: {error_lines}",
            "errors": [error_info_to_detail(e).model_dump(exclude_none=True) for e in exc.errors],
            "warnings": [
                error_info_to_detail(w).model_dump(exclude_none=True) for w in exc.warnings
            ],
        },
    )


def _model_load_fields(result: LoadResult) -> dict[str, Any]:
    """Shared kwargs for (OSI)ModelLoadResponse from a store LoadResult."""
    return {
        "model_id": result.model_id,
        "data_objects": result.data_objects,
        "dimensions": result.dimensions,
        "measures": result.measures,
        "metrics": result.metrics,
        "warnings": [error_info_to_warning(w) for w in result.warnings],
        "model_load": result.model_load,
        "health": health_summary_to_response(result.health),
    }


@dataclass(frozen=True)
class CuratedBase:
    """The curated model a fragment builds on: resolved, and as loaded."""

    model: SemanticModel
    raw: dict[str, object]


def curated_refusal(code: str, message: str) -> HTTPException:
    """The 403 for a load or removal curated mode refuses, with a stable code."""
    return HTTPException(status_code=403, detail={"code": code, "message": message})


def curated_base(
    mgr: SessionManager,
    store: ModelStore,
    session_id: str,
    *,
    inherits: str | None,
    inherits_curated: str | None,
) -> CuratedBase:
    """The curated model a load in curated mode builds on, or the error refusing it.

    ``inherits`` names a curated model in ``store`` (the copy a new session
    starts with), ``inherits_curated`` a curated model by name. A model
    extended from a curated one is no base: a fragment always builds on the
    curated model itself.
    """
    if not are_curated_extensions_enabled():
        raise curated_refusal(
            "CURATED_EXTENSIONS_DISABLED",
            "Single-model mode: model upload is disabled. Adding measures and metrics to "
            "the curated models (MODEL_FILES) is turned off on this server "
            "(CURATED_EXTENSIONS_ENABLED)",
        )
    if mgr.is_protected(session_id):
        raise curated_refusal(
            "CURATED_SESSION",
            f"Session '{session_id}' holds a curated model and takes no loads: load the "
            "fragment into a session of your own",
        )
    if inherits_curated:
        if get_curated_model_yaml(inherits_curated) is None:
            raise HTTPException(
                status_code=404, detail=f"Curated model '{inherits_curated}' not found"
            )
        curated_store = mgr.get_store(inherits_curated)
        [summary] = curated_store.list_models()
        return CuratedBase(
            model=curated_store.get_model(summary.model_id),
            raw=curated_store.get_raw(summary.model_id),
        )
    if inherits:
        try:
            model = store.get_model(inherits)
        except KeyError:
            raise HTTPException(status_code=404, detail=f"Model '{inherits}' not found") from None
        if not store.is_curated(inherits):
            raise curated_refusal(
                "CURATED_BASE_REQUIRED",
                f"Model '{inherits}' is not a curated model: a fragment builds on the "
                "curated model itself, not on a model extended from one. To change a "
                "fragment, load the corrected one over the curated model",
            )
        return CuratedBase(model=model, raw=store.get_raw(inherits))
    raise curated_refusal("CURATED_FRAGMENT_REQUIRED", f"In curated mode {CURATED_LOAD_RULE}")


def load_curated_fragment(
    store: ModelStore,
    base: CuratedBase,
    *,
    yaml_str: str | None,
    raw_dict: object = None,
    extends: list[str] | None = None,
    datasource: str | None = None,
) -> LoadResult:
    """Load a fragment that adds measures and metrics to ``base`` into ``store``.

    Refused with 403 when it does more (``service/curated_extensions.py``),
    with 422 when the extended model does not validate.
    """
    if extends:
        raise curated_refusal(
            "CURATED_FRAGMENT_KEYS", f"extends is not allowed: {CURATED_LOAD_RULE}"
        )
    if datasource is not None:
        raise curated_refusal(
            "CURATED_DATASOURCE",
            "A fragment over a curated model runs on the curated model's data source; "
            "datasource is not allowed",
        )
    parsed = raw_dict if raw_dict is not None else _parse_fragment(yaml_str or "")
    try:
        fragment = check_fragment(parsed, base.model)
    except CuratedExtensionError as exc:
        raise curated_refusal(exc.code, exc.message) from None
    return _load_obml(
        store, raw_dict=fragment, inherits_raw=_in_every_perspective(base.raw, fragment)
    )


def _in_every_perspective(raw: dict[str, object], fragment: dict[str, object]) -> dict[str, object]:
    """The curated model's *raw* form, with *fragment*'s measures and metrics in
    each of its perspectives.

    A perspective scopes what the curated model offers; what a session adds on
    top of it is the session's own, so a query in a perspective may name it.
    """
    perspectives = raw.get("perspectives")
    if not isinstance(perspectives, dict) or not perspectives:
        return raw
    added = {
        key: list(section)
        for key in ("measures", "metrics")
        if isinstance(section := fragment.get(key), dict) and section
    }
    widened = {
        name: (
            {**entry, **{key: [*entry.get(key, []), *names] for key, names in added.items()}}
            if isinstance(entry, dict)
            else entry
        )
        for name, entry in perspectives.items()
    }
    return {**raw, "perspectives": widened}


def _parse_fragment(yaml_str: str) -> object:
    """Parse a fragment as a model upload is parsed, keeping a root that is no mapping.

    A YAML error raises the 422 a model upload raises; the shape is
    :func:`check_fragment`'s to judge.
    """
    try:
        return TrackedLoader().load_value(yaml_str)
    except YAMLSafetyError as exc:
        error = ErrorInfo(code="YAML_SAFETY_ERROR", message=str(exc))
        raise model_validation_http_error(ModelValidationError([error], [])) from None
    except Exception as exc:
        error = ErrorInfo(code="YAML_PARSE_ERROR", message=str(exc))
        raise model_validation_http_error(ModelValidationError([error], [])) from None
