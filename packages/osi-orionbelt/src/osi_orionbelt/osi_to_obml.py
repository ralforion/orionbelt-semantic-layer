"""OSI → OBML conversion (the :class:`OSItoOBML` direction).

Extracted verbatim from ``converter.py``; see that module for the package-level
docstring and the shared constants in :mod:`osi_orionbelt._common`.
"""

from __future__ import annotations

import json
import re
import struct
from collections.abc import Callable
from decimal import Decimal, InvalidOperation
from typing import Any

import sqlglot
from sqlglot import expressions as exp
from sqlglot.tokens import TokenType

from osi_orionbelt._common import (
    _INTERNAL_VENDORS,
    _NON_SQL_DIALECTS,
    _OBML_VENDOR_READ,
    _OSI_DIALECT_TO_SQLGLOT,
    _OSI_VERSION,
    _PRESENTATION_KEYS,
    _SQL_PARSEABLE_DIALECTS,
    _VENDOR_OSI,
    OSI_DATATYPE_TO_OBML_ABSTRACT,
    OSI_DATATYPE_TO_OBML_PHYSICAL,
    OSI_TO_OBML_TYPE,
    physical_code,
)
from osi_orionbelt._field_expressions import (
    NotRepresentableError,
    is_sibling_name,
    obml_tree,
    obml_unreadable_text,
    render_obml,
    unreadable,
    unreadable_operator,
    whole_unit_counts,
)
from osi_orionbelt._field_names import (
    FIELD_NAMES_COLUMN,
    FIELD_NAMES_KEY,
    field_collisions,
    rename_keys,
    rename_metric,
)
from osi_orionbelt._ossie_parse import parse_sql
from osi_orionbelt._ossie_v03 import SCOPE_KEY, SOURCE_MEASURE_KEY, UNREADABLE_KEY, to_internal
from osi_orionbelt._portable import matching_names

# sqlglot aggregate ``sql_name()`` -> OBML aggregation, for the aggregates OBML
# models as a *single-column* measure. Multi-argument aggregates OBML also
# supports (``CORR``, ``COVAR_POP``, ``REGR_SLOPE``, ...) are intentionally
# absent: they need a two-column measure, so they are preserved rather than
# emitted with a dropped argument (see ``_agg_arg``). ``COUNT(DISTINCT ...)``
# maps to ``count`` with the distinct flag carried separately. Note the name
# normalisation: sqlglot renders ``VAR_POP`` as ``VARIANCE_POP``.
_SQLGLOT_AGG_TO_OBML = {
    "SUM": "sum",
    "COUNT": "count",
    "AVG": "avg",
    "MIN": "min",
    "MAX": "max",
    "ANY_VALUE": "any_value",
    "MEDIAN": "median",
    "MODE": "mode",
    "STDDEV": "stddev",
    "STDDEV_POP": "stddev_pop",
    "VARIANCE": "variance",
    "VARIANCE_POP": "var_pop",
}

# Aggregates sqlglot parses as a generic ``exp.Anonymous`` (not ``exp.AggFunc``),
# keyed by upper-cased function name. Single-argument only: ``LISTAGG(col)`` is a
# measure; ``LISTAGG(col, delimiter)`` carries a delimiter OBML can't model here,
# so it is preserved (see ``_agg_arg``).
_ANON_AGG_TO_OBML = {
    "LISTAGG": "listagg",
}

# Aggregations that ignore NULL inputs, for which ``AGG(x) FILTER (WHERE p)`` is
# ``AGG(CASE WHEN p THEN x END)``. ``any_value`` keeps NULLs on Databricks, and
# ``mode`` and ``listagg`` are not relied on to skip them.
_IGNORES_NULLS = frozenset(
    {"sum", "count", "avg", "min", "max", "median", "stddev", "stddev_pop", "variance"}
    | {"var_pop", "percentile_cont", "percentile_disc"}
)

# Exact percentile aggregates, keyed by the sqlglot node: the ordered-set form
# ``PERCENTILE_CONT(p) WITHIN GROUP (ORDER BY x)`` parses as a ``WithinGroup``
# over one of these with the fraction as its only argument; the two-argument
# form (DuckDB ``quantile_cont(x, p)``) as the node itself; Spark's exact
# ``percentile(x, p)`` as ``Quantile``. ``APPROX_PERCENTILE`` (an
# ``ApproxQuantile``) is not listed: it is first rewritten to the exact
# aggregate it estimates (``_APPROX_PERCENTILE_AS``), with a warning.
_PERCENTILE_AGGS: dict[type[exp.Expr], str] = {
    exp.PercentileCont: "percentile_cont",
    exp.PercentileDisc: "percentile_disc",
    exp.Quantile: "percentile_cont",
}

# What an approximate percentile estimates, per source dialect, as the exact
# two-argument node ``_PERCENTILE_AGGS`` imports. Snowflake's
# ``APPROX_PERCENTILE`` is a t-digest estimate that interpolates between
# values: ``percentile_cont``. Databricks' ``approx_percentile`` returns "the
# smallest value in the ordered col values such that no more than percentage of
# col values is less than the value or equal to that value", a value of the
# column: ``percentile_disc``. Other dialects do not parse one as an
# ``ApproxQuantile`` and preserve the metric.
_APPROX_PERCENTILE_AS: dict[str, type[exp.PercentileCont] | type[exp.PercentileDisc]] = {
    "snowflake": exp.PercentileCont,
    "databricks": exp.PercentileDisc,
}

# The names sqlglot reads as a ``_PERCENTILE_AGGS`` node. It drops a third
# argument from each (see ``_drops_percentile_arguments``).
_PERCENTILE_NAMES = frozenset(
    {
        "PERCENTILE",
        "PERCENTILE_CONT",
        "PERCENTILE_DISC",
        "QUANTILE",
        "QUANTILE_CONT",
        "QUANTILE_DISC",
    }
)


def _ai_context(value: Any) -> dict[str, Any]:
    """An Ossie ``ai_context`` as an object: a plain string is its instructions."""
    if isinstance(value, str):
        return {"instructions": value} if value else {}
    return dict(value) if isinstance(value, dict) else {}


def _keep_ai_context(target: dict[str, Any], ai_context: dict[str, Any]) -> None:
    """Keep the ``ai_context`` OBML has no slot for on *target*, for the export."""
    if ai_context:
        target.setdefault("customExtensions", []).append(
            {"vendor": _VENDOR_OSI, "data": json.dumps({"obml_ai_context": ai_context})}
        )


def _keep_dataset_metric_name(target: dict[str, Any], osi_metric: dict) -> None:
    """Save the name of a source measure's dataset metric that the import renamed.

    The export writes an ``aggregation: measure`` measure over a column back as
    a metric of its dataset, under the dataset's own name for it, which another
    metric may name in ``AGG(dataset.metric)``.
    """
    scope = osi_metric.get(SCOPE_KEY)
    declared = scope.get("metric") if isinstance(scope, dict) else None
    original = declared.get("name") if isinstance(declared, dict) else None
    if not isinstance(original, str) or original == osi_metric.get("name"):
        return
    if str(target.get("aggregation", "")).lower() != "measure" or not target.get("columns"):
        return
    target.setdefault("customExtensions", []).append(
        {"vendor": _VENDOR_OSI, "data": json.dumps({"obml_dataset_metric_name": original})}
    )


def _keep_presentation(target: dict[str, Any], owner: dict[str, Any]) -> None:
    """Keep an Ossie field's or metric's display name and extended metadata on *target*."""
    shown = {key: owner[key] for key in _PRESENTATION_KEYS if owner.get(key)}
    if shown:
        target.setdefault("customExtensions", []).append(
            {"vendor": _VENDOR_OSI, "data": json.dumps({"obml_presentation": shown})}
        )


def _restore_concept_links(
    extras: dict, target: dict, key: str = "obml_external_concept_mappings"
) -> None:
    """Put stashed ``externalConceptMappings`` back on an OBML object.

    Extension data is opaque to ``validate_osi``, so a foreign payload may
    put anything under the key: only a list of mappings is accepted, and
    only its mapping-shaped entries. The OBML parser validates the rest.
    """
    links = extras.get(key)
    if isinstance(links, list):
        clean = [entry for entry in links if isinstance(entry, dict)]
        if clean:
            target["externalConceptMappings"] = clean


class _NameIndex:
    """The datasets and fields a metric's ``<dataset>.<field>`` references name.

    A name matches as the expression language resolves identifiers (see
    :func:`matching_names`): a quoted identifier exactly, else by its
    normalized form; a bare one regardless of case. Databricks compares even
    quoted identifiers regardless of case, so there each is read as bare. One
    that names nothing may name a physical code, regardless of case.
    """

    def __init__(
        self,
        datasets: list[str],
        dataset_codes: dict[str, list[str]],
        fields: dict[str, list[str]],
        field_codes: dict[str, dict[str, list[str]]],
    ) -> None:
        self.datasets = datasets
        self.dataset_codes = dataset_codes
        self.fields = fields
        self.field_codes = field_codes

    @staticmethod
    def _matching(
        ident: exp.Expr, read: str | None, names: list[str], codes: dict[str, list[str]]
    ) -> list[str]:
        quoted = bool(ident.args.get("quoted")) and read != "databricks"
        return matching_names(ident.name, quoted, names) or codes.get(ident.name.lower(), [])

    def resolve(self, column: exp.Column, read: str | None) -> tuple[str, str] | str:
        """The (dataset, field) *column* names, or why it names none: an
        empty string when nothing matches, a message when several do."""
        ds_hits = self._matching(column.args["table"], read, self.datasets, self.dataset_codes)
        if len(ds_hits) > 1:
            return f"is ambiguous: datasets {sorted(ds_hits)}"
        if not ds_hits:
            return ""
        ds = ds_hits[0]
        col_hits = self._matching(column.this, read, self.fields[ds], self.field_codes[ds])
        if len(col_hits) > 1:
            return f"is ambiguous: fields {sorted(col_hits)}"
        return (ds, col_hits[0]) if col_hits else ""


def _recounted(what: str, units: list[str]) -> str:
    """The warning for a whole-unit count imported as OBML's ``date_diff``."""
    return (
        f"RECOUNTED: {what} counts the whole {'s, '.join(units)}s elapsed "
        f"(Databricks' DATEDIFF with a unit, or TIMESTAMPDIFF), imported as OBML's "
        f"date_diff, which counts the boundaries crossed, the same on every engine. "
        f"The two differ where a unit is under way at either end: 23:00 to 01:00 the "
        f"next day is 0 days there and 1 day here, January 31 to February 28 is "
        f"0 months there and 1 month here."
    )


def _source_key(identifier: exp.Expr) -> str:
    """A source column as SQL compares it: a quoted name exactly, a bare one by case."""
    if isinstance(identifier, exp.Identifier) and identifier.quoted:
        return identifier.name
    return identifier.name.upper()


def _count_names(obml: dict[str, Any]) -> set[str]:
    """The names of the count measures OBML synthesizes for *obml*'s data objects."""
    if obml.get("exposeCounts") is False:
        return set()
    pattern = obml.get("countLabelPattern") or "{object} Count"
    return {
        (obj.get("countLabel") or pattern).replace("{object}", str(obj.get("name") or key))
        for key, obj in (obml.get("dataObjects") or {}).items()
        if isinstance(obj, dict) and obj.get("countable", True) is not False
    }


def _name_key(name: str) -> str:
    """A field or column name as a bare reference to it resolves: regardless of case."""
    return name.upper()


class _SiblingPlan:
    """The siblings one computed column reads, added to the data object on commit.

    A source column the expression reads is a column whose code is that
    column: a field computing exactly it, where its name can be a placeholder,
    or else a column added for it. Nothing is added until :meth:`commit`, so a
    field OBML cannot take leaves the data object as it was.
    """

    def __init__(
        self,
        columns: dict[str, Any],
        physical: dict[str, str],
        taken: set[str],
        infer_type: Callable[[dict], str],
    ) -> None:
        self._columns = columns
        self._physical = physical
        self._taken = taken
        self._infer_type = infer_type
        self._pending: dict[str, tuple[str, str]] = {}  # source key -> (name, code)
        self.siblings: dict[str, str] = {}  # sibling name -> its code

    def name_for(self, column: exp.Column) -> str:
        key = _source_key(column.this)
        existing = self._physical.get(key)
        if existing is not None and is_sibling_name(existing):
            name = existing
            self.siblings[name] = str(self._columns[name].get("code", ""))
            return name
        if key not in self._pending:
            self._pending[key] = (self._new_name(column.name), column.name)
        name, code = self._pending[key]
        self.siblings[name] = code
        return name

    def placeholder(self, column: exp.Column) -> exp.Expr:
        """``{name}`` for the sibling *column* reads."""
        return exp.var("{" + self.name_for(column) + "}")

    def _new_name(self, physical: str) -> str:
        """A free column name OBML can write as ``{name}``: the column, else ``source_...``."""
        taken = self._taken | {_name_key(n) for n, _ in self._pending.values()}
        stem = physical if is_sibling_name(physical) else "source_" + re.sub(r"\W+", "_", physical)
        name, number = stem, 2
        while _name_key(name) in taken:
            name = f"{stem}_{number}"
            number += 1
        return name

    def commit(self) -> list[tuple[str, str]]:
        """Add the planned columns; ``(name, code)`` of each one added."""
        added = []
        for key, (name, code) in self._pending.items():
            self._columns[name] = {
                "code": code,
                "abstractType": self._infer_type({"name": code}),
                "customExtensions": [
                    {"vendor": _VENDOR_OSI, "data": json.dumps({"obml_source_column": True})}
                ],
            }
            self._physical[key] = name
            self._taken.add(_name_key(name))
            added.append((name, code))
        return added


class OSItoOBML:
    """Convert an OSI semantic model YAML to OBML format."""

    def __init__(
        self, osi: dict, default_database: str = "ANALYTICS", default_schema: str = "PUBLIC"
    ):
        self.osi = osi
        self.default_database = default_database
        self.default_schema = default_schema
        self.warnings: list[str] = []
        # The exact aggregations the last decomposed metric's approximate
        # percentiles became (see ``_exact_percentiles``).
        self._approximated: list[str] = []
        # Whole-unit counts in the metric last decomposed (see whole_unit_counts).
        self._recounted: list[str] = []
        # OSI metrics that have no OBML representation (non-SQL dialect only,
        # or an expression our parser cannot decompose). Preserved verbatim
        # rather than dropped — see ``_preserve_unconverted_metric``.
        self._unconverted_metrics: list[dict] = []
        # Measures/metrics restored whole from an OBML definition stash; their
        # column references already use OBML column names.
        self._restored_names: set[str] = set()
        # Fields whose SQL stays as written, which OBML cannot read.
        self._unreadable_fields: set[tuple[str, str]] = set()
        # Dimensions over fields that carry no ``dimension`` marker.
        self._unmarked_dimensions: list[str] = []
        # The data objects being built, by name: a source measure adds its column.
        self._data_objects: dict[str, Any] = {}

    def _models(self) -> list[dict]:
        """The document's semantic models, in either document shape.

        A current Apache Ossie document is one model at the root. Earlier
        documents, including this converter's output before 0.5.0, wrap models
        in a ``semantic_model`` array, which is still read.
        """
        if "semantic_model" in self.osi:
            models = self.osi.get("semantic_model")
            return models if isinstance(models, list) else []
        if "datasets" in self.osi:
            return [self.osi]
        return []

    def _normalize_legacy_v01(self) -> None:
        """Promote OSI v0.1.x payloads to the v0.2 shape, in place.

        The v0.2 spec promotes ``primary_key`` and ``unique_keys`` to
        first-class dataset fields. v0.1.x serializers (including ours
        pre-bump) stash both under ``custom_extensions`` with vendor
        ``OBSL`` and keys ``obml_primary_key`` / ``obml_unique_keys``.
        This shim runs before parsing so the rest of the converter can
        assume v0.2 shape regardless of input version.

        No-op for documents that already declare ``version`` >= 0.2 or
        that have nothing to migrate.
        """
        version = str(self.osi.get("version", ""))
        if version and not version.startswith(("0.1", "0.0")):
            return  # already v0.2+ (or future) — nothing to do

        for model in self._models():
            for ds in model.get("datasets", []) or []:
                # Promote legacy primary_key / unique_keys from OBSL extras
                # only if the dataset doesn't already declare them.
                legacy = self._extract_obml_extras(ds)
                if not legacy:
                    continue
                if "primary_key" not in ds and legacy.get("obml_primary_key"):
                    pk = legacy["obml_primary_key"]
                    if isinstance(pk, list) and all(isinstance(c, str) for c in pk):
                        ds["primary_key"] = list(pk)
                if "unique_keys" not in ds and legacy.get("obml_unique_keys"):
                    uk = legacy["obml_unique_keys"]
                    if isinstance(uk, list) and all(
                        isinstance(g, list) and all(isinstance(c, str) for c in g) for g in uk
                    ):
                        ds["unique_keys"] = [list(g) for g in uk]

        if version.startswith(("0.0", "0.1")):
            self.warnings.append(
                f"OSI input declares version '{version}'; legacy v0.1.x "
                f"compatibility shim applied. Output target is v{_OSI_VERSION}."
            )

    def convert(self) -> dict:
        # Reset per-conversion accumulators so calling convert() twice on the
        # same instance is idempotent (no duplicated warnings or preserved
        # metrics). Both are populated as a side effect of conversion below.
        self.warnings = []
        self._unconverted_metrics = []
        self._unconverted_relationships: list[dict] = []
        # Dataset-scoped metrics kept back, with the dataset that declared them.
        self._unconverted_dataset_metrics: list[dict] = []
        self._restored_names = set()
        self._unreadable_fields = set()
        self._unmarked_dimensions = []

        # Ossie 0.3.0.dev0 shapes (``expression.sql``, dataset-scoped metrics,
        # ``nonportable_extensions``) become the 0.2 shape the rest reads.
        self.osi = to_internal(self.osi, self.warnings.append)
        # v0.1.x inputs need the legacy shim to promote pre-v0.2
        # custom_extensions into v0.2 first-class fields before we parse.
        self._normalize_legacy_v01()

        models = self._models()
        if not models:
            raise ValueError("No semantic model found in OSI input")

        if "semantic_model" in self.osi:
            self.warnings.append(
                "OSI input wraps its model in a 'semantic_model' array, which Apache "
                "Ossie replaced with one model at the document root (apache/ossie#383); "
                "read anyway."
            )
        # Take the first semantic model (OBML is a single-model format)
        model = models[0]
        if len(models) > 1:
            self.warnings.append(
                f"OSI contains {len(models)} semantic models; "
                f"only the first ('{model.get('name')}') is converted."
            )

        obml: dict[str, Any] = {"version": 1.0}

        # ── Model description ─────────────────────────────────────
        if model.get("description"):
            obml["description"] = model["description"]
        # OBML has no model-level ai_context; the export writes it back.
        _keep_ai_context(obml, _ai_context(model.get("ai_context")))

        # ── DataObjects ─────────────────────────────────────────────
        datasets = model.get("datasets", [])
        relationships = self._joinable_relationships(model.get("relationships", []))

        # Build lookup: dataset_name → dataset. Stashed on self so a relationship's
        # cardinality can be checked against each dataset's primary_key/unique_keys.
        ds_map = {ds["name"]: ds for ds in datasets}
        self._datasets_by_name = ds_map

        # The OBML joins, by the data object each belongs to (see ``_join_for``).
        joins_by_object: dict[str, list[dict[str, Any]]] = {}
        for rel in relationships:
            owner, join = self._join_for(rel)
            joins_by_object.setdefault(owner, []).append(join)

        data_objects: dict[str, Any] = {}
        for ds in datasets:
            do_name, do_obj = self._convert_dataset(ds, joins_by_object)
            data_objects[do_name] = do_obj

        obml["dataObjects"] = data_objects
        self._data_objects = data_objects

        # ── Dimensions (every OSI field, those marked as dimensions first) ──
        dimensions = self._extract_dimensions(datasets)
        if dimensions:
            obml["dimensions"] = dimensions

        # ── Measures & Metrics ──────────────────────────────────────
        osi_metrics = model.get("metrics", [])
        measures, metrics = self._convert_metrics(osi_metrics, ds_map)
        if measures:
            obml["measures"] = measures
        if metrics:
            obml["metrics"] = metrics

        # Metrics that have no OBML representation are not dropped: stash the
        # original OSI metric verbatim under the OSI vendor so the reverse
        # (OBML -> OSI) direction re-emits them and a full OSI -> OBML -> OSI
        # roundtrip stays lossless. They are not queryable in OBML; a LOSSY
        # warning was already recorded per metric.
        if (
            self._unconverted_metrics
            or self._unconverted_relationships
            or self._unconverted_dataset_metrics
        ):
            stash: dict[str, Any] = {FIELD_NAMES_KEY: FIELD_NAMES_COLUMN}
            if self._unconverted_metrics:
                stash["obml_unconverted_metrics"] = self._unconverted_metrics
            if self._unconverted_dataset_metrics:
                stash["obml_unconverted_dataset_metrics"] = self._unconverted_dataset_metrics
            if self._unconverted_relationships:
                stash["obml_unconverted_relationships"] = self._unconverted_relationships
            obml.setdefault("customExtensions", []).append(
                {"vendor": _VENDOR_OSI, "data": json.dumps(stash)}
            )

        # ── Restore model-level properties from custom_extensions ────
        for ext in model.get("custom_extensions", []):
            if ext.get("vendor_name") in _OBML_VENDOR_READ:
                try:
                    ext_data = json.loads(ext.get("data", "{}"))
                    if ext_data.get("obml_filters"):
                        obml["filters"] = ext_data["obml_filters"]
                    if ext_data.get("obml_settings"):
                        obml["settings"] = ext_data["obml_settings"]
                    if ext_data.get("obml_owner"):
                        obml["owner"] = ext_data["obml_owner"]
                    if ext_data.get("obml_expose_counts") is not None:
                        obml["exposeCounts"] = ext_data["obml_expose_counts"]
                    if ext_data.get("obml_count_label_pattern") is not None:
                        obml["countLabelPattern"] = ext_data["obml_count_label_pattern"]
                    if isinstance(ext_data.get("obml_ontology"), dict):
                        obml["ontology"] = ext_data["obml_ontology"]
                    if isinstance(ext_data.get("obml_rules"), dict):
                        obml["rules"] = ext_data["obml_rules"]
                    if isinstance(ext_data.get("obml_perspectives"), dict):
                        obml["perspectives"] = ext_data["obml_perspectives"]
                    _restore_concept_links(ext_data, obml)
                    self._restore_unexported(ext_data.get("obml_unexported"), obml)
                except (json.JSONDecodeError, TypeError):
                    pass
                break

        # Preserve third-party vendor extensions verbatim
        self._carry_foreign_extensions(model.get("custom_extensions"), obml)

        # Once the measures and the model's count settings are known.
        self._settle_dimensions(obml)
        self._restore_column_names(obml, datasets)
        return obml

    def _joinable_relationships(self, relationships: list) -> list[dict]:
        """The relationships OBML can join, keeping the rest for the roundtrip.

        A relationship from a dataset to itself (``emp.mgr -> emp.empno``) is a
        self-join, which OBML refuses as a cycle: converted, it stopped the whole
        model from loading. It is left out with a warning and preserved verbatim,
        so OSI -> OBML -> OSI keeps it.
        """
        joinable: list[dict] = []
        for rel in relationships or []:
            if (
                isinstance(rel, dict)
                and rel.get("from") is not None
                and rel["from"] == rel.get("to")
            ):
                self._unconverted_relationships.append(rel)
                self.warnings.append(
                    f"LOSSY: relationship '{rel.get('name')}' joins dataset '{rel['from']}' "
                    f"to itself, which OBML cannot join (a self-join is a cycle); preserved "
                    f"for the OSI -> OBML -> OSI roundtrip but not queryable. To query it, "
                    f"add a second data object over the same table and join to that."
                )
                continue
            joinable.append(rel)
        return joinable

    def _restore_unexported(self, unexported: object, obml: dict[str, Any]) -> None:
        """Restore measures and metrics the export left out for lack of a portable form."""
        if not isinstance(unexported, dict):
            return
        for kind in ("measures", "metrics"):
            entries = unexported.get(kind)
            if not isinstance(entries, dict):
                continue
            target = obml.setdefault(kind, {})
            for name, definition in entries.items():
                if isinstance(definition, dict) and name not in target:
                    target[name] = definition
                    self._restored_names.add(name)

    def _restore_column_names(self, obml: dict[str, Any], datasets: list) -> None:
        """Rename columns from their OSI field name back to the OBML column name.

        Exports before 0.5.0 named each field by its physical code and kept
        the OBML column name in ``obml_column_name``. Measure filters and model
        filters refer to columns by that name, so every column key and every
        reference the import built from field names is renamed to match, and so
        are the unique keys and unconverted metrics it keeps verbatim.
        """
        renames: dict[str, dict[str, str]] = {}
        for ds in datasets:
            for field in ds.get("fields", []) or []:
                original = self._extract_obml_extras(field).get("obml_column_name")
                if isinstance(original, str) and original != field.get("name"):
                    renames.setdefault(ds["name"], {})[field["name"]] = original
        if not renames:
            return

        def rename(data_object: str, column: str) -> str:
            return renames.get(data_object, {}).get(column, column)

        for do_name, do_obj in obml.get("dataObjects", {}).items():
            do_obj["columns"] = {
                rename(do_name, col): spec for col, spec in do_obj.get("columns", {}).items()
            }
            for join in do_obj.get("joins", []) or []:
                join["columnsFrom"] = [rename(do_name, c) for c in join.get("columnsFrom", [])]
                join["columnsTo"] = [
                    rename(join.get("joinTo", ""), c) for c in join.get("columnsTo", [])
                ]
        for dim in obml.get("dimensions", {}).values():
            dim["column"] = rename(dim.get("dataObject", ""), dim.get("column", ""))
        for name, measure in obml.get("measures", {}).items():
            if name in self._restored_names:
                continue
            for ref in measure.get("columns", []) or []:
                ref["column"] = rename(ref.get("dataObject", ""), ref.get("column", ""))
            if measure.get("expression"):
                measure["expression"] = re.sub(
                    r"\{\[([^\]{]+)\]\.\[([^\]{]+)\]\}",
                    lambda m: "{[" + m.group(1) + "].[" + rename(m.group(1), m.group(2)) + "]}",
                    measure["expression"],
                )
        # What the import keeps verbatim names fields as the document did: the
        # unique keys, and the metrics OBML cannot represent.
        for do_name, do_obj in obml.get("dataObjects", {}).items():
            for ext in do_obj.get("customExtensions", []) or []:
                data = self._own_stash(ext, "obml_unique_keys")
                if data is not None:
                    data["obml_unique_keys"] = rename_keys(
                        data["obml_unique_keys"],
                        renames.get(do_name, {}),
                        (),
                        self.warnings.append,
                        f"Dataset '{do_name}'",
                    )
                    ext["data"] = json.dumps(data)
        for ext in obml.get("customExtensions", []) or []:
            data = self._own_stash(ext, "obml_unconverted_metrics")
            if data is not None:
                collisions = field_collisions(obml.get("dataObjects", {}))
                for metric in data["obml_unconverted_metrics"]:
                    if isinstance(metric, dict):
                        rename_metric(metric, renames, {}, collisions, self.warnings.append)
                ext["data"] = json.dumps(data)

    @staticmethod
    def _own_stash(ext: dict[str, Any], key: str) -> dict[str, Any] | None:
        """The payload of an OSI-vendor extension this import wrote under *key*."""
        if ext.get("vendor") != _VENDOR_OSI:
            return None
        try:
            data = json.loads(ext.get("data", "{}"))
        except (json.JSONDecodeError, TypeError):
            return None
        return data if isinstance(data, dict) and isinstance(data.get(key), list) else None

    @staticmethod
    def _carry_foreign_extensions(osi_exts: list[dict] | None, obml_target: dict[str, Any]) -> None:
        """Carry third-party OSI custom_extensions verbatim into OBML.

        Our own payloads and OSI-native stashes are reconstructed elsewhere;
        any other vendor's extension is preserved unchanged on the OBML side
        so a full OSI -> OBML -> OSI roundtrip keeps the original vendor.
        """
        for ext in osi_exts or []:
            vendor = ext.get("vendor_name")
            if vendor and vendor not in _INTERNAL_VENDORS:
                obml_target.setdefault("customExtensions", []).append(
                    {"vendor": vendor, "data": ext.get("data", "")}
                )

    def _parse_source(self, source: object, dataset: str) -> tuple[str, str, str]:
        """The database, schema and table that a dataset's ``source`` names.

        A string is read as ``database.schema.table``, split at each dot. A
        table source (apache/ossie#704) is ``{kind: table, identifier: [...]}``.
        """
        if isinstance(source, dict):
            return self._table_source(source, dataset)
        parts = str(source).split(".")
        if len(parts) == 3:
            return parts[0], parts[1], parts[2]
        elif len(parts) == 2:
            return self.default_database, parts[0], parts[1]
        else:
            return self.default_database, self.default_schema, parts[0]

    def _table_source(self, source: dict, dataset: str) -> tuple[str, str, str]:
        """The database, schema and table of a table source, each as stored.

        The identifier's parts come outermost first and may contain a dot. One
        part is the table, two are the schema and the table, and three add the
        database. OBML names a table by these three, so a source with more
        parts, or of another kind, is refused rather than read as another table.
        """
        kind = source.get("kind")
        if kind != "table":
            raise ValueError(
                f"Dataset '{dataset}': a source of kind {kind!r} is not supported; "
                f"the converter reads a string source or one of kind 'table'"
            )
        parts = source.get("identifier")
        if not (isinstance(parts, list) and parts and all(isinstance(p, str) and p for p in parts)):
            raise ValueError(
                f"Dataset '{dataset}': a table source needs an 'identifier', "
                f"a list of one or more names"
            )
        if len(parts) > 3:
            raise ValueError(
                f"Dataset '{dataset}': source identifier {parts} has {len(parts)} parts; "
                f"OBML names a table by at most three (database, schema and table)"
            )
        if len(parts) == 1:
            return self.default_database, self.default_schema, parts[0]
        if len(parts) == 2:
            return self.default_database, parts[0], parts[1]
        return parts[0], parts[1], parts[2]

    def _convert_dataset(
        self, ds: dict, joins_by_object: dict[str, list[dict[str, Any]]]
    ) -> tuple[str, dict]:
        """Convert an OSI dataset to an OBML dataObject.

        Uses the exact OSI dataset name as the OBML data object key.
        """
        name = ds["name"]

        database, schema, table = self._parse_source(ds.get("source", name), name)

        do: dict[str, Any] = {
            "code": table,
            "database": database,
            "schema": schema,
        }

        # ── Columns ─────────────────────────────────────────────────
        columns: dict[str, Any] = {}
        fields = ds.get("fields", [])
        for field in fields:
            col_name, col_obj = self._convert_field(field)
            columns[col_name] = col_obj
        self._computed_from_expressions(name, fields, columns)
        # The metric view's measure columns an OBML export kept off the fields.
        columns.update(self._saved_measure_columns(ds))

        # ── Primary key flag propagation (OSI v0.2 first-class) ──
        # ``primary_key`` lists field names, which are the column names; mark
        # every matching column with ``primaryKey: true``. A physical code
        # still matches, as exports before 0.5.0 listed codes. Unknown PK
        # columns surface as a warning (the spec couples PK to relationship
        # cardinality, so silently dropping is unsafe).
        pk_names = ds.get("primary_key") or []
        if pk_names:
            code_to_col = {col.get("code"): col for col in columns.values()}
            unknown_pks: list[str] = []
            for pk_name in pk_names:
                col = columns.get(pk_name) or code_to_col.get(pk_name)
                if col is None:
                    unknown_pks.append(pk_name)
                    continue
                col["primaryKey"] = True
            if unknown_pks:
                self.warnings.append(
                    f"Dataset '{name}' primary_key references unknown columns: "
                    f"{unknown_pks}. Ignored."
                )

        if columns:
            do["columns"] = columns
        else:
            self.warnings.append(f"Dataset '{name}' has no fields; adding placeholder column.")
            do["columns"] = {f"{name}_id": {"code": f"{table}_id", "abstractType": "string"}}

        # ── Joins (from relationships where this dataset is a many side) ──
        joins = list(joins_by_object.get(name, []))
        if joins:
            do["joins"] = joins

        # ── Description (semantic, from OSI) ─────────────────────────
        if ds.get("description"):
            do["description"] = ds["description"]

        # ── Extract ai_context: synonyms → native, rest → customExtensions ─
        ai_ctx = ds.get("ai_context")
        if ai_ctx:
            ai_data = ai_ctx if isinstance(ai_ctx, dict) else {"instructions": ai_ctx}
            # Extract synonyms directly into OBML synonyms property
            if "synonyms" in ai_data:
                do["synonyms"] = list(ai_data["synonyms"])
            # Store remaining ai_context keys in customExtensions
            remaining = {k: v for k, v in ai_data.items() if k != "synonyms"}
            if remaining:
                do["customExtensions"] = [
                    {
                        "vendor": "OSI",
                        "data": json.dumps(remaining),
                    }
                ]

        # Restore DataObject owner / comment / refresh from custom_extensions
        for ext in ds.get("custom_extensions", []):
            if ext.get("vendor_name") in _OBML_VENDOR_READ:
                try:
                    ext_data = json.loads(ext.get("data", "{}"))
                    if ext_data.get("obml_owner"):
                        do["owner"] = ext_data["obml_owner"]
                    if ext_data.get("obml_comment"):
                        do["comment"] = ext_data["obml_comment"]
                    if ext_data.get("obml_data_source"):
                        do["dataSource"] = ext_data["obml_data_source"]
                    if ext_data.get("obml_refresh"):
                        do["refresh"] = ext_data["obml_refresh"]
                    if ext_data.get("obml_countable") is not None:
                        do["countable"] = ext_data["obml_countable"]
                    if ext_data.get("obml_count_label") is not None:
                        do["countLabel"] = ext_data["obml_count_label"]
                    if ext_data.get("obml_nested_in"):
                        do["nestedIn"] = ext_data["obml_nested_in"]
                        if ext_data.get("obml_source_unnest"):
                            # The source is the export's unnest query; the
                            # object has no table of its own.
                            for key in ("code", "database", "schema"):
                                do.pop(key, None)
                    _restore_concept_links(ext_data, do)
                except (json.JSONDecodeError, TypeError):
                    pass
                break

        # ── Unique keys roundtrip (OBML has no native concept) ──
        # Persist the OSI ``unique_keys`` array into the OBSL-vendor
        # customExtensions so the OBML → OSI direction can emit it back.
        unique_keys = ds.get("unique_keys") or []
        if unique_keys:
            do.setdefault("customExtensions", []).append(
                {
                    "vendor": _VENDOR_OSI,
                    "data": json.dumps(
                        {
                            "obml_unique_keys": [list(g) for g in unique_keys],
                            FIELD_NAMES_KEY: FIELD_NAMES_COLUMN,
                        }
                    ),
                }
            )

        # Preserve third-party vendor extensions verbatim
        self._carry_foreign_extensions(ds.get("custom_extensions"), do)

        return name, do

    @staticmethod
    def _saved_measure_columns(ds: dict) -> dict[str, Any]:
        """The measure columns the export kept in the dataset's OBML extension.

        A field must not read a metric view's measure column, so the export
        writes ``aggregation: measure`` measures as ``AGG(source.<column>)`` and
        keeps their columns here.
        """
        for ext in ds.get("custom_extensions", []) or []:
            if ext.get("vendor_name") not in _OBML_VENDOR_READ:
                continue
            try:
                data = json.loads(ext.get("data", "{}"))
            except (json.JSONDecodeError, TypeError):
                return {}
            saved = data.get("obml_measure_columns") if isinstance(data, dict) else None
            return dict(saved) if isinstance(saved, dict) else {}
        return {}

    def _computed_from_expressions(
        self, ds_name: str, fields: list, columns: dict[str, Any]
    ) -> None:
        """Make each field computed by an expression an OBML computed column.

        ``amount_cents / 100.0`` in ``code`` compiled to a column named that,
        which no table has. As a computed column, ``{amount_cents} / 100.0``,
        each source column it reads is a sibling whose ``code`` is that
        column: a field computing exactly that column where there is one, else
        a column added for it (marked ``obml_source_column``, which the export
        leaves out). An expression OBML's grammar cannot read is reported and
        kept as it was (see ``_field_expressions``).
        """
        parsed: dict[str, exp.Expr] = {}
        physical: dict[str, str] = {}  # source column, compared as SQL does -> column
        for field in fields:
            name = field.get("name")
            entry = self._sql_dialect_entry(field.get("expression"))
            if name not in columns or entry is None:
                continue
            try:
                tree = parse_sql(entry[1], _OSI_DIALECT_TO_SQLGLOT.get(entry[0]))
            except Exception:  # noqa: BLE001 - unparseable SQL keeps its code, as before
                self._unreadable_fields.add((ds_name, name))
                continue
            if isinstance(tree, exp.Column):
                physical.setdefault(_source_key(tree.this), name)
            else:
                parsed[name] = tree
        taken = {_name_key(col) for col in columns}
        for name, tree in parsed.items():
            sql = columns[name]["code"]
            plan = _SiblingPlan(columns, physical, taken, self._infer_obml_type)
            try:
                reason = unreadable(obml_tree(tree, lambda column: column))
                if reason is None:
                    expression = render_obml(tree, plan.placeholder)
                    reason = obml_unreadable_text(expression)
            except NotRepresentableError as exc:
                reason = str(exc)
            if reason is not None:
                self.warnings.append(
                    f"LOSSY: field '{ds_name}.{name}' is computed as {sql!r}, which OBML cannot "
                    f"express as a computed column ({reason}); its code is kept as written, "
                    f"and a query reading the column fails."
                )
                self._unreadable_fields.add((ds_name, name))
                continue
            units = whole_unit_counts(tree)
            if units:
                self.warnings.append(_recounted(f"field '{ds_name}.{name}'", units))
            for added, code in plan.commit():
                self.warnings.append(
                    f"Field '{ds_name}.{name}' is computed from source column '{code}', which no "
                    f"field exposes as is; added column '{added}' for it."
                )
            column = columns[name]
            del column["code"]
            column["expression"] = expression
            # The saved SQL is written back only while the expression and the
            # siblings' codes are what the import wrote (see the export).
            saved = {
                "obml_field_sql": sql,
                "obml_field_expression": expression,
                "obml_field_siblings": plan.siblings,
            }
            column.setdefault("customExtensions", []).append(
                {"vendor": _VENDOR_OSI, "data": json.dumps(saved)}
            )

    def _convert_field(self, field: dict) -> tuple[str, dict]:
        """Convert an OSI field to an OBML column.

        Uses the exact OSI field name as the OBML column key.
        """
        name = field["name"]

        # Physical column code from the field's expression. Prefer ANSI_SQL,
        # then any other SQL dialect; never write a non-SQL expression
        # (MDX/TABLEAU/DAX/...) into ``code`` - it is emitted as a physical SQL
        # column reference, so fall back to the field name and warn instead.
        expr_obj = field.get("expression", {})
        sql_expr = self._sql_dialect_expression(expr_obj)
        field_sql_stash: str | None = None
        if sql_expr is not None:
            # OBML quotes ``code`` as a column name itself, so a quoted
            # identifier keeps only the name: '"Order Total"' was compiled to
            # "t"."""Order Total""". The authored SQL is kept for the export.
            code = physical_code(sql_expr)
            if code != sql_expr:
                field_sql_stash = sql_expr
        else:
            code = name  # fallback
            non_sql = sorted(
                {
                    d["dialect"]
                    for d in (expr_obj.get("dialects", []) if isinstance(expr_obj, dict) else [])
                    if isinstance(d, dict)
                    and d.get("dialect") in _NON_SQL_DIALECTS
                    and d.get("expression")
                }
            )
            if non_sql:
                # The field's only expressions are non-SQL languages, which
                # cannot serve as a physical SQL column reference.
                self.warnings.append(
                    f"Field '{name}': only non-SQL dialect expression(s) "
                    f"({', '.join(non_sql)}); using the field name as the column "
                    f"code (a non-SQL expression is not valid SQL)."
                )

        # An OBML-origin field additionally restores its exact `abstractType`
        # from the stashed extension below (highest precedence), keeping
        # OBML -> OSI -> OBML lossless.
        abstract_type = self._field_abstract_type(field)

        col: dict[str, Any] = {
            "code": code,
            "abstractType": abstract_type,
        }

        if field.get("description"):
            col["description"] = field["description"]

        # Extract field-level ai_context: synonyms → native, rest → customExtensions
        ai_ctx = field.get("ai_context")
        if ai_ctx:
            ai_data = ai_ctx if isinstance(ai_ctx, dict) else {"instructions": ai_ctx}
            # Extract synonyms directly into OBML synonyms property
            if "synonyms" in ai_data:
                col["synonyms"] = list(ai_data["synonyms"])
            # Store remaining ai_context keys in customExtensions
            remaining = {k: v for k, v in ai_data.items() if k != "synonyms"}
            if remaining:
                col["customExtensions"] = [
                    {
                        "vendor": "OSI",
                        "data": json.dumps(remaining),
                    }
                ]

        # Restore OBML-only column properties from custom_extensions
        for ext in field.get("custom_extensions", []):
            if ext.get("vendor_name") in _OBML_VENDOR_READ:
                try:
                    ext_data = json.loads(ext.get("data", "{}"))
                    # Restore the exact OBML abstractType stashed on export, so a
                    # narrowing datatype map (e.g. Decimal -> float) never
                    # degrades an OBML-origin round trip.
                    if ext_data.get("obml_abstract_type"):
                        col["abstractType"] = ext_data["obml_abstract_type"]
                    if ext_data.get("obml_sql_type"):
                        col["sqlType"] = ext_data["obml_sql_type"]
                    if ext_data.get("obml_sql_precision") is not None:
                        col["sqlPrecision"] = ext_data["obml_sql_precision"]
                    if ext_data.get("obml_sql_scale") is not None:
                        col["sqlScale"] = ext_data["obml_sql_scale"]
                    if ext_data.get("obml_num_class"):
                        col["numClass"] = ext_data["obml_num_class"]
                    if ext_data.get("obml_grain"):
                        col["grain"] = ext_data["obml_grain"]
                    if ext_data.get("obml_comment"):
                        col["comment"] = ext_data["obml_comment"]
                    if ext_data.get("obml_owner"):
                        col["owner"] = ext_data["obml_owner"]
                except (json.JSONDecodeError, TypeError):
                    pass
                break

        if field_sql_stash is not None:
            col.setdefault("customExtensions", []).append(
                {"vendor": _VENDOR_OSI, "data": json.dumps({"obml_field_sql": field_sql_stash})}
            )

        # ── Field label roundtrip (OSI v0.2 first-class) ──
        # OBML has no native column label today; preserve via OBSL-vendor
        # customExtensions so the reverse direction can emit it back.
        if field.get("label"):
            col.setdefault("customExtensions", []).append(
                {
                    "vendor": _VENDOR_OSI,
                    "data": json.dumps({"obml_field_label": field["label"]}),
                }
            )

        # OBML has no display name, folder or hidden flag; kept for the export.
        _keep_presentation(col, field)

        # Preserve third-party vendor extensions verbatim
        self._carry_foreign_extensions(field.get("custom_extensions"), col)

        return name, col

    def _field_abstract_type(self, field: dict) -> str:
        """OBML abstractType of an OSI field.

        Precedence: Apache Ossie's first-class `datatype` (v0.2+, capitalised
        `DataType` enum) > legacy lowercase `data_type` > name heuristic.
        """
        osi_datatype = field.get("datatype")
        if isinstance(osi_datatype, str) and osi_datatype in OSI_DATATYPE_TO_OBML_ABSTRACT:
            return OSI_DATATYPE_TO_OBML_ABSTRACT[osi_datatype]
        legacy_type = field.get("data_type")
        if isinstance(legacy_type, str) and legacy_type in OSI_TO_OBML_TYPE:
            return OSI_TO_OBML_TYPE[legacy_type]
        return self._infer_obml_type(field)

    def _infer_obml_type(self, field: dict) -> str:
        """Infer OBML abstractType from OSI field metadata."""

        dim = field.get("dimension", {})
        if isinstance(dim, dict) and dim.get("is_time"):
            return "date"

        name_lower = field.get("name", "").lower()

        # Helper: match keywords at word boundaries to avoid false positives
        # (e.g. "country" should NOT match "count")
        def _has_keyword(keywords: tuple[str, ...]) -> bool:
            for kw in keywords:
                if kw.startswith("_") or kw.endswith("_"):
                    # Substring match for prefix/suffix patterns like "_sk", "is_"
                    if kw in name_lower:
                        return True
                else:
                    # Word-boundary match for standalone keywords
                    if re.search(r"(?:^|_)" + re.escape(kw) + r"(?:$|_)", name_lower):
                        return True
            return False

        if _has_keyword(
            (
                "_sk",
                "_id",
                "_key",
                "name",
                "desc",
                "email",
                "address",
                "city",
                "state",
                "zip",
                "phone",
                "status",
                "type",
                "category",
                "class",
            )
        ):
            return "string"
        if _has_keyword(
            (
                "price",
                "cost",
                "amount",
                "sales",
                "profit",
                "revenue",
                "tax",
                "discount",
                "rate",
                "percent",
                "ratio",
                "margin",
            )
        ):
            return "float"
        if _has_keyword(("qty", "quantity", "count", "num", "number", "cnt")):
            return "int"
        if _has_keyword(("date", "time", "year", "month", "day", "week")):
            return "date"
        if _has_keyword(("flag", "is_", "has_")):
            return "boolean"

        return "string"

    # The sides of a relationship a cardinality declares unique, its "one" sides,
    # stated from ``from`` to ``to`` (apache/ossie#794). Absent means ManyToOne.
    _ONE_SIDES: dict[str, frozenset[str]] = {
        "ManyToOne": frozenset({"to"}),
        "OneToMany": frozenset({"from"}),
        "OneToOne": frozenset({"from", "to"}),
    }
    # The same by OBML join type: what the export keeps for a many-to-many join,
    # which Ossie has no cardinality for, and the ``type`` (``many_to_one``, ...)
    # some documents written before ``cardinality`` existed carry.
    _JOIN_TYPE_ONE_SIDES: dict[str, frozenset[str]] = {
        "many-to-one": frozenset({"to"}),
        "one-to-one": frozenset({"from", "to"}),
        "many-to-many": frozenset(),
    }

    @staticmethod
    def _key_column_sets(dataset: dict | None) -> list[frozenset[str]]:
        """The dataset's declared unique key column-sets (primary_key plus each
        unique_keys entry), lower-cased. Empty when the dataset declares none."""
        if not dataset:
            return []
        keys: list[frozenset[str]] = []
        pk = dataset.get("primary_key")
        if isinstance(pk, list) and pk:
            keys.append(frozenset(str(c).lower() for c in pk))
        for uk in dataset.get("unique_keys") or []:
            if isinstance(uk, list) and uk:
                keys.append(frozenset(str(c).lower() for c in uk))
        return keys

    def _side_uniqueness(self, cols: list, dataset: dict | None) -> str:
        """Whether ``cols`` form a unique key on ``dataset``: ``"unique"`` (they
        cover the primary key or a unique key), ``"not_unique"`` (the dataset has
        keys but these columns are not one), or ``"unknown"`` (no keys declared,
        so uniqueness can't be determined)."""
        keys = self._key_column_sets(dataset)
        if not keys:
            return "unknown"
        colset = {str(c).lower() for c in cols}
        return "unique" if any(colset >= k for k in keys) else "not_unique"

    def _declared_one_sides(self, rel: dict) -> frozenset[str]:
        """The sides *rel* declares unique: its ``cardinality``, else ManyToOne.

        Without a ``cardinality``, the join type an OBML export kept for a
        many-to-many join, or a ``type`` from before ``cardinality`` existed,
        is read first.
        """
        cardinality = rel.get("cardinality")
        if isinstance(cardinality, str) and cardinality in self._ONE_SIDES:
            return self._ONE_SIDES[cardinality]
        kept = self._extract_obml_extras(rel).get("obml_join_type")
        for value in (kept, rel.get("type")):
            if isinstance(value, str):
                sides = self._JOIN_TYPE_ONE_SIDES.get(value.lower().replace("_", "-"))
                if sides is not None:
                    return sides
        return self._ONE_SIDES["ManyToOne"]

    def _join_for(self, rel: dict) -> tuple[str, dict[str, Any]]:
        """An Ossie relationship as an OBML join, with the data object it belongs to.

        An OBML join goes from a many side to a one side. The sides the
        relationship declares unique (:meth:`_declared_one_sides`) stand unless
        the datasets' keys prove one wrong: join columns that cover none of the
        keys a dataset declares can match many of its rows, so that side is not
        taken as unique, with a warning. Taken as unique, it could count a row
        twice. With only ``from`` unique, the join goes from ``to`` back to
        ``from``; with neither, it is many-to-many.
        """
        one = set(self._declared_one_sides(rel))
        disproved = [
            side
            for side in sorted(one)
            if self._side_uniqueness(
                rel.get(f"{side}_columns", []), self._datasets_by_name.get(rel.get(side))
            )
            == "not_unique"
        ]
        one.difference_update(disproved)
        near, far = ("to", "from") if one == {"from"} else ("from", "to")
        join_type = "one-to-one" if len(one) == 2 else "many-to-one" if one else "many-to-many"
        for side in disproved:
            self.warnings.append(
                f"Relationship '{rel.get('name', '?')}' declares '{rel.get(side)}' a one side, "
                f"but its {side}_columns {list(rel.get(f'{side}_columns', []))} cover none of "
                f"the keys '{rel.get(side)}' declares, so they can match many of its rows; "
                f"imported as {join_type} from '{rel.get(near)}' to '{rel.get(far)}'."
            )
        return str(rel[near]), {
            "joinType": join_type,
            "joinTo": rel[far],
            "columnsFrom": list(rel[f"{near}_columns"]),
            "columnsTo": list(rel[f"{far}_columns"]),
        }

    def _extract_dimensions(self, datasets: list) -> dict:
        """One dimension per OSI field, a join key too.

        Ossie lets a query group by any field, so each one is a dimension; the
        ``dimension`` marker only adds ``is_time``. Marked fields come first, so
        one keeps its name when a field of another dataset has the same name.
        Two kinds of field stay out unless marked: one OBML cannot read (a query
        grouping by it fails), and one an OBML export wrote without a dimension
        (an OBML model's round trip gains no dimensions).
        """
        dimensions: dict[str, Any] = {}
        marked: list[tuple[str, dict]] = []
        unmarked: list[tuple[str, dict]] = []
        for ds in datasets:
            for field in ds.get("fields", []):
                if field.get("dimension") is not None:
                    marked.append((ds["name"], field))
                elif self._is_unmarked_dimension(ds["name"], field):
                    unmarked.append((ds["name"], field))
        for ds_name, field in marked + unmarked:
            dim = field.get("dimension")
            field_name = field["name"]
            abstract_type = self._field_abstract_type(field)
            # OBML marks a time dimension by its temporal result type, so a
            # time dimension over a non-temporal field (an Integer year)
            # stays a date dimension.
            if (
                isinstance(dim, dict)
                and dim.get("is_time")
                and abstract_type not in ("date", "time", "timestamp", "timestamp_tz")
            ):
                abstract_type = "date"
            dim_def: dict[str, Any] = {
                "dataObject": ds_name,
                "column": field_name,
                "resultType": abstract_type,
            }
            # Extract synonyms from field-level ai_context
            ai_ctx = field.get("ai_context")
            if isinstance(ai_ctx, dict) and ai_ctx.get("synonyms"):
                dim_def["synonyms"] = list(ai_ctx["synonyms"])
            # Restore OBML-only dimension properties from custom_extensions
            restored_name: str | None = None
            extra_descriptors: list[Any] = []
            for ext in field.get("custom_extensions", []):
                if ext.get("vendor_name") in _OBML_VENDOR_READ:
                    try:
                        ext_data = json.loads(ext.get("data", "{}"))
                        # Extension data is opaque to ``validate_osi``, so a
                        # foreign payload may put any JSON here. Only accept a
                        # non-empty string as the dimension name (it becomes a
                        # dict key); otherwise ignore it and fall back to the
                        # field name.
                        _name = ext_data.get("obml_dimension_name")
                        if isinstance(_name, str) and _name:
                            restored_name = _name
                        if ext_data.get("obml_time_grain"):
                            dim_def["timeGrain"] = ext_data["obml_time_grain"]
                        if ext_data.get("obml_dimension_format"):
                            dim_def["format"] = ext_data["obml_dimension_format"]
                        if ext_data.get("obml_dimension_result_type"):
                            dim_def["resultType"] = ext_data["obml_dimension_result_type"]
                        if ext_data.get("obml_dimension_description"):
                            dim_def["description"] = ext_data["obml_dimension_description"]
                        if ext_data.get("obml_dimension_owner"):
                            dim_def["owner"] = ext_data["obml_dimension_owner"]
                        if ext_data.get("obml_dimension_via"):
                            dim_def["via"] = ext_data["obml_dimension_via"]
                        if ext_data.get("obml_dimension_path_name"):
                            dim_def["pathName"] = ext_data["obml_dimension_path_name"]
                        if ext_data.get("obml_dimension_value_search") is False:
                            dim_def["valueSearch"] = False
                        # The dimension's own synonyms / vendor extensions,
                        # restored authoritatively to the dimension. Opaque
                        # foreign data, so keep only well-shaped entries.
                        _syns = ext_data.get("obml_dimension_synonyms")
                        if isinstance(_syns, list):
                            clean_syns = [s for s in _syns if isinstance(s, str) and s]
                            if clean_syns:
                                dim_def["synonyms"] = clean_syns
                        _exts = ext_data.get("obml_dimension_custom_extensions")
                        if isinstance(_exts, list):
                            clean_exts = [e for e in _exts if isinstance(e, dict)]
                            if clean_exts:
                                dim_def["customExtensions"] = clean_exts
                        _restore_concept_links(
                            ext_data, dim_def, "obml_dimension_external_concept_mappings"
                        )
                        # Additional dimensions over the same column, preserved
                        # by the export because OSI has no slot for them.
                        _extras = ext_data.get("obml_extra_dimensions")
                        if isinstance(_extras, list):
                            extra_descriptors = _extras
                    except (json.JSONDecodeError, TypeError):
                        pass
                    break
            # Prefer the dimension's restored OBML name (export stashes it on
            # the field). The OSI field name is the column name, so this is
            # what keeps an OBML-origin round-trip from renaming dimensions to
            # their column. Drop it from synonyms to avoid a self-referential
            # alias.
            if restored_name and dim_def.get("synonyms"):
                dim_def["synonyms"] = [s for s in dim_def["synonyms"] if s != restored_name]
                if not dim_def["synonyms"]:
                    del dim_def["synonyms"]
            base_name = restored_name or field_name
            key = self._insert_dimension(dimensions, ds_name, base_name, dim_def)
            if dim is None:
                self._unmarked_dimensions.append(key)
            # Rebuild any additional OBML dimensions the export preserved for
            # this column (OSI is one-dimension-per-field). Each descriptor is
            # opaque foreign-modifiable data, so guard its shape.
            for desc in extra_descriptors:
                if not isinstance(desc, dict):
                    continue
                dname = desc.get("name")
                if not (isinstance(dname, str) and dname):
                    continue
                extra_def: dict[str, Any] = {
                    "dataObject": ds_name,
                    "column": field_name,
                    "resultType": desc.get("resultType") or abstract_type,
                }
                for prop in (
                    "timeGrain",
                    "format",
                    "description",
                    "owner",
                    "via",
                    "pathName",
                ):
                    value = desc.get(prop)
                    if isinstance(value, str) and value:
                        extra_def[prop] = value
                if desc.get("valueSearch") is False:
                    extra_def["valueSearch"] = False
                # Restore the extra dimension's own synonyms / vendor
                # extensions. Opaque foreign data, so keep only well-shaped
                # entries (string synonyms; dict extensions).
                syns = desc.get("synonyms")
                if isinstance(syns, list):
                    clean_syns = [s for s in syns if isinstance(s, str) and s]
                    if clean_syns:
                        extra_def["synonyms"] = clean_syns
                exts = desc.get("customExtensions")
                if isinstance(exts, list):
                    clean_exts = [e for e in exts if isinstance(e, dict)]
                    if clean_exts:
                        extra_def["customExtensions"] = clean_exts
                _restore_concept_links(desc, extra_def, "externalConceptMappings")
                self._insert_dimension(dimensions, ds_name, dname, extra_def)
        return dimensions

    def _is_unmarked_dimension(self, ds_name: str, field: dict) -> bool:
        """Whether a field without a ``dimension`` marker is a dimension.

        A field an OBML export wrote is one where the export stashed a
        dimension name; any other is one when OBML can read it.
        """
        extras = self._extract_obml_extras(field)
        if "obml_abstract_type" in extras:
            name = extras.get("obml_dimension_name")
            return isinstance(name, str) and bool(name)
        return (ds_name, field.get("name")) not in self._unreadable_fields

    def _settle_dimensions(self, obml: dict[str, Any]) -> None:
        """Rename a dimension a measure or metric has the name of; note unmarked fields.

        OBML names dimensions, measures and metrics in one namespace, synthesized
        counts included, and refuses the whole model on a clash, so such a
        dimension is named with its data object. A dimension an OBML export wrote
        never clashes: its model loaded. Each unmarked field's column records
        that it carries no marker, so the export writes none.
        """
        dimensions: dict[str, Any] = obml.get("dimensions", {})
        for key in self._unmarked_dimensions:
            dim = dimensions[key]
            obj = obml["dataObjects"].get(dim["dataObject"], {})
            column = obj.get("columns", {}).get(dim["column"])
            if isinstance(column, dict):
                column.setdefault("customExtensions", []).append(
                    {"vendor": _VENDOR_OSI, "data": json.dumps({"obml_field_unmarked": True})}
                )
        others = set(obml.get("measures", {})) | set(obml.get("metrics", {}))
        others |= _count_names(obml)
        taken = set(dimensions) | others
        renamed: dict[str, str] = {}
        for key, dim in dimensions.items():
            if key not in others:
                continue
            new, number = f"{dim['dataObject']} {key}", 2
            while new in taken:
                new = f"{dim['dataObject']} {key} {number}"
                number += 1
            taken.add(new)
            renamed[key] = new
            self.warnings.append(
                f"Field '{dim['dataObject']}.{dim['column']}' has the name of a measure or "
                f"metric; emitted its dimension as '{new}'."
            )
        if renamed:
            obml["dimensions"] = {renamed.get(k, k): v for k, v in dimensions.items()}

    def _insert_dimension(
        self, dimensions: dict[str, Any], ds_name: str, base_name: str, dim_def: dict[str, Any]
    ) -> str:
        """Insert ``dim_def`` under a unique key.

        Dimension names must be unique across the model. When ``base_name``
        already names a dimension (foreign OSI where two datasets share a bare
        field name, or a field literally named like a dimension an earlier field
        was qualified to), qualify the later one with its data object and warn
        instead of silently overwriting the earlier dimension. A restored OBML
        name is unique by construction, so the qualification is foreign-OSI only.
        """
        key = base_name
        if key in dimensions:
            where = (
                "multiple data objects"
                if dimensions[key].get("dataObject") != ds_name
                else f"data object '{ds_name}' twice"
            )
            key = f"{ds_name} {base_name}"
            suffix = 2
            while key in dimensions:
                key = f"{ds_name} {base_name} {suffix}"
                suffix += 1
            self.warnings.append(
                f"Dimension name '{base_name}' occurs in {where}; emitted "
                f"'{ds_name}.{base_name}' as dimension '{key}' to avoid a collision."
            )
        dimensions[key] = dim_def
        return key

    def _convert_metrics(self, osi_metrics: list, ds_map: dict) -> tuple[dict, dict]:
        """
        Convert OSI metrics to OBML measures and metrics.

        OSI has a single 'metrics' concept with SQL expressions.
        OBML separates 'measures' (simple aggregations on single columns)
        from 'metrics' (cross-fact expressions referencing measures).

        Strategy:
        - Simple single-aggregation metrics → OBML measures
        - Aggregation over expression (e.g. SUM(a.x * a.y)) → expression measure
        - Complex/multi-aggregation metrics → OBML metrics referencing auto-measures
        """

        measures: dict[str, Any] = {}
        metrics: dict[str, Any] = {}

        # Dataset/field index for resolving SQL identifiers back to their
        # canonical OSI names. Identifiers resolve by the OSI name and, failing
        # that, by the physical code (source-table code / bare-identifier field
        # expression), regardless of case: Snowflake/Databricks expressions
        # commonly upper-case or quote them, and older exports wrote metric SQL
        # against the physical code (e.g. SUM(fact_orders.amount)).
        dataset_codes: dict[str, list[str]] = {}
        fields: dict[str, list[str]] = {}
        field_codes: dict[str, dict[str, list[str]]] = {}
        for ds_name, ds in ds_map.items():
            # Unquote so a quoted source table (Snowflake/Databricks style,
            # e.g. WH.PUBLIC."fact_orders") is indexed by its bare code. A table
            # source names its parts as stored, with no quotes to take off.
            source = ds.get("source", ds_name)
            table_code = self._parse_source(source, ds_name)[2]
            if not isinstance(source, dict):
                table_code = self._unquote_identifier(table_code)
            if table_code:
                dataset_codes.setdefault(table_code.lower(), []).append(ds_name)
            names: list[str] = []
            codes: dict[str, list[str]] = {}
            for f in ds.get("fields", []) or []:
                if isinstance(f, dict) and isinstance(f.get("name"), str) and f["name"]:
                    names.append(f["name"])
                    code = self._field_expr_identifier(f)
                    if code:
                        codes.setdefault(code.lower(), []).append(f["name"])
            fields[ds_name] = names
            field_codes[ds_name] = codes
        index = _NameIndex(list(ds_map), dataset_codes, fields, field_codes)

        for m in osi_metrics:
            name = m["name"]

            osi_description = m.get("description")

            # Extract synonyms from OSI ai_context
            osi_ai_ctx = m.get("ai_context")
            osi_synonyms: list[str] = []
            if isinstance(osi_ai_ctx, dict) and osi_ai_ctx.get("synonyms"):
                osi_synonyms = list(osi_ai_ctx["synonyms"])

            # Restore OBML-only properties from custom_extensions
            obml_extras = self._extract_obml_extras(m)

            # An OBML-origin measure or metric carries its whole definition.
            # Restore it rather than re-deriving it from the portable SQL, which
            # spells out filters and totals that the definition holds as
            # structure (re-parsing would apply them twice).
            definition = obml_extras.get("obml_definition")
            if isinstance(definition, dict):
                kind = obml_extras.get("obml_definition_kind")
                (metrics if kind == "metric" else measures)[name] = dict(definition)
                self._restored_names.add(name)
                continue

            # Check for cumulative metric stored in custom_extensions
            if obml_extras.get("obml_metric_type") == "cumulative":
                cum_metric = self._reconstruct_cumulative_metric(
                    name, obml_extras, osi_description, osi_synonyms
                )
                metrics[name] = cum_metric
                continue

            # Check for period-over-period metric stored in custom_extensions
            if obml_extras.get("obml_metric_type") == "period_over_period":
                pop_metric = self._reconstruct_pop_metric(
                    name, obml_extras, osi_description, osi_synonyms
                )
                metrics[name] = pop_metric
                continue

            # Check for window metric (rank/lag/lead/ntile/first_value/last_value)
            if obml_extras.get("obml_metric_type") == "window":
                window_metric = self._reconstruct_window_metric(
                    name, obml_extras, osi_description, osi_synonyms
                )
                metrics[name] = window_metric
                continue

            # Engine-delegated aggregation (Databricks Metric View). Round-trip
            # marker comes from the OBML → OSI direction; on input we restore
            # ``aggregation: measure`` without touching the OSI expression
            # (which is a literal ``MEASURE("<label>")`` with no source column
            # to parse).
            if obml_extras.get("obml_aggregation") == "measure":
                delegated: dict[str, Any] = {"aggregation": "measure"}
                if osi_description:
                    delegated["description"] = osi_description
                if osi_synonyms:
                    delegated["synonyms"] = osi_synonyms
                self._apply_obml_measure_extras(delegated, obml_extras)
                # ``measure`` aggregation forbids columns / expression /
                # filters / total at the model level, so strip anything
                # the extras decoder may have copied across.
                for forbidden in ("filters", "total", "expression"):
                    delegated.pop(forbidden, None)
                measures[name] = delegated
                continue

            # A dataset-scoped ``AGG(source.<measure>)``: a measure of the source
            # relation (a Databricks metric view), which the engine evaluates.
            source_measure = m.get(SOURCE_MEASURE_KEY)
            if isinstance(source_measure, dict):
                engine_measure = self._source_measure(name, source_measure, m.get("datatype"))
                if osi_description:
                    engine_measure["description"] = osi_description
                if osi_synonyms:
                    engine_measure["synonyms"] = osi_synonyms
                measures[name] = engine_measure
                continue

            # A dataset-scoped metric the boundary found OBML cannot read.
            unreadable = m.get(UNREADABLE_KEY)
            if isinstance(unreadable, str):
                self._preserve_unconverted_metric(m, unreadable)
                continue

            # Prefer ANSI_SQL, but also read OSSIE_SQL_2026 and SNOWFLAKE /
            # DATABRICKS expressions - their aggregations are syntactically
            # ANSI-compatible. Non-SQL dialects (MDX/TABLEAU/MAQL/...) are not
            # parsed as SQL.
            expr_text, _expr_dialect = self._select_sql_expression(m.get("expression", {}))
            if not expr_text:
                self._preserve_unconverted_metric(
                    m,
                    "no SQL-parseable dialect ("
                    + " / ".join(_SQL_PARSEABLE_DIALECTS)
                    + ") expression",
                )
                continue

            # Classify + decompose via sqlglot: a single aggregate over a column
            # (simple measure), a single aggregate over an expression (expression
            # measure), or aggregates embedded in a larger formula (auto-measures
            # + a metric). Column refs are resolved on the parsed AST against the
            # model (case-insensitive), so a dotted string literal is never taken
            # for a reference. Anything with no aggregate, an unsupported or
            # nested aggregate, an unresolvable reference, or that sqlglot cannot
            # parse is preserved verbatim. The source dialect drives the grammar.
            try:
                decomposed = self._decompose_metric(expr_text, _expr_dialect, index)
            except NotRepresentableError as exc:
                self.warnings.append(f"Metric '{name}': {exc}.")
                decomposed = None
            if decomposed is None:
                self._preserve_unconverted_metric(
                    m, f"expression not decomposable into OBML measures/metrics: {expr_text!r}"
                )
                continue
            for exact_agg in dict.fromkeys(self._approximated):
                self.warnings.append(
                    f"APPROXIMATE: OSI metric '{name}' uses an approximate percentile, "
                    f"imported as the exact {exact_agg} it estimates. Values can differ "
                    f"from the source's in the last digits, and the exact aggregate can "
                    f"be slower on large tables."
                )
            if self._recounted:
                self.warnings.append(_recounted(f"OSI metric '{name}'", self._recounted))

            if decomposed[0] == "simple":
                _, agg, dataset, column, is_distinct, extra = decomposed
                measure_def: dict[str, Any] = {
                    "columns": [{"dataObject": dataset, "column": column}],
                    "aggregation": agg.lower(),
                    **extra,
                }
                if is_distinct:
                    measure_def["distinct"] = True
                if osi_description:
                    measure_def["description"] = osi_description
                if osi_synonyms:
                    measure_def["synonyms"] = osi_synonyms
                self._apply_obml_measure_extras(measure_def, obml_extras)
                measures[name] = measure_def

            elif decomposed[0] == "expr":
                _, agg, obml_expr, is_distinct, extra = decomposed
                measure_def = {
                    "expression": obml_expr,
                    "aggregation": agg.lower(),
                    **extra,
                }
                if is_distinct:
                    measure_def["distinct"] = True
                if osi_description:
                    measure_def["description"] = osi_description
                if osi_synonyms:
                    measure_def["synonyms"] = osi_synonyms
                self._apply_obml_measure_extras(measure_def, obml_extras)
                measures[name] = measure_def

            else:  # "complex" — aggregates embedded in a larger formula
                _, obml_expr, auto_measures = decomposed
                # Deduplicate: if an auto-measure is equivalent to an existing
                # named measure, reuse the named measure in the metric formula.
                for auto_key, auto_def in list(auto_measures.items()):
                    for existing_name, existing_def in measures.items():
                        if self._measures_equivalent(auto_def, existing_def):
                            obml_expr = obml_expr.replace(
                                "{[" + auto_key + "]}", "{[" + existing_name + "]}"
                            )
                            del auto_measures[auto_key]
                            break
                measures.update(auto_measures)
                metric_def: dict[str, Any] = {"expression": obml_expr}
                if osi_description:
                    metric_def["description"] = osi_description
                if osi_synonyms:
                    metric_def["synonyms"] = osi_synonyms
                # Restore OBML-only properties for complex metrics
                if obml_extras.get("obml_format"):
                    metric_def["format"] = obml_extras["obml_format"]
                if obml_extras.get("obml_data_type"):
                    metric_def["dataType"] = obml_extras["obml_data_type"]
                if obml_extras.get("obml_owner"):
                    metric_def["owner"] = obml_extras["obml_owner"]
                metrics[name] = metric_def

        # Preserve third-party vendor extensions, carrying them into whichever
        # OBML entity (measure or metric) the OSI metric became.
        for m in osi_metrics:
            target = metrics.get(m["name"]) or measures.get(m["name"])
            if target is not None:
                self._carry_foreign_extensions(m.get("custom_extensions"), target)
                # The ai_context besides synonyms, which OBML has no slot for. A
                # definition an OBML export wrote keeps what that export kept,
                # not the instructions it generated.
                if m["name"] in self._restored_names:
                    saved = self._extract_obml_extras(m).get("obml_ai_context")
                    _keep_ai_context(target, saved if isinstance(saved, dict) else {})
                else:
                    ai_context = _ai_context(m.get("ai_context"))
                    ai_context.pop("synonyms", None)
                    _keep_ai_context(target, ai_context)
                # External concept links, whichever OBML entity the metric became.
                _restore_concept_links(self._extract_obml_extras(m), target)
                _keep_presentation(target, m)
                _keep_dataset_metric_name(target, m)
                # Apache Ossie v0.2+ metric `datatype` -> OBML exact `dataType`
                # (its natural home; `Decimal` -> decimal(p, s)). Don't override a
                # dataType already restored from an OBML-origin extension, and
                # skip Opaque/unknown (absent from the map).
                osi_dt = m.get("datatype")
                if osi_dt and not target.get("dataType"):
                    obml_dt = OSI_DATATYPE_TO_OBML_PHYSICAL.get(osi_dt)
                    if obml_dt:
                        target["dataType"] = obml_dt

        return measures, metrics

    def _source_measure(self, name: str, source: dict[str, Any], datatype: Any) -> dict[str, Any]:
        """``aggregation: measure`` over the measure column of a dataset's source.

        ``AGG(source.<measure>)`` evaluates the measure the source relation
        defines; OBML hands it to the engine as ``MEASURE(<column>)``. A field
        must not read a measure column, so the column is one of the data object
        the import adds for it, unless a column already reads it as is.
        """
        ds_name = str(source.get("dataset"))
        code, quoted = str(source.get("column")), bool(source.get("quoted"))
        columns = self._data_objects[ds_name].setdefault("columns", {})
        column = next(
            (
                col_name
                for col_name, col in columns.items()
                if col.get("expression") is None
                and isinstance(col.get("code"), str)
                and (col["code"] == code if quoted else _name_key(col["code"]) == _name_key(code))
            ),
            None,
        )
        if column is None:
            taken = {_name_key(col_name) for col_name in columns}
            column, number = code, 2
            while _name_key(column) in taken:
                column = f"{code}_{number}"
                number += 1
            columns[column] = {
                "code": code,
                "abstractType": self._field_abstract_type({"name": code, "datatype": datatype}),
                "customExtensions": [
                    {"vendor": _VENDOR_OSI, "data": json.dumps({"obml_source_column": True})}
                ],
            }
        self.warnings.append(
            f"Metric '{name}' is measure '{code}' of the source of dataset '{ds_name}'; "
            f"imported with aggregation: measure, which only Databricks evaluates "
            f"(MEASURE() over a metric view)."
        )
        return {"columns": [{"dataObject": ds_name, "column": column}], "aggregation": "measure"}

    @staticmethod
    def _extract_obml_extras(osi_metric: dict) -> dict:
        """Extract OBML-only properties from OSI metric custom_extensions."""
        for ext in osi_metric.get("custom_extensions", []):
            if ext.get("vendor_name") in _OBML_VENDOR_READ:
                try:
                    data = json.loads(ext.get("data", "{}"))
                    # Check for any obml_ prefixed keys
                    if any(k.startswith("obml_") for k in data):
                        return data
                except (json.JSONDecodeError, TypeError):
                    pass
        return {}

    @staticmethod
    def _reconstruct_cumulative_metric(
        name: str,
        extras: dict,
        description: str | None,
        synonyms: list[str],
    ) -> dict:
        """Reconstruct an OBML cumulative metric from custom_extensions data."""
        metric_def: dict[str, Any] = {
            "type": "cumulative",
            "measure": extras["obml_cumulative_measure"],
            "timeDimension": extras["obml_cumulative_time_dimension"],
        }
        cum_type = extras.get("obml_cumulative_type", "sum")
        if cum_type != "sum":
            metric_def["cumulativeType"] = cum_type
        if extras.get("obml_cumulative_window") is not None:
            metric_def["window"] = extras["obml_cumulative_window"]
        if extras.get("obml_cumulative_grain_to_date"):
            metric_def["grainToDate"] = extras["obml_cumulative_grain_to_date"]
        # Opaque foreign data: only a well-shaped {count, unit} is restored.
        span = extras.get("obml_cumulative_window_span")
        if isinstance(span, dict) and {"count", "unit"} <= span.keys():
            metric_def["windowSpan"] = {"count": span["count"], "unit": span["unit"]}
        if extras.get("obml_partition_by"):
            metric_def["partitionBy"] = list(extras["obml_partition_by"])
        if description:
            metric_def["description"] = description
        if extras.get("obml_format"):
            metric_def["format"] = extras["obml_format"]
        if extras.get("obml_data_type"):
            metric_def["dataType"] = extras["obml_data_type"]
        if extras.get("obml_owner"):
            metric_def["owner"] = extras["obml_owner"]
        if synonyms:
            metric_def["synonyms"] = synonyms
        return metric_def

    @staticmethod
    def _reconstruct_window_metric(
        name: str,
        extras: dict,
        description: str | None,
        synonyms: list[str],
    ) -> dict:
        """Reconstruct an OBML window metric from custom_extensions data."""
        metric_def: dict[str, Any] = {
            "type": "window",
            "windowFunction": extras["obml_window_function"],
        }
        if extras.get("obml_window_measure"):
            metric_def["measure"] = extras["obml_window_measure"]
        if extras.get("obml_window_time_dimension"):
            metric_def["timeDimension"] = extras["obml_window_time_dimension"]
        if extras.get("obml_window_offset") is not None:
            metric_def["offset"] = extras["obml_window_offset"]
        if extras.get("obml_window_buckets") is not None:
            metric_def["buckets"] = extras["obml_window_buckets"]
        order_dir = extras.get("obml_order_direction", "desc")
        if order_dir != "desc":
            metric_def["orderDirection"] = order_dir
        if extras.get("obml_window_default_value") is not None:
            metric_def["defaultValue"] = extras["obml_window_default_value"]
        # Opaque foreign data: only a well-shaped {preceding} is restored.
        frame = extras.get("obml_window_frame")
        if isinstance(frame, dict) and "preceding" in frame:
            metric_def["frame"] = {"preceding": frame["preceding"]}
        if extras.get("obml_partition_by"):
            metric_def["partitionBy"] = list(extras["obml_partition_by"])
        if description:
            metric_def["description"] = description
        if extras.get("obml_format"):
            metric_def["format"] = extras["obml_format"]
        if extras.get("obml_data_type"):
            metric_def["dataType"] = extras["obml_data_type"]
        if extras.get("obml_owner"):
            metric_def["owner"] = extras["obml_owner"]
        if synonyms:
            metric_def["synonyms"] = synonyms
        return metric_def

    @staticmethod
    def _reconstruct_pop_metric(
        name: str,
        extras: dict,
        description: str | None,
        synonyms: list[str],
    ) -> dict:
        """Reconstruct an OBML period-over-period metric from custom_extensions data."""
        pop_config: dict[str, Any] = {
            "timeDimension": extras["obml_pop_time_dimension"],
            "grain": extras["obml_pop_grain"],
            "offsetGrain": extras["obml_pop_offset_grain"],
        }
        offset = extras.get("obml_pop_offset", -1)
        if offset != -1:
            pop_config["offset"] = offset
        comparison = extras.get("obml_pop_comparison", "percentChange")
        if comparison != "percentChange":
            pop_config["comparison"] = comparison

        metric_def: dict[str, Any] = {
            "type": "period_over_period",
            "expression": extras.get("obml_pop_expression", ""),
            "periodOverPeriod": pop_config,
        }
        if description:
            metric_def["description"] = description
        if extras.get("obml_format"):
            metric_def["format"] = extras["obml_format"]
        if extras.get("obml_data_type"):
            metric_def["dataType"] = extras["obml_data_type"]
        if extras.get("obml_owner"):
            metric_def["owner"] = extras["obml_owner"]
        if synonyms:
            metric_def["synonyms"] = synonyms
        return metric_def

    @staticmethod
    def _apply_obml_measure_extras(measure_def: dict, extras: dict) -> None:
        """Restore OBML-only measure properties from extracted extras."""
        if extras.get("obml_filters"):
            measure_def["filters"] = extras["obml_filters"]
        if extras.get("obml_total"):
            measure_def["total"] = True
        if extras.get("obml_default_value") is not None:
            measure_def["defaultValue"] = extras["obml_default_value"]
        if extras.get("obml_allow_fan_out"):
            measure_def["allowFanOut"] = True
        if extras.get("obml_format"):
            measure_def["format"] = extras["obml_format"]
        if extras.get("obml_delimiter"):
            measure_def["delimiter"] = extras["obml_delimiter"]
        if extras.get("obml_within_group"):
            measure_def["withinGroup"] = extras["obml_within_group"]
        if extras.get("obml_percentile") is not None:
            measure_def["percentile"] = extras["obml_percentile"]
        if extras.get("obml_data_type"):
            measure_def["dataType"] = extras["obml_data_type"]
        if extras.get("obml_owner"):
            measure_def["owner"] = extras["obml_owner"]
        if extras.get("obml_grain"):
            measure_def["grain"] = extras["obml_grain"]
        if extras.get("obml_anchor"):
            measure_def["anchor"] = extras["obml_anchor"]
        if extras.get("obml_filter_context"):
            measure_def["filterContext"] = extras["obml_filter_context"]

    @staticmethod
    def _measures_equivalent(a: dict, b: dict) -> bool:
        """Check if two measure definitions are functionally equivalent."""
        if a.get("aggregation") != b.get("aggregation"):
            return False
        if a.get("distinct", False) != b.get("distinct", False):
            return False
        # A P75 and a P25 of one column are different measures.
        if a.get("percentile") != b.get("percentile"):
            return False
        # Compare column-based measures
        if a.get("columns") and b.get("columns"):
            return a["columns"] == b["columns"]
        # Compare expression-based measures
        if a.get("expression") and b.get("expression"):
            return a["expression"] == b["expression"]
        return False

    def _select_sql_expression(self, expr_obj: dict) -> tuple[str, str]:
        """Pick a SQL-parseable expression from an OSI ``expression`` object.

        Returns ``(expression, dialect)`` for the most preferred SQL dialect
        present (ANSI_SQL > OSSIE_SQL_2026 > SNOWFLAKE > DATABRICKS), or
        ``("", "")`` when the metric only carries non-SQL dialects or no usable
        expression. Catching SNOWFLAKE / DATABRICKS lets third-party models
        whose authors omitted ANSI_SQL still convert, since their aggregation
        syntax is ANSI-compatible.
        """
        if not isinstance(expr_obj, dict):
            return "", ""
        # The first entry of a dialect wins: ``sql`` comes before an
        # ``OSSIE_SQL_2026`` entry of ``nonportable_dialects`` (see _ossie_v03).
        by_name: dict[str, str] = {}
        for d in expr_obj.get("dialects", []) or []:
            if isinstance(d, dict) and isinstance(d.get("dialect"), str) and d.get("expression"):
                by_name.setdefault(d["dialect"], d["expression"])
        for dialect in _SQL_PARSEABLE_DIALECTS:
            expr = by_name.get(dialect)
            if expr:
                return expr, dialect
        return "", ""

    @staticmethod
    def _unquote_identifier(ident: str) -> str:
        """Strip SQL identifier quoting (double quotes, backticks, or brackets)."""
        ident = ident.strip()
        if len(ident) >= 2 and (
            (ident[0] == '"' and ident[-1] == '"')
            or (ident[0] == "`" and ident[-1] == "`")
            or (ident[0] == "[" and ident[-1] == "]")
        ):
            return ident[1:-1]
        return ident

    @staticmethod
    def _sql_dialect_expression(expr_obj: object) -> str | None:
        """The field's physical SQL expression: the ``ANSI_SQL`` dialect if
        present, else any other SQL dialect, and never a non-SQL
        (``_NON_SQL_DIALECTS``) one. Returns ``None`` when the field has no
        SQL expression. Shared by the column ``code`` selection and the
        metric-resolution index so the two can never disagree - an MDX expression
        the code path rejects must not be what the resolver indexes."""
        entry = OSItoOBML._sql_dialect_entry(expr_obj)
        return entry[1] if entry else None

    @staticmethod
    def _sql_dialect_entry(expr_obj: object) -> tuple[str, str] | None:
        """``(dialect, expression)`` behind :meth:`_sql_dialect_expression`."""
        if not isinstance(expr_obj, dict):
            return None
        by_dialect: dict[str, str] = {}
        for d in expr_obj.get("dialects", []) or []:
            if (
                isinstance(d, dict)
                and d.get("dialect")
                and isinstance(d.get("expression"), str)
                and d["expression"]
            ):
                by_dialect.setdefault(d["dialect"], d["expression"])
        if "ANSI_SQL" in by_dialect:
            return "ANSI_SQL", by_dialect["ANSI_SQL"]
        return next(
            ((dia, e) for dia, e in by_dialect.items() if dia not in _NON_SQL_DIALECTS), None
        )

    @staticmethod
    def _field_expr_identifier(field: dict) -> str | None:
        """Physical column code of a field when its SQL expression is a single
        (optionally quoted) identifier, so code-based metric references (e.g.
        ``fact_orders.amount`` or a Snowflake ``"net_amount"``) resolve back to
        the field. Uses the same SQL-dialect selection as the column ``code`` so
        the resolver never indexes a non-SQL expression. Returns ``None`` for a
        computed expression, or one with no single-identifier SQL code.
        """
        text = OSItoOBML._sql_dialect_expression(field.get("expression"))
        if text is None:
            return None
        candidate = OSItoOBML._unquote_identifier(text)
        return candidate if re.fullmatch(r"[A-Za-z_]\w*", candidate) else None

    def _preserve_unconverted_metric(self, osi_metric: dict, reason: str) -> None:
        """Preserve an OSI metric that has no OBML representation.

        OBML cannot express the metric, but dropping it silently would break
        the README's roundtrip promise. Instead the original OSI metric is kept
        verbatim (re-emitted on OBML -> OSI) and a loud LOSSY warning is raised:
        the metric is preserved but NOT queryable through OBML. A metric lifted
        from a dataset is kept as its dataset declared it, with that dataset, so
        the export writes it back there rather than as a model-level metric.
        """
        scope = osi_metric.get(SCOPE_KEY)
        if isinstance(scope, dict):
            self._unconverted_dataset_metrics.append(scope)
        else:
            self._unconverted_metrics.append(osi_metric)
        self.warnings.append(
            f"LOSSY: OSI metric '{osi_metric.get('name', '?')}' has no OBML representation "
            f"({reason}); preserved verbatim for OSI -> OBML -> OSI roundtrip but it is "
            f"NOT queryable in OBML."
        )

    @staticmethod
    def _percentile_parts(
        node: exp.Expr,
    ) -> tuple[str, exp.Expr | None, Decimal | None] | None:
        """``(aggregation, argument, fraction)`` of a percentile aggregate, or
        ``None`` when *node* is not one (see ``_PERCENTILE_AGGS``).

        The argument is ``None`` when OBML cannot model it: an ordered-set form
        ordering by more than one key, or a descending ``percentile_disc``. A
        descending ``percentile_cont`` is the ascending one at ``1 - p``: the
        point at ``p * (n - 1)`` from the top is ``(1 - p) * (n - 1)`` from the
        bottom, so the fraction is turned around, exactly, in decimal. A
        ``percentile_disc`` steps at different places in each direction (for 1,
        2, 3, 4 at 0.5, 3 descending and 2 ascending). The fraction is ``None``
        unless it is a literal OBML accepts (see :meth:`_fraction`). Either way
        the caller preserves the metric rather than emitting another one.
        """
        if isinstance(node, exp.WithinGroup):
            inner = node.this
            agg = _PERCENTILE_AGGS.get(type(inner))
            if agg is None or not isinstance(inner, (exp.PercentileCont, exp.PercentileDisc)):
                return None
            order = node.expression
            keys = order.expressions if isinstance(order, exp.Order) else []
            desc = len(keys) == 1 and bool(keys[0].args.get("desc"))
            usable = len(keys) == 1 and (not desc or agg == "percentile_cont")
            arg = keys[0].this if usable else None
            # ``PERCENTILE_CONT(p, x)`` takes the fraction alone.
            value = OSItoOBML._fraction(None if inner.args.get("expression") else inner.this)
            if desc and value is not None:
                value = 1 - value
            return agg, OSItoOBML._plain(arg), value
        agg = _PERCENTILE_AGGS.get(type(node))
        if agg is None:
            return None
        fraction = node.args.get("quantile") or node.args.get("expression")
        return agg, OSItoOBML._plain(node.this), OSItoOBML._fraction(fraction)

    @staticmethod
    def _exact_percentiles(tree: exp.Expr, read: str | None) -> tuple[exp.Expr, list[str]]:
        """*tree* with each approximate percentile replaced by the exact
        aggregate it estimates (``_APPROX_PERCENTILE_AS``), and the exact
        aggregations used, for the caller's warning.

        The exact value is what the approximation estimates, so the measure
        gets more accurate rather than less; the ``accuracy`` argument only
        tunes the estimate and goes. A weighted form is left alone, and a
        list of fractions (``array(0.25, 0.5)``) is no fraction OBML accepts:
        either is preserved like any percentile OBML cannot model.
        """
        exact = _APPROX_PERCENTILE_AS.get(read or "")
        used: list[str] = []
        if exact is None:
            return tree, used

        def _rewrite(node: exp.Expr) -> exp.Expr:
            if not isinstance(node, exp.ApproxQuantile) or node.args.get("weight") is not None:
                return node
            used.append(_PERCENTILE_AGGS[exact])
            return exact(this=node.this, expression=node.args.get("quantile"))

        return tree.transform(_rewrite), used

    @staticmethod
    def _plain(arg: exp.Expr | None) -> exp.Expr | None:
        """*arg*, unless it is ``DISTINCT x``: a percentile measure has no
        distinct form."""
        return None if isinstance(arg, exp.Distinct) else arg

    @staticmethod
    def _drops_percentile_arguments(expr_text: str, read: str | None) -> bool:
        """Whether a percentile call in *expr_text* passes more than two
        arguments, which sqlglot drops from the parsed tree.

        Databricks' ``percentile(x, p, frequency)`` weights each value, and
        DuckDB's ``quantile_cont`` takes more than a fraction; both parse to the
        two-argument node, which would import as an unweighted measure with no
        trace of the third argument. Counted on the tokens, at the call's own
        depth. Text that does not tokenize counts as dropping, so the metric is
        preserved.
        """
        try:
            tokens = sqlglot.tokenize(expr_text, read=read)
        except Exception:
            return True
        for i, token in enumerate(tokens[:-1]):
            if token.text.upper() not in _PERCENTILE_NAMES:
                continue
            if tokens[i + 1].token_type is not TokenType.L_PAREN:
                continue
            depth, commas = 0, 0
            for inner in tokens[i + 1 :]:
                if inner.token_type in (TokenType.L_PAREN, TokenType.L_BRACKET):
                    depth += 1
                elif inner.token_type in (TokenType.R_PAREN, TokenType.R_BRACKET):
                    depth -= 1
                    if depth == 0:
                        break
                elif inner.token_type is TokenType.COMMA and depth == 1:
                    commas += 1
            if commas > 1:
                return True
        return False

    @staticmethod
    def _fraction(node: exp.Expr | None) -> Decimal | None:
        """*node* as a percentile fraction OBML accepts, else ``None``: a
        literal between 0 and 1 exclusive with at most 9 decimal places.

        A cast around it (``CAST(0.9 AS DOUBLE)``, ``0.9::numeric(4, 2)``) is
        the same value when the target keeps it whole - a floating-point type,
        or a decimal whose scale holds every place - and is looked through.
        Any other target may round it, and differently per engine: a bare
        ``DECIMAL`` has scale 0 on Snowflake and Databricks, so
        ``CAST(0.9 AS DECIMAL)`` is 1 there.
        """
        while isinstance(node, exp.Cast):
            if not OSItoOBML._keeps_fraction(node.to, node.this):
                return None
            node = node.this
        if not isinstance(node, exp.Literal):
            return None
        if node.is_string and not isinstance(node.parent, exp.Cast):
            return None
        try:
            value = Decimal(node.this)
        except InvalidOperation:
            return None
        # ``CAST('NaN' AS DOUBLE)`` reaches here too; a NaN does not compare.
        if not value.is_finite():
            return None
        exponent = value.as_tuple().exponent
        if not 0 < value < 1 or not isinstance(exponent, int) or exponent < -9:
            return None
        return value

    @staticmethod
    def _keeps_fraction(to: exp.DataType, value: exp.Expr) -> bool:
        """Whether a cast to *to* keeps the literal *value* unrounded.

        A ``DOUBLE`` is what the engines read a plain fractional literal as
        already, so a cast to it changes nothing the uncast literal would not
        (on DuckDB ``PERCENTILE_DISC(CAST(0.1 AS DOUBLE))`` over 1 to 10 is 1,
        as for ``0.1``). ``FLOAT`` / ``REAL`` is single precision on Databricks
        and DuckDB, where 0.1 becomes 0.100000001 and that percentile 2; it is
        looked through only for a value single precision holds exactly
        (0.25, 0.5, 0.125).
        """
        if to.this is exp.DataType.Type.DOUBLE:
            return True
        if to.this is exp.DataType.Type.FLOAT:
            if not isinstance(value, exp.Literal):
                return False
            try:
                number = Decimal(value.this)
            except InvalidOperation:
                return False
            # Out of (0, 1) it is no fraction anyway, and past single
            # precision's range ``struct.pack`` raises instead of rounding.
            if not number.is_finite() or not 0 < number < 1:
                return False
            single = struct.unpack("f", struct.pack("f", float(number)))[0]
            return Decimal(single) == number
        if to.this is not exp.DataType.Type.DECIMAL or len(to.expressions) != 2:
            return False
        scale = to.expressions[1].this
        if not isinstance(scale, exp.Literal) or not isinstance(value, exp.Literal):
            return False
        try:
            exponent = Decimal(value.this).as_tuple().exponent
            places = int(scale.this)
        except (InvalidOperation, ValueError):
            return False
        return isinstance(exponent, int) and -exponent <= places

    @staticmethod
    def _inside_within_group(node: exp.Expr) -> bool:
        """Whether *node* is the function of a percentile's ``WITHIN GROUP``,
        which the ``WithinGroup`` node stands for as a whole."""
        return (
            isinstance(node, (exp.PercentileCont, exp.PercentileDisc))
            and isinstance(node.parent, exp.WithinGroup)
            and node.parent.this is node
        )

    @staticmethod
    def _obml_agg_name(node: exp.Expr) -> str | None:
        """OBML aggregation name for a sqlglot aggregate, or ``None`` when OBML
        has no single-argument equivalent (``VAR_POP``, ``CORR``, ...). Handles
        both real ``exp.AggFunc`` nodes and the ``exp.Anonymous`` nodes sqlglot
        produces for ``LISTAGG``; a percentile only with an argument and a
        fraction OBML can model."""
        parts = OSItoOBML._percentile_parts(node)
        if parts is not None:
            agg, arg, fraction = parts
            return agg if arg is not None and fraction is not None else None
        if isinstance(node, exp.AggFunc):
            return _SQLGLOT_AGG_TO_OBML.get(node.sql_name())
        if isinstance(node, exp.Anonymous):
            name = node.this if isinstance(node.this, str) else ""
            return _ANON_AGG_TO_OBML.get(name.upper())
        return None

    @staticmethod
    def _is_agg_node(node: exp.Expr) -> bool:
        """Whether ``node`` is an aggregate call - a real ``exp.AggFunc`` (even
        one OBML can't model, so we can preserve rather than mis-emit) or an
        ``exp.Anonymous`` whose name is a known aggregate. A percentile's
        ``WITHIN GROUP`` is the aggregate, not the function inside it."""
        if isinstance(node, exp.WithinGroup):
            return OSItoOBML._percentile_parts(node) is not None
        if isinstance(node, exp.AggFunc):
            return not OSItoOBML._inside_within_group(node)
        if isinstance(node, exp.Anonymous):
            name = node.this if isinstance(node.this, str) else ""
            return name.upper() in _ANON_AGG_TO_OBML
        return False

    @staticmethod
    def _filter_as_case(node: exp.Expr) -> exp.Expr:
        """``AGG(x) FILTER (WHERE p)`` as ``AGG(CASE WHEN p THEN x END)``.

        The rewrite Apache Ossie's expression language gives for an aggregate
        that ignores NULL inputs (``_IGNORES_NULLS``): a row the predicate
        rejects contributes NULL. ``COUNT(*)`` counts ``1`` for each row it
        keeps. A FILTER over any other aggregate, or one with several
        arguments, stays, and the metric is preserved.
        """
        if not isinstance(node, exp.Filter):
            return node
        if OSItoOBML._obml_agg_name(node.this) not in _IGNORES_NULLS:
            return node
        agg = node.this.copy()
        arg, _ = OSItoOBML._agg_arg(agg)
        value: exp.Expr
        if arg is not None:
            value = arg.copy()
        elif isinstance(agg, exp.Count) and isinstance(agg.this, exp.Star):
            arg, value = agg.this, exp.Literal.number(1)
        else:
            return node
        arg.replace(exp.Case(ifs=[exp.If(this=node.expression.this.copy(), true=value)]))
        return agg

    @staticmethod
    def _filtered_or_windowed(node: exp.Expr) -> bool:
        """Whether aggregate *node* carries a ``FILTER (WHERE ...)`` or an
        ``OVER (...)``, directly or around its ``WITHIN GROUP``.

        Neither is part of the measure the aggregate becomes, so lifting the
        aggregate out left ``{[measure]} FILTER (...)`` / ``{[measure]} OVER ()``
        in the formula, which OBML does not parse. Such a metric is preserved.
        """
        outer = node.parent if isinstance(node.parent, exp.WithinGroup) else node
        return isinstance(outer.parent, (exp.Filter, exp.Window))

    @staticmethod
    def _percentile_extra(node: exp.Expr) -> dict[str, Any]:
        """``{"percentile": p}`` for a percentile aggregate, else empty."""
        parts = OSItoOBML._percentile_parts(node)
        if parts is None or parts[2] is None:
            return {}
        return {"percentile": float(parts[2])}

    @staticmethod
    def _agg_arg(node: exp.Expr) -> tuple[exp.Expr | None, bool]:
        """The aggregate's single argument and whether it is DISTINCT. Unwraps
        the ``exp.Distinct`` node of ``COUNT(DISTINCT x)``. Returns ``None`` for a
        multi-argument aggregate - a two-column ``CORR(a, b)`` or a
        ``LISTAGG(col, delimiter)`` - so the caller preserves the metric rather
        than silently dropping the extra argument."""
        parts = OSItoOBML._percentile_parts(node)
        if parts is not None:
            return parts[1], False
        if isinstance(node, exp.Anonymous):
            args = node.expressions or []
            return (args[0] if len(args) == 1 else None), False
        arg = node.this
        is_distinct = bool(node.args.get("distinct"))
        if isinstance(arg, exp.Distinct):
            is_distinct = True
            exprs = arg.expressions or ([arg.this] if arg.this else [])
            arg = exprs[0] if exprs else None
        # A second positional argument (CORR/COVAR/REGR family) can't be modelled
        # as a single-column measure -> preserve.
        if node.args.get("expression") is not None:
            return None, is_distinct
        # COUNT(*) names no dataset, so it has no grain to count: a measure of
        # ``*`` stopped the whole model from loading. A dataset-scoped one was
        # already given its dataset's primary key (``_ossie_v03``).
        if isinstance(arg, exp.Star):
            return None, is_distinct
        return arg, is_distinct

    @staticmethod
    def _parse_metric_sql(expr_text: str, read: str | None) -> exp.Expr | None:
        """Parse a metric SQL expression, retrying with bracket-quoted
        identifiers (``[Orders].[amount]``) rewritten to ANSI double quotes when
        the first parse fails (the default grammar does not read ``[...]``).
        Because the rewrite is only reached on a parse failure, a valid
        expression containing brackets inside a string literal is never touched."""
        try:
            return parse_sql(expr_text, read)
        except Exception:
            pass
        normalized = re.sub(
            r"\[([^\[\]]+)\]",
            lambda mm: '"' + mm.group(1).replace('"', '""') + '"',
            expr_text,
        )
        if normalized == expr_text:
            return None
        try:
            return parse_sql(normalized, read)
        except Exception:
            return None

    @staticmethod
    def _render_obml(node: exp.Expr) -> str:
        """Render a sqlglot expression to OBML, rewriting qualified column refs
        ``ds.col`` to ``{[ds].[col]}``. Bare columns and literals are left as-is,
        so a numeric literal (``1.23``) is never mistaken for a reference. A SQL
        cast becomes OBML's ``cast(x, 'double')`` (see ``render_obml``)."""

        def column(n: exp.Column) -> exp.Expr:
            return exp.var("{[" + n.table + "].[" + n.name + "]}") if n.table else n

        return render_obml(node, column)

    @classmethod
    def _readable_obml(cls, node: exp.Expr, what: str) -> str:
        """*node* as OBML text: an aggregate's argument, or the formula over the
        measures.

        Raises :class:`NotRepresentableError` for one OBML cannot parse: it
        would stop the whole model loading, so the metric is preserved.
        """
        expression = cls._render_obml(node)
        reason = unreadable_operator(node) or obml_unreadable_text(expression)
        if reason:
            raise NotRepresentableError(
                f"its {what} {node.sql()} is not one OBML can read ({reason})"
            )
        return expression

    @classmethod
    def _measure_expression(cls, arg: exp.Expr) -> str:
        """*arg*, an aggregate's argument, as an OBML measure expression."""
        return cls._readable_obml(arg, "aggregated expression")

    def _decompose_metric(
        self,
        expr_text: str,
        osi_dialect: str | None,
        index: _NameIndex,
    ) -> tuple | None:
        """Classify/decompose a metric SQL expression using sqlglot.

        Returns one of:
          ``("simple", agg, dataset, column, is_distinct, extra)``   -> column measure
          ``("expr", agg, obml_expression, is_distinct, extra)``     -> expression measure
          ``("complex", obml_outer_formula, auto_measures)``  -> measures + metric
        or ``None`` when the expression has no aggregate, an unsupported or nested
        aggregate, a query inside it, a reference that cannot be resolved, or one
        sqlglot cannot parse - the caller preserves it verbatim. Reading with the source dialect
        means a Snowflake/Databricks aggregation is parsed under the right grammar.
        """
        read = _OSI_DIALECT_TO_SQLGLOT.get(osi_dialect or "")
        tree = self._parse_metric_sql(expr_text, read)
        if tree is None or self._drops_percentile_arguments(expr_text, read):
            return None
        # A metric formula is over measures; a query inside it (a subquery, a
        # UNION) has no OBML form, and its own tables and aliases are not
        # datasets, so its aggregates must not be lifted into measures.
        if tree.find(exp.Query) is not None:
            return None
        tree, self._approximated = self._exact_percentiles(tree, read)
        self._recounted = whole_unit_counts(tree)
        tree = tree.transform(self._filter_as_case)

        # Resolve qualified column refs on the parsed AST, canonicalising each
        # dataset/column to its model name (see ``_NameIndex``). Working on the
        # tree rather than the raw text means a dotted string literal
        # (``'north.us'``) is an ``exp.Literal``, never mistaken for a
        # ``dataset.column`` reference. Preserve if any qualified ref matches no
        # field or more than one.
        unresolved = False

        def _resolve(n: exp.Expr) -> exp.Expr:
            nonlocal unresolved
            if isinstance(n, exp.Column) and n.table:
                resolved = index.resolve(n, read)
                if isinstance(resolved, str):
                    if resolved:
                        self.warnings.append(f"Metric reference {n.sql()} {resolved}.")
                    unresolved = True
                    return n
                return exp.column(resolved[1], table=resolved[0])
            return n

        tree = tree.transform(_resolve)
        if unresolved:
            return None

        # Aggregate calls, including LISTAGG (which sqlglot models as Anonymous
        # and find_all(exp.AggFunc) would miss); walk() yields every node so the
        # Anonymous ones are seen.
        aggs = [n for n in tree.walk() if self._is_agg_node(n)]
        if not aggs:
            return None
        # An unsupported aggregate (no single-argument OBML equivalent) or a
        # nested aggregate cannot be modelled as measures + a formula; preserve.
        for a in aggs:
            if self._obml_agg_name(a) is None or self._filtered_or_windowed(a):
                return None
            p = a.parent
            while p is not None:
                if self._is_agg_node(p):
                    return None
                p = p.parent

        # The whole expression is a single aggregate -> simple or expression
        # measure (no outer formula, so the metric name is the measure name).
        if len(aggs) == 1 and aggs[0] is tree:
            agg = self._obml_agg_name(tree)
            arg, is_distinct = self._agg_arg(tree)
            if agg is None or arg is None:
                return None
            extra = self._percentile_extra(tree)
            if isinstance(arg, exp.Column) and arg.table:
                return ("simple", agg, arg.table, arg.name, is_distinct, extra)
            return ("expr", agg, self._measure_expression(arg), is_distinct, extra)

        # Otherwise aggregates are embedded in a larger formula: each becomes an
        # auto-measure leaf, replaced by a ``{[key]}`` reference in the outer
        # formula that becomes the metric expression.
        auto_measures: dict[str, Any] = {}
        for a in aggs:
            agg = self._obml_agg_name(a)
            arg, is_distinct = self._agg_arg(a)
            if agg is None or arg is None:
                return None
            suffix = "_distinct" if is_distinct else ""
            if isinstance(arg, exp.Column) and arg.table:
                ds, col = arg.table, arg.name
                key_stub = re.sub(r"\W+", "_", f"{ds}_{col}")
                key = f"_{key_stub}_{agg}{suffix}"
                measure_def: dict[str, Any] = {
                    "columns": [{"dataObject": ds, "column": col}],
                    "aggregation": agg,
                }
            else:
                expr_slug = re.sub(r"[^a-zA-Z0-9]", "_", arg.sql())[:40]
                key = f"_{agg}_{expr_slug}{suffix}"
                measure_def = {
                    "expression": self._measure_expression(arg),
                    "aggregation": agg,
                }
            if is_distinct:
                measure_def["distinct"] = True
            percentile = self._percentile_extra(a)
            if percentile:
                measure_def.update(percentile)
                key += "_" + re.sub(r"\W+", "_", str(percentile["percentile"]))
            auto_measures[key] = measure_def
            a.replace(exp.var("{[" + key + "]}"))

        # A field read outside every aggregate (``SUM(o.x) - o.x``) has no value
        # at a metric's grain; written into the formula it failed every query.
        stray = next(iter(tree.find_all(exp.Column)), None)
        if stray is not None:
            raise NotRepresentableError(f"{stray.sql()} is read outside every aggregate")
        return ("complex", self._readable_obml(tree, "formula"), auto_measures)
